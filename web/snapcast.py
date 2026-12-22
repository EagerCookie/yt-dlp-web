"""SnapCast integration — frame-aligned FIFO writer & persistent WS JSON-RPC client."""

import asyncio
import json
import logging
import os
import shutil
import signal
import subprocess
from collections.abc import Awaitable, Callable

import websockets

log = logging.getLogger(__name__)

FIFO_PATH = '/tmp/snapfifo'
SNAPSERVER_PID_PATH = '/tmp/snapserver.pid'
SNAPSERVER_RPC_WS = os.environ.get('SNAPSERVER_RPC_WS', 'ws://127.0.0.1:1780/jsonrpc')
DATA_DIR = os.path.dirname(os.environ.get('DB_PATH', '/data/downloads.db')) or '/data'
SNAPCAST_SETTINGS_PATH = os.environ.get(
    'SNAPCAST_SETTINGS_PATH', os.path.join(DATA_DIR, 'snapcast_settings.json')
)
SNAPSERVER_CONF_PATH = os.environ.get(
    'SNAPSERVER_CONF_PATH', os.path.join(DATA_DIR, 'snapserver.conf')
)

SUPPORTED_CODECS = ('flac', 'pcm', 'opus', 'ogg')
INLINE_CODECS = ('flac', 'pcm')
SUPPORTED_SAMPLE_RATES = (44100, 48000)

DEFAULT_SERVER_SETTINGS: dict = {
    'codec': 'flac',
    'sample_rate': 44100,
    'buffer_ms': 1000,
    'chunk_ms': 20,
    'send_to_muted': False,
}

# PCM 16-bit signed stereo = 4 bytes per frame.
FRAME_BYTES = 4
FIFO_WRITE_CHUNK = 4096  # == Linux PIPE_BUF for atomic, frame-aligned pipe writes

UpdateCallback = Callable[[dict], Awaitable[None]]


def validate_server_settings(raw: dict) -> dict:
    """Validate and normalize SnapCast server settings to prevent bad configs."""
    codec = str(raw.get('codec', DEFAULT_SERVER_SETTINGS['codec'])).lower().strip()
    if codec not in SUPPORTED_CODECS:
        raise ValueError(f'Unsupported codec: {codec}. Allowed: {", ".join(SUPPORTED_CODECS)}')

    try:
        sample_rate = int(raw.get('sample_rate', DEFAULT_SERVER_SETTINGS['sample_rate']))
    except (TypeError, ValueError):
        raise ValueError('sample_rate must be an integer')
    if sample_rate not in SUPPORTED_SAMPLE_RATES:
        raise ValueError(f'Unsupported sample_rate: {sample_rate}. Allowed: 44100, 48000')

    try:
        buffer_ms = int(raw.get('buffer_ms', DEFAULT_SERVER_SETTINGS['buffer_ms']))
    except (TypeError, ValueError):
        raise ValueError('buffer_ms must be an integer')
    buffer_ms = max(200, min(5000, buffer_ms))

    try:
        chunk_ms = int(raw.get('chunk_ms', DEFAULT_SERVER_SETTINGS['chunk_ms']))
    except (TypeError, ValueError):
        raise ValueError('chunk_ms must be an integer')
    chunk_ms = max(10, min(100, chunk_ms))

    send_to_muted = bool(raw.get('send_to_muted', DEFAULT_SERVER_SETTINGS['send_to_muted']))

    return {
        'codec': codec,
        'sample_rate': sample_rate,
        'buffer_ms': buffer_ms,
        'chunk_ms': chunk_ms,
        'send_to_muted': send_to_muted,
    }


def render_snapserver_conf(settings: dict) -> str:
    """Render a snapserver.conf string from validated settings."""
    s = validate_server_settings(settings)
    send_muted = 'true' if s['send_to_muted'] else 'false'
    return (
        '[stream]\n'
        f"source = pipe://{FIFO_PATH}?name=Radio&sampleformat={s['sample_rate']}:16:2\n"
        f"codec = {s['codec']}\n"
        f"buffer = {s['buffer_ms']}\n"
        f"chunk_ms = {s['chunk_ms']}\n"
        f'send_to_muted = {send_muted}\n'
        '\n'
        '[http]\n'
        'enabled = true\n'
        'bind_to_address = 0.0.0.0\n'
        'port = 1780\n'
        'doc_root = /usr/share/snapserver/snapweb\n'
        '\n'
        '[server]\n'
        'bind_to_address = 0.0.0.0\n'
        'port = 1704\n'
    )


class SnapcastManager:
    """Manages the named pipe to snapserver and a persistent JSON-RPC WebSocket."""

    def __init__(self):
        self._fifo_fd: int | None = None
        self._fifo_buf: bytearray = bytearray()
        self._enabled: bool = False
        self._server_settings: dict = dict(DEFAULT_SERVER_SETTINGS)
        self._max_pending_bytes: int = self._half_second_bytes()
        self._silence_bytes: int = self._half_second_bytes()

        # Persistent JSON-RPC WebSocket state
        self._rpc_id: int = 0
        self._ws = None
        self._rpc_task: asyncio.Task | None = None
        self._pending: dict[int, asyncio.Future] = {}
        self._running: bool = False

        # Cached server/client state updated by Server.GetStatus & push notifications
        self._status: dict = {}
        self._clients: list[dict] = []
        self._clients_by_id: dict[str, dict] = {}
        self._on_update: UpdateCallback | None = None

    def _half_second_bytes(self) -> int:
        return int(self._server_settings['sample_rate']) * FRAME_BYTES // 2

    @property
    def sample_rate(self) -> int:
        return int(self._server_settings['sample_rate'])

    def get_server_settings(self) -> dict:
        return dict(self._server_settings)

    def _load_server_settings(self) -> None:
        if os.path.exists(SNAPCAST_SETTINGS_PATH):
            try:
                with open(SNAPCAST_SETTINGS_PATH, 'r', encoding='utf-8') as f:
                    loaded = json.load(f)
                self._server_settings = validate_server_settings(loaded)
                self._max_pending_bytes = self._half_second_bytes()
                self._silence_bytes = self._half_second_bytes()
            except Exception as e:
                log.warning('Failed to load %s, using defaults: %s', SNAPCAST_SETTINGS_PATH, e)

    async def save_and_apply_server_settings(self, raw: dict) -> dict:
        """Persist settings, regenerate snapserver.conf, and restart snapserver."""
        prev_rate = self.sample_rate
        validated = validate_server_settings(raw)
        conf_text = render_snapserver_conf(validated)

        os.makedirs(os.path.dirname(SNAPCAST_SETTINGS_PATH) or '.', exist_ok=True)
        with open(SNAPCAST_SETTINGS_PATH, 'w', encoding='utf-8') as f:
            json.dump(validated, f, indent=2)

        os.makedirs(os.path.dirname(SNAPSERVER_CONF_PATH) or '.', exist_ok=True)
        with open(SNAPSERVER_CONF_PATH, 'w', encoding='utf-8') as f:
            f.write(conf_text)

        self._server_settings = validated
        self._max_pending_bytes = self._half_second_bytes()
        self._silence_bytes = self._half_second_bytes()

        restarted, message = await self._restart_snapserver()
        return {
            'settings': self.get_server_settings(),
            'sample_rate_changed': prev_rate != self.sample_rate,
            'restarted': restarted,
            'message': message,
        }

    async def _restart_snapserver(self) -> tuple[bool, str]:
        snap_bin = shutil.which('snapserver')
        if not snap_bin:
            return False, 'Settings saved; snapserver binary not found in this environment.'

        # Stop existing snapserver recorded by entrypoint.sh or previous restart.
        if os.path.exists(SNAPSERVER_PID_PATH):
            try:
                with open(SNAPSERVER_PID_PATH, 'r', encoding='utf-8') as f:
                    old_pid = int(f.read().strip())
                os.kill(old_pid, signal.SIGTERM)
                for _ in range(20):
                    await asyncio.sleep(0.1)
                    try:
                        os.kill(old_pid, 0)
                    except ProcessLookupError:
                        break
            except (ValueError, ProcessLookupError, OSError):
                pass

        try:
            proc = subprocess.Popen(
                [snap_bin, '-c', SNAPSERVER_CONF_PATH],
                start_new_session=True,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
            )
            with open(SNAPSERVER_PID_PATH, 'w', encoding='utf-8') as f:
                f.write(str(proc.pid))
            await asyncio.sleep(0.4)
            if proc.poll() is not None:
                return False, f'snapserver exited immediately (code {proc.returncode}).'
            log.info('Restarted snapserver (PID %d) with %s', proc.pid, SNAPSERVER_CONF_PATH)
            return True, 'Settings saved and snapserver restarted.'
        except OSError as e:
            return False, f'Settings saved, failed to restart snapserver: {e}'

    def set_on_update(self, callback: UpdateCallback | None) -> None:
        """Register async callback invoked whenever SnapCast state changes."""
        self._on_update = callback

    async def start(self) -> None:
        """Load persisted settings, open the FIFO, and start JSON-RPC listener."""
        self._load_server_settings()
        if not os.path.exists(FIFO_PATH):
            log.warning('snapfifo not found at %s — SnapCast disabled', FIFO_PATH)
            return
        try:
            # Open with O_RDWR | O_NONBLOCK so opening won't block or fail with ENXIO
            # before snapserver starts reading.
            self._fifo_fd = os.open(FIFO_PATH, os.O_RDWR | os.O_NONBLOCK)
            self._enabled = True
            log.info('SnapCast FIFO opened: %s', FIFO_PATH)
        except OSError as e:
            log.warning('Cannot open snapfifo: %s — SnapCast disabled', e)
            return

        self._running = True
        self._rpc_task = asyncio.create_task(self._rpc_loop())

    async def stop(self) -> None:
        """Stop the JSON-RPC listener and close the FIFO."""
        self._running = False
        if self._rpc_task and not self._rpc_task.done():
            self._rpc_task.cancel()
            try:
                await self._rpc_task
            except (asyncio.CancelledError, Exception):
                pass
        self._rpc_task = None
        self._fail_pending()
        self._ws = None

        if self._fifo_fd is not None:
            try:
                os.close(self._fifo_fd)
            except OSError:
                pass
            self._fifo_fd = None
        self._fifo_buf.clear()
        self._enabled = False

    @property
    def enabled(self) -> bool:
        return self._enabled

    # --- Safe frame-aligned FIFO writer ---

    def write_chunk(self, chunk: bytes) -> None:
        """Buffer and write PCM data to the FIFO preserving 4-byte frame alignment."""
        if not self._enabled or self._fifo_fd is None or not chunk:
            return
        self._fifo_buf.extend(chunk)
        self._trim_pending_buf()
        self._drain_fifo()

    def flush_silence(self) -> None:
        """Clear pending remainder and write 0.5 s of silence in pipe-safe chunks."""
        if not self._enabled or self._fifo_fd is None:
            return
        # Reset any incomplete trailing bytes (< FRAME_BYTES) so alignment stays exact
        # (we only ever write complete multiples of FRAME_BYTES to the pipe).
        self._fifo_buf.clear()
        self._fifo_buf.extend(b'\x00' * self._silence_bytes)
        self._drain_fifo()

    def _trim_pending_buf(self) -> None:
        """Bound buffered audio while dropping only complete 4-byte frames."""
        overflow = len(self._fifo_buf) - self._max_pending_bytes
        if overflow <= 0:
            return
        drop = ((overflow + FRAME_BYTES - 1) // FRAME_BYTES) * FRAME_BYTES
        drop = min(drop, (len(self._fifo_buf) // FRAME_BYTES) * FRAME_BYTES)
        if drop > 0:
            del self._fifo_buf[:drop]

    def _drain_fifo(self) -> None:
        """Write as many complete 4-byte frames as possible without blocking."""
        if self._fifo_fd is None:
            return
        writable = (len(self._fifo_buf) // FRAME_BYTES) * FRAME_BYTES
        if writable <= 0:
            return

        written_total = 0
        try:
            while written_total < writable:
                remaining = writable - written_total
                step = min(FIFO_WRITE_CHUNK, remaining)
                # Ensure step is always frame-aligned even on the tail slice.
                step = (step // FRAME_BYTES) * FRAME_BYTES
                if step == 0:
                    break
                n = os.write(self._fifo_fd, self._fifo_buf[written_total:written_total + step])
                if n <= 0:
                    break
                written_total += n
                # If snapserver accepted an unaligned partial write (very rare on pipes),
                # stop immediately so the caller retains the rest to finish the frame.
                if n % FRAME_BYTES != 0:
                    break
        except BlockingIOError:
            # Pipe buffer is temporarily full — keep remaining frames buffered.
            pass
        except (BrokenPipeError, OSError):
            # snapserver not reading — drop buffered frames so memory won't grow.
            self._fifo_buf.clear()
            return

        if written_total > 0:
            del self._fifo_buf[:written_total]

    # --- Persistent WebSocket JSON-RPC client ---

    async def _rpc_loop(self) -> None:
        """Maintain persistent WS connection to snapserver /jsonrpc with push events."""
        delay = 1.0
        while self._running:
            try:
                async with websockets.connect(
                    SNAPSERVER_RPC_WS,
                    open_timeout=5.0,
                    ping_interval=20,
                    ping_timeout=20,
                ) as ws:
                    self._ws = ws
                    delay = 1.0
                    log.info('Connected to snapserver JSON-RPC WS: %s', SNAPSERVER_RPC_WS)

                    # Run initial Server.GetStatus concurrently while reading frames.
                    init_task = asyncio.create_task(self._refresh_status_and_emit())
                    try:
                        async for raw in ws:
                            self._handle_rpc_message(raw)
                    finally:
                        init_task.cancel()
                        try:
                            await init_task
                        except (asyncio.CancelledError, Exception):
                            pass
            except asyncio.CancelledError:
                break
            except Exception as e:
                log.warning('SnapCast JSON-RPC WS disconnected (%s); retrying in %.1fs', e, delay)
            finally:
                self._ws = None
                self._fail_pending()

            if not self._running:
                break
            await asyncio.sleep(delay)
            delay = min(delay * 2, 10.0)

    def _fail_pending(self) -> None:
        for fut in self._pending.values():
            if not fut.done():
                fut.set_result({})
        self._pending.clear()

    def _handle_rpc_message(self, raw: str | bytes) -> None:
        try:
            msg = json.loads(raw)
        except Exception:
            return

        if 'id' in msg and msg['id'] in self._pending:
            fut = self._pending.pop(msg['id'])
            if not fut.done():
                fut.set_result(msg)
            return

        method = msg.get('method')
        if method:
            params = msg.get('params') or {}
            asyncio.create_task(self._handle_notification(method, params))

    async def _handle_notification(self, method: str, params: dict) -> None:
        client_id = params.get('id')
        cached = self._clients_by_id.get(client_id) if client_id else None

        if method == 'Client.OnVolumeChanged' and cached:
            vol = params.get('volume') or {}
            if 'percent' in vol:
                cached['volume'] = vol['percent']
            if 'muted' in vol:
                cached['muted'] = vol['muted']
            await self._emit_update()
            return

        if method == 'Client.OnNameChanged' and cached:
            if params.get('name'):
                cached['name'] = params['name']
            await self._emit_update()
            return

        if method == 'Client.OnDisconnect' and cached:
            cached['connected'] = False
            await self._emit_update()
            return

        if method in (
            'Client.OnConnect',
            'Client.OnDisconnect',
            'Client.OnLatencyChanged',
            'Group.OnMute',
            'Group.OnStreamChanged',
            'Group.OnNameChanged',
            'Server.OnUpdate',
        ):
            await self._refresh_status_and_emit()

    async def _refresh_status_and_emit(self) -> None:
        await self.get_status()
        await self._emit_update()

    async def _emit_update(self) -> None:
        if self._on_update:
            try:
                await self._on_update(self.status_payload())
            except Exception as e:
                log.warning('SnapCast update callback error: %s', e)

    async def _rpc_call(self, method: str, params: dict | None = None,
                        timeout: float = 5.0) -> dict:
        """Send a JSON-RPC request over the persistent WebSocket connection."""
        ws = self._ws
        if ws is None:
            return {}

        self._rpc_id += 1
        req_id = self._rpc_id
        request: dict = {
            'id': req_id,
            'jsonrpc': '2.0',
            'method': method,
        }
        if params:
            request['params'] = params

        loop = asyncio.get_running_loop()
        fut = loop.create_future()
        self._pending[req_id] = fut
        try:
            await ws.send(json.dumps(request))
            return await asyncio.wait_for(fut, timeout=timeout)
        except Exception as e:
            self._pending.pop(req_id, None)
            log.warning('SnapCast RPC error (%s): %s', method, e)
            return {}

    # --- Public state & control API ---

    @staticmethod
    def _extract_clients(status: dict) -> list[dict]:
        clients: list[dict] = []
        for group in status.get('groups', []):
            stream_id = group.get('stream_id', '')
            for client in group.get('clients', []):
                config = client.get('config', {})
                host = client.get('host', {})
                vol = config.get('volume', {})
                clients.append({
                    'id': client.get('id', ''),
                    'name': config.get('name', '') or host.get('name', '') or host.get('ip', 'Unknown'),
                    'connected': client.get('connected', False),
                    'volume': vol.get('percent', 100),
                    'muted': vol.get('muted', False),
                    'stream_id': stream_id,
                    'host_ip': host.get('ip', ''),
                })
        return clients

    def _update_cache(self, status: dict) -> None:
        self._status = status
        clients = self._extract_clients(status)
        self._clients = clients
        self._clients_by_id = {c['id']: c for c in clients if c['id']}

    async def get_status(self) -> dict:
        """Fetch full snapserver status and refresh the local cache."""
        resp = await self._rpc_call('Server.GetStatus')
        server = resp.get('result', {}).get('server', {})
        if server:
            self._update_cache(server)
        return self._status

    def get_cached_clients(self) -> list[dict]:
        """Return latest cached client list without issuing an RPC call."""
        return [dict(c) for c in self._clients]

    def status_payload(self) -> dict:
        """Return standard payload for /api/snapcast/status and WS push."""
        return {
            'enabled': self._enabled,
            'clients': self.get_cached_clients(),
        }

    async def get_clients(self) -> list[dict]:
        """Return cached clients, refreshing from server if cache is still empty."""
        if not self._clients and self._ws is not None:
            await self.get_status()
        return self.get_cached_clients()

    async def set_client_volume(self, client_id: str, volume: int) -> dict:
        """Set volume (0-100) while preserving the client's current mute state."""
        volume = max(0, min(100, volume))
        cached = self._clients_by_id.get(client_id)
        current_muted = cached['muted'] if cached else False
        resp = await self._rpc_call('Client.SetVolume', {
            'id': client_id,
            'volume': {'percent': volume, 'muted': current_muted},
        })
        result = resp.get('result', {})
        if cached and 'volume' in result:
            cached['volume'] = result['volume'].get('percent', volume)
            cached['muted'] = result['volume'].get('muted', current_muted)
            await self._emit_update()
        return result

    async def set_client_mute(self, client_id: str, muted: bool) -> dict:
        """Mute/unmute a client using cached volume (no extra GetStatus call)."""
        cached = self._clients_by_id.get(client_id)
        current_vol = cached['volume'] if cached else 100
        resp = await self._rpc_call('Client.SetVolume', {
            'id': client_id,
            'volume': {'percent': current_vol, 'muted': muted},
        })
        result = resp.get('result', {})
        if cached and 'volume' in result:
            cached['volume'] = result['volume'].get('percent', current_vol)
            cached['muted'] = result['volume'].get('muted', muted)
            await self._emit_update()
        return result

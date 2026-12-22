"""SnapCast integration — frame-aligned FIFO writer & persistent WS JSON-RPC client."""

import asyncio
import json
import logging
import os
from collections.abc import Awaitable, Callable

import websockets

log = logging.getLogger(__name__)

FIFO_PATH = '/tmp/snapfifo'
SNAPSERVER_RPC_WS = os.environ.get('SNAPSERVER_RPC_WS', 'ws://127.0.0.1:1780/jsonrpc')

# PCM 44100 Hz, 16-bit signed stereo = 4 bytes per frame.
SAMPLE_RATE = 44100
FRAME_BYTES = 4
FIFO_WRITE_CHUNK = 4096  # == Linux PIPE_BUF for atomic, frame-aligned pipe writes
MAX_PENDING_BYTES = SAMPLE_RATE * FRAME_BYTES // 2  # 0.5 s = 88 200 bytes
SILENCE_BYTES = SAMPLE_RATE * FRAME_BYTES // 2  # 0.5 s of silence

UpdateCallback = Callable[[dict], Awaitable[None]]


class SnapcastManager:
    """Manages the named pipe to snapserver and a persistent JSON-RPC WebSocket."""

    def __init__(self):
        self._fifo_fd: int | None = None
        self._fifo_buf: bytearray = bytearray()
        self._enabled: bool = False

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

    def set_on_update(self, callback: UpdateCallback | None) -> None:
        """Register async callback invoked whenever SnapCast state changes."""
        self._on_update = callback

    async def start(self) -> None:
        """Open the named pipe for writing and start the JSON-RPC listener."""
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
        self._fifo_buf.extend(b'\x00' * SILENCE_BYTES)
        self._drain_fifo()

    def _trim_pending_buf(self) -> None:
        """Bound buffered audio while dropping only complete 4-byte frames."""
        overflow = len(self._fifo_buf) - MAX_PENDING_BYTES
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

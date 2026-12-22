"""Radio engine — streams a playlist via a single FFmpeg process (MP3 + optional PCM)."""

import asyncio
import logging
import os
import random
import time

DOWNLOAD_DIR = os.environ.get('DOWNLOAD_DIR', '/downloads')
CHUNK_SIZE = 4096
BUFFER_MAX = 64

log = logging.getLogger(__name__)


class RadioEngine:
    def __init__(self):
        self.playlist_id: int | None = None
        self.playlist_name: str = ''
        self.items: list[dict] = []
        self.current_index: int = -1
        self.shuffle: bool = False
        self._order: list[int] = []
        self._order_pos: int = 0
        self._running: bool = False
        self._task: asyncio.Task | None = None
        self._process: asyncio.subprocess.Process | None = None
        self._snap_task: asyncio.Task | None = None
        self._skip_event: asyncio.Event = asyncio.Event()
        self._subscribers: list[asyncio.Queue] = []
        self._lock: asyncio.Lock = asyncio.Lock()
        self._on_track_change = None  # callback: async def(now_playing: dict)
        self._snapcast = None  # SnapcastManager instance (injected from app.py)
        self._current_offset: float = 0.0
        self._track_start_ts: float = 0.0
        self._pending_seek: float | None = None

    def set_snapcast(self, manager):
        """Inject SnapcastManager for synchronized playback."""
        self._snapcast = manager

    # --- Public API ---

    async def start(self, playlist_id: int, playlist_name: str,
                    items: list[dict], shuffle: bool = False,
                    on_track_change=None):
        async with self._lock:
            await self._stop_internal()
            self.playlist_id = playlist_id
            self.playlist_name = playlist_name
            self.items = [i for i in items if i.get('file_name')]
            self.shuffle = shuffle
            self._on_track_change = on_track_change
            if not self.items:
                return
            self._build_order()
            self._running = True
            self._task = asyncio.create_task(self._stream_loop())

    async def stop(self):
        async with self._lock:
            await self._stop_internal()

    async def skip(self):
        self._skip_event.set()

    async def jump_to(self, index: int):
        """Jump to a specific track index."""
        if index < 0 or index >= len(self.items):
            return
        # Insert the target index at the front of the remaining order
        self._order.insert(self._order_pos, index)
        self._skip_event.set()

    async def seek(self, position: float):
        """Seek within the currently playing track (restarts FFmpeg with -ss)."""
        if not self._running or self.current_index < 0:
            return
        item = self.items[self.current_index]
        dur = item.get('duration')
        target = max(0.0, float(position))
        if dur and dur > 1:
            target = min(target, float(dur) - 1.0)
        self._pending_seek = target
        # Avoid stacking duplicate replays when seeking rapidly.
        if self._order_pos >= len(self._order) or self._order[self._order_pos] != self.current_index:
            self._order.insert(self._order_pos, self.current_index)
        self._skip_event.set()

    async def restart_current(self):
        """Restart the current track at its current position (e.g. sample rate change)."""
        if not self._running or self.current_index < 0:
            return
        await self.seek(self.elapsed())

    async def toggle_shuffle(self, shuffle: bool):
        self.shuffle = shuffle
        if shuffle:
            self._build_order()
        else:
            self._order = list(range(len(self.items)))
            # Continue from current track
            if self.current_index >= 0:
                self._order_pos = self.current_index + 1

    @property
    def active(self) -> bool:
        return self._running

    @property
    def listeners(self) -> int:
        return len(self._subscribers)

    def elapsed(self) -> float:
        if not self._running or self.current_index < 0 or self._track_start_ts <= 0:
            return 0.0
        pos = self._current_offset + max(0.0, time.monotonic() - self._track_start_ts)
        dur = self.items[self.current_index].get('duration')
        if dur and dur > 0:
            return min(pos, float(dur))
        return pos

    def now_playing(self) -> dict:
        if not self._running or self.current_index < 0:
            return {}
        item = self.items[self.current_index]
        return {
            'title': item.get('title') or 'Untitled',
            'duration': item.get('duration'),
            'position': round(self.elapsed(), 1),
            'server_time': time.time(),
            'index': self.current_index,
            'total': len(self.items),
            'playlist_id': self.playlist_id,
            'playlist_name': self.playlist_name,
        }

    def status(self) -> dict:
        return {
            'active': self._running,
            'playlist_id': self.playlist_id,
            'playlist_name': self.playlist_name,
            'now_playing': self.now_playing() if self._running else None,
            'listeners': self.listeners,
            'shuffle': self.shuffle,
        }

    def queue(self) -> list[dict]:
        """Return the track list with current index marked."""
        result = []
        for i, item in enumerate(self.items):
            result.append({
                'index': i,
                'title': item.get('title') or 'Untitled',
                'duration': item.get('duration'),
                'file_name': item.get('file_name'),
                'current': i == self.current_index,
            })
        return result

    def subscribe(self) -> asyncio.Queue:
        q: asyncio.Queue = asyncio.Queue(maxsize=BUFFER_MAX)
        self._subscribers.append(q)
        return q

    def unsubscribe(self, q: asyncio.Queue):
        if q in self._subscribers:
            self._subscribers.remove(q)

    # --- Internal ---

    def _build_order(self):
        self._order = list(range(len(self.items)))
        if self.shuffle:
            random.shuffle(self._order)
        self._order_pos = 0

    async def _stop_internal(self):
        self._running = False
        self._skip_event.set()
        # 1. Cancel the stream task — triggers _feed_track's finally cleanup.
        if self._task and not self._task.done():
            self._task.cancel()
            try:
                await self._task
            except (asyncio.CancelledError, Exception):
                pass
        self._task = None
        # 2. Safety net: cancel snap reader task and kill any leftover FFmpeg process.
        await self._cancel_snap_task()
        if self._process and self._process.returncode is None:
            try:
                self._process.kill()
                await self._process.wait()
            except Exception:
                pass
        self._process = None
        # 3. Flush FIFO with silence so snapserver doesn't play leftover audio.
        if self._snapcast and self._snapcast.enabled:
            self._snapcast.flush_silence()
        # 4. Send empty sentinel to all HTTP subscribers so they disconnect.
        for q in self._subscribers:
            try:
                q.put_nowait(b'')
            except asyncio.QueueFull:
                pass
        self._subscribers.clear()
        self.playlist_id = None
        self.current_index = -1
        self._pending_seek = None
        self._current_offset = 0.0
        self._track_start_ts = 0.0

    async def _stream_loop(self):
        try:
            while self._running:
                # Wait for at least one listener (HTTP or SnapCast) before starting FFmpeg.
                while self._running and not self._subscribers and not (
                    self._snapcast and self._snapcast.enabled
                ):
                    await asyncio.sleep(0.5)
                if not self._running:
                    break

                if self._order_pos >= len(self._order):
                    # Loop playlist
                    self._build_order()
                idx = self._order[self._order_pos]
                self._order_pos += 1
                self.current_index = idx
                item = self.items[idx]

                start_sec = 0.0
                if self._pending_seek is not None:
                    start_sec = self._pending_seek
                    self._pending_seek = None

                await self._feed_track(item, start_sec=start_sec)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.error('Radio stream loop error: %s', e)
        finally:
            self._running = False

    async def _feed_track(self, item: dict, start_sec: float = 0.0):
        file_path = os.path.join(DOWNLOAD_DIR, item['file_name'])
        if not os.path.isfile(file_path):
            log.warning('Radio: file not found %s', file_path)
            return

        self._skip_event.clear()

        use_snapcast = bool(self._snapcast and self._snapcast.enabled)
        pcm_r: int | None = None
        pcm_w: int | None = None
        pcm_transport = None

        cmd = ['ffmpeg', '-hide_banner', '-loglevel', 'error', '-re', '-threads', '1']
        if start_sec > 0:
            # Fast input seeking before -i so both MP3 and PCM start at the exact offset.
            cmd.extend(['-ss', f'{start_sec:.2f}'])
        cmd.extend([
            '-i', file_path,
            # Output 1: clean MP3 frames for HTTP /radio/stream listeners
            '-map', '0:a', '-vn',
            '-c:a', 'libmp3lame', '-b:a', '128k', '-ac', '2', '-ar', '44100',
            '-write_xing', '0',
            '-id3v2_version', '0',
            '-f', 'mp3',
            'pipe:1',
        ])
        pass_fds: tuple[int, ...] = ()

        if use_snapcast:
            pcm_rate = str(getattr(self._snapcast, 'sample_rate', 44100))
            pcm_r, pcm_w = os.pipe()
            cmd.extend([
                # Output 2: PCM s16le from the SAME decoded stream & -re clock
                '-map', '0:a', '-vn',
                '-c:a', 'pcm_s16le', '-ac', '2', '-ar', pcm_rate,
                '-f', 's16le',
                f'pipe:{pcm_w}',
            ])
            pass_fds = (pcm_w,)

        try:
            self._process = await asyncio.create_subprocess_exec(
                *cmd,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                pass_fds=pass_fds,
            )
        except Exception as e:
            log.error('Radio: failed to start ffmpeg: %s', e)
            for fd in (pcm_r, pcm_w):
                if fd is not None:
                    try:
                        os.close(fd)
                    except OSError:
                        pass
            return
        finally:
            # Parent must close write end after spawn so EOF propagates when FFmpeg exits.
            if pcm_w is not None and self._process is not None:
                try:
                    os.close(pcm_w)
                except OSError:
                    pass
                pcm_w = None

        self._current_offset = start_sec
        self._track_start_ts = time.monotonic()
        if self._on_track_change:
            try:
                await self._on_track_change(self.now_playing())
            except Exception:
                pass

        try:
            if pcm_r is not None:
                loop = asyncio.get_running_loop()
                pcm_reader = asyncio.StreamReader()
                pipe_file = os.fdopen(pcm_r, 'rb', buffering=0)
                pcm_r = None  # ownership transferred to pipe_file / transport
                pcm_transport, _ = await loop.connect_read_pipe(
                    lambda: asyncio.StreamReaderProtocol(pcm_reader),
                    pipe_file,
                )
                self._snap_task = asyncio.create_task(
                    self._pipe_pcm_to_snapcast(pcm_reader))

            while self._running and not self._skip_event.is_set():
                if not self._subscribers and not (self._snapcast and self._snapcast.enabled):
                    break
                try:
                    chunk = await asyncio.wait_for(
                        self._process.stdout.read(CHUNK_SIZE), timeout=5.0)
                except asyncio.TimeoutError:
                    continue
                if not chunk:
                    break  # Track finished
                self._broadcast_chunk(chunk)
        finally:
            await self._cancel_snap_task()
            if pcm_transport is not None:
                pcm_transport.close()
            if pcm_r is not None:
                try:
                    os.close(pcm_r)
                except OSError:
                    pass
            if self._process and self._process.returncode is None:
                try:
                    self._process.kill()
                    await self._process.wait()
                except Exception:
                    pass
            self._process = None
            if use_snapcast and self._snapcast and self._snapcast.enabled:
                self._snapcast.flush_silence()

    async def _cancel_snap_task(self):
        if self._snap_task and not self._snap_task.done():
            self._snap_task.cancel()
            try:
                await self._snap_task
            except (asyncio.CancelledError, Exception):
                pass
        self._snap_task = None

    async def _pipe_pcm_to_snapcast(self, reader: asyncio.StreamReader):
        """Read PCM chunks from FFmpeg's secondary pipe and feed SnapcastManager."""
        try:
            while True:
                chunk = await reader.read(CHUNK_SIZE)
                if not chunk:
                    break
                self._snapcast.write_chunk(chunk)
        except asyncio.CancelledError:
            pass
        except Exception as e:
            log.warning('Radio: snapcast PCM pipe error: %s', e)

    def _broadcast_chunk(self, chunk: bytes):
        dead = []
        for q in self._subscribers:
            try:
                q.put_nowait(chunk)
            except asyncio.QueueFull:
                dead.append(q)
        for q in dead:
            self._subscribers.remove(q)

    async def iter_chunks(self, q: asyncio.Queue):
        """Async generator for StreamingResponse. Yields MP3 chunks."""
        try:
            while True:
                chunk = await q.get()
                if not chunk:
                    break  # Sentinel — radio stopped
                yield chunk
        finally:
            self.unsubscribe(q)

#!/bin/sh
set -e

# Auto-update yt-dlp on container start (if enabled)
if [ "${UPDATE_YTDLP_ON_START:-true}" = "true" ]; then
    echo "[entrypoint] Checking for yt-dlp updates..."
    pip install --quiet --upgrade yt-dlp && echo "[entrypoint] yt-dlp updated to $(yt-dlp --version)" \
        || echo "[entrypoint] WARNING: Failed to update yt-dlp, using existing version"
fi

echo "[entrypoint] yt-dlp version: $(python -c 'import yt_dlp; print(yt_dlp.version.__version__)')"

# Create named pipe for SnapCast if not exists
if [ ! -p /tmp/snapfifo ]; then
    mkfifo /tmp/snapfifo
    echo "[entrypoint] Created /tmp/snapfifo"
fi

# Use persistent snapserver config in /data so UI changes survive container rebuilds
SNAP_CONF="/data/snapserver.conf"
if [ -f /data/snapcast_settings.json ]; then
    python -c "
import json
from web.snapcast import validate_server_settings, render_snapserver_conf
with open('/data/snapcast_settings.json', 'r', encoding='utf-8') as f:
    settings = validate_server_settings(json.load(f))
with open('/data/snapserver.conf', 'w', encoding='utf-8') as f:
    f.write(render_snapserver_conf(settings))
" || echo "[entrypoint] WARNING: Failed to render /data/snapserver.conf from settings"
elif [ ! -f "$SNAP_CONF" ]; then
    cp /etc/snapserver.conf "$SNAP_CONF"
fi

# Start snapserver in background and record PID for live restarts from Settings UI
echo "[entrypoint] Starting snapserver..."
snapserver -c "$SNAP_CONF" &
SNAP_PID=$!
echo "$SNAP_PID" > /tmp/snapserver.pid
sleep 1
if kill -0 $SNAP_PID 2>/dev/null; then
    echo "[entrypoint] snapserver started (PID $SNAP_PID)"
else
    echo "[entrypoint] WARNING: snapserver failed to start"
fi

echo "[entrypoint] Starting web server..."
exec uvicorn web.app:app --host 0.0.0.0 --port 8000

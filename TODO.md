# TODO

## Media Library Enhancements
- [x] Save thumbnail to disk on successful download (for offline navigation)
- [x] Show file duration in download history list
- [x] Show download date in history list (sortable in future)
- [x] Store source URL in DB for each download (for re-downloading, linking back)

## Persistent Files
- [x] Add "pin" / "keep" flag for downloads — pinned files are excluded from auto-cleanup
- [x] UI toggle (star/pin icon) on each download in history
- [x] Store `pinned` boolean in DB
- [x] Cleanup task skips pinned files
- [x] Option to pin file at download time (checkbox before starting download)
  — prevents forgetting to pin and losing file to auto-cleanup

## Tags
- [x] Add tag management for downloaded files (create, rename, delete tags)
- [x] UI for assigning tags to downloads (multi-select)
- [x] Store tags in DB (many-to-many: downloads <-> tags)
- [x] Filter history by tags
- [x] System tags (Audio, Video) — created automatically, protected from deletion
- [x] Auto-tagging: assign Audio/Video tag automatically on download completion

## UI / Side Panel
- [x] Rework side panel: tags section as primary, services collapsed
- [x] Sidebar navigation: Home / Library with icons
- [x] SPA routing (History API) between Home and Library views

## Library Page
- [x] Dedicated Library page for managing downloaded files
- [x] Search by title or URL
- [x] Filter by: all, pinned, audio, video
- [x] Filter by tag
- [x] Sort by: date, name, size, duration (asc/desc)
- [x] Bulk select with actions: pin/unpin, assign tag, delete
- [x] Direct URL access (`/library` works without 404)

## Playlists
- [x] Manual playlists: create, add/remove tracks, drag & drop reorder
- [x] Smart playlists: auto-populate from tag filters with sort options
- [x] Dedicated Playlists page with sidebar navigation
- [x] Built-in HTML5 audio/video player with prev/next/seek/volume
- [x] M3U export (download file or copy URL for external players)
- [x] Playlist integrity indicator — visually mark playlists that contain non-pinned files
  (files subject to auto-cleanup). Warn user that playlist may become incomplete
- [x] Option to auto-pin all files in a playlist
- [x] Shuffle / repeat modes

## Radio Mode
- [x] Broadcast playlists as internet radio stream
- [x] Stream endpoint (`GET /radio/stream` — continuous MP3 via FFmpeg)
- [x] Icecast-compatible HTTP streaming with icy-name header
- [x] Now playing info via API (`/api/radio/status`) and WebSocket (`/ws/radio`)
- [x] Auto-advancement with repeat (loops playlist), skip track support

## Improvements
- [x] Library: add filter for unpinned files
- [x] Auto-tagging: verified — Audio/Video system tags assigned automatically on download completion
- [x] Fix: player bar visible on initial page load (should be hidden until playlist playback starts)
- [x] Play single file from Library/History list (without creating a playlist)
- [x] Auto-update yt-dlp version display (check PyPI, show update indicator)
- [ ] Fix: иконка локального воспроизведения радио не отображает актуальный статус
- [ ] Проверка дубликатов перед загрузкой (предупреждение если URL уже скачан)
- [ ] Убрать отладочное логирование (`console.log`) из `web/static/snapclient.js` (21 вызов `console.*`)
- [ ] Проверить необходимость `snapweb` v0.9.3 в `Dockerfile` (UI перешёл на нативный `web/static/snapclient.js`; оставить порт 1780 как fallback или удалить установку)
- [ ] Заменить inline-обработчики `onclick` (например, `deleteJob` в `web/static/app.js`) на `data-*` / делегирование событий
- [ ] При слиянии `sync-snapcast` упорядочить историю (squash мелких debug/fix-коммитов по `snapclient.js`)

## Bugs
- [ ] Удаление дубликата удаляет общий файл с диска, оставляя первую запись в БД: при повторном скачивании одного видео создаются две записи с одинаковым `file_path` (шаблон `%(title)s [%(id)s].%(ext)s`, `overwrites: False` в `web/tasks.py`). При удалении любой из них `remove_download` / `bulk_delete_endpoint` (`web/app.py`) удаляют физический файл без проверки, ссылаются ли на него другие записи в таблице `downloads`
- [ ] `bulk_delete` (`web/models.py`) выбирает только `file_path` без `thumbnail`, поэтому `_remove_thumbnail()` в `bulk_delete_endpoint` (`web/app.py`) не удаляет миниатюры при массовом удалении

## Synchronized Playback
- [x] Branch `sync-snapcast`: SnapCast integration
  - Multi-room synchronized audio playback (~20ms accuracy)
  - SnapCast server managed within Docker container (snapserver + snapweb)
  - Named pipe `/tmp/snapfifo` feeds PCM (`44100:16:2`) chunks to snapserver (`codec = pcm` in `snapserver.conf`; MP3 unsupported in v0.31)
  - Native browser client (`web/static/snapclient.js`) replaces embedded `snapweb` iframe; `snapweb` v0.9.3 still served on port 1780
  - Client list with volume/mute controls in radio panel
  - JSON-RPC proxy for snapserver API
- [ ] Branch `sync-opensound`: OpenSound integration
  - Alternative sync playback implementation
  - Compare latency and quality with SnapCast

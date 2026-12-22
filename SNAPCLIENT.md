# Встроенный SnapCast-клиент (`web/static/snapclient.js`)

Документация описывает, **зачем** в проекте используется собственная реализация браузерного SnapCast-клиента, **почему** приняты конкретные технические решения и **как** устроено взаимодействие с `snapserver` и остальным приложением.

---

## 1. Зачем собственный файл `snapclient.js`

В работе с SnapCast есть **две разные задачи**:

1. **Управление сервером** (список клиентов, громкость, mute, качество вещания) — выполняется через бэкенд: [snapcast.py](web/snapcast.py) держит постоянное WebSocket-соединение с `ws://127.0.0.1:1780/jsonrpc`, кэширует состояние и рассылает push-события в браузер через `/ws/radio`.
2. **Синхронное воспроизведение аудио прямо в браузере** — для этого нужен клиент бинарного протокола SnapStream (`ws://<host>:8000/stream`), который декодирует поток, синхронизирует часы с сервером и планирует воспроизведение через Web Audio API.

### Почему не ограничились только `snapweb`

- Официальный `snapweb` удобен как отдельный инструмент, но плохо вписывается в наш тёмный интерфейс и требует переключения в отдельную вкладку.
- Попытка «спрятать» `snapweb` в скрытый `iframe` и управлять им через DOM/CSS хрупка: она завязана на внутренние селекторы минифицированного бандла (`index-*.js`) и ломается при обновлении `snapweb`.
- Поэтому во вкладке **Settings** (`/settings`) сделан переключатель режимов (настройка сохраняется в `localStorage`):
  - **`inline` (по умолчанию)** — встроенный клиент [snapclient.js](web/static/snapclient.js) в стиле приложения внутри панели радио;
  - **`iframe`** — официальный `snapweb`, встроенный прямо в панель радио через прокси `/snapweb/`.

При переключении режима предыдущий клиент останавливается автоматически (`disconnect()` / сброс `iframe.src`), чтобы не играли два потока одновременно.

---

## 2. Архитектура

```mermaid
flowchart LR
    subgraph Browser["Браузер (единый порт 8000)"]
        Settings["Settings (/settings)<br/>inline | iframe, имя, debug"]
        Inline["snapclient.js<br/>+ libflac.js WASM"]
        Iframe["iframe /snapweb/"]
        Clients["Список клиентов<br/>(volume / mute)"]
    end

    subgraph Backend["FastAPI (web/app.py)"]
        Proxy["HTTP/WS Proxy<br/>/snapweb/, /jsonrpc, /stream"]
        WSRadio["/ws/radio<br/>(radio + snapcast push)"]
        API["/api/snapcast/*"]
    end

    subgraph Audio["Контейнер (Docker)"]
        Radio["RadioEngine (radio.py)<br/>1× FFmpeg → MP3 + PCM"]
        FIFO["/tmp/snapfifo<br/>(frame-aligned 4B writes)"]
        Snap["snapserver<br/>(/data/snapserver.conf)"]
    end

    Radio -->|"MP3 pipe:1"| Browser
    Radio -->|"PCM pipe:{fd}"| FIFO
    FIFO --> Snap
    Snap <-->|"JSON-RPC WS"| WSRadio
    WSRadio --> Clients
    WSRadio --> Inline
    Inline <-->|"WS /stream"| Proxy
    Iframe <-->|"HTTP + WS"| Proxy
    Proxy <--> Snap
    Clients --> API
    Settings --> Inline
    Settings --> Iframe
```

---

## 3. Ключевые технические решения

### Почему `libflac.js` (WASM), а не WebCodecs (`AudioDecoder`)
Браузерный API **WebCodecs (`AudioDecoder`)** работает **только в Secure Context** (`https://` или `localhost`). Поскольку сервер в локальной сети открывается по обычному HTTP (`http://192.168.x.x:8000`), `AudioDecoder` в браузере недоступен (`undefined`).

Поэтому для декодирования FLAC используется **`libflac.js` (WASM)** (`libflacjs@5.4.0`):
- файлы `libflac.min.wasm.js` и `libflac.min.wasm.wasm` скачиваются при сборке образа в [Dockerfile](Dockerfile) в `/app/web/static/vendor/` (не засоряют git и работают в LAN без интернета);
- перед подключением скрипта в [index.html](web/static/index.html) задаётся `window.FLAC_SCRIPT_LOCATION = '/static/vendor/'`, чтобы `.wasm` находился на любом SPA-маршруте (`/`, `/library`, `/playlists`, `/settings`).

### Почему по умолчанию `codec = flac`
- Раньше из-за отсутствия декодеров приходилось держать `codec = pcm` (~1.4 Мбит/с несжатого потока на каждого клиента).
- **`flac`** сжимает аудио без потерь (~500–800 Кбит/с), нативно работает с `44100:16:2` без ресэмплинга и поддерживается сразу в `inline`, `snapweb` и нативных `snapclient`.
- **`pcm`** оставлен как fallback и доступен в настройках сервера (минимальная задержка, максимальный трафик).
- **`opus` / `ogg`** тоже можно выбрать в **Settings → SnapCast Server**, но `opus` нативно требует `48000 Hz` и на текущий момент не декодируется в `inline`-клиенте (нужен `iframe` / нативный `snapclient`).

### Почему прокси `/stream` и `/jsonrpc` через FastAPI
- Раньше порт `1780` был жёстко зашит в JS (`ws://${location.hostname}:1780/stream`), что ломалось за reverse proxy и HTTPS.
- Теперь `snapclient.js` подключается через `wsUrl('/stream')` на том же хосте/порту (`8000`).
- **Важный нюанс про `snapweb` v0.9.3:** даже будучи открытым по пути `/snapweb/`, его бандл подключается к **корневым** путям `ws://<host>:8000/jsonrpc` и `ws://<host>:8000/stream`. Поэтому в [app.py](web/app.py) настроены и `/snapweb/{...}`, и корневые `/jsonrpc`, `/stream` (с `ping_interval=None`, чтобы `websockets` не обрывал бинарный аудиопоток).

### Почему `playbackRate` soft sync вместо старого алгоритма
Реализации синхронизации в официальном **`snapweb`** и в нашем **`inline`**-клиенте **разные**. В раннем порте `snapclient.js` коррекция дрейфа (как в самом `snapweb`) делалась вставкой или удалением отдельных PCM-сэмплов (`pos--` / дублирование сэмпла), что могло вызывать щелчки и потрескивания.

| Параметр | Официальный `snapweb` (`iframe` / новое окно) | Наш `inline` (`snapclient.js`) |
| :--- | :--- | :--- |
| **Soft sync (мелкий дрейф)** | При `\|age\| > 0.1 мс` выбрасывает или дублирует отдельные сэмплы (каждый `N`-й кадр) | Внутри **`±2 мс`** — `playbackRate = 1.0`; при **`2–50 мс`** — плавная микроподстройка `source.playbackRate` (`0.998–1.002`, ±0.2%) |
| **Hard sync (сильный рассинхрон)** | При `\|age\| > 5 мс` сразу перематывает / вставляет тишину | Только при `\|age\| > 50 мс` (старт, переподключение, пробуждение вкладки) |
| **Характер работы** | Жёстче держит миллисекунды, но на чистых тонах и части драйверов возможны щелчки | Плавный ресэмплинг микшером браузера без щелчков (сдвиг тона ±0.2% ≈ 3.5 цента на слух незаметен); чуть мягче сходится при резких скачках |

Поскольку во вкладке **Settings** можно переключаться между **`inline`** и **`iframe` (`/snapweb/`)**, удобно напрямую сравнить оба варианта по удобству интерфейса, качеству звука и точности синхронизации на реальных устройствах (например, Android, Win7 и Win10 в одной комнате).

### Защита от двойных потоков и висящих подключений
- Состояние клиента явно отслеживает `connecting`, `connected`, `playing` и `lastError` (кнопка переключается `Connect` → `Cancel` → `Disconnect`).
- В начале `_doConnect()` всегда закрывается старый WebSocket и останавливается аудио.
- Все обработчики `ws.onopen / onmessage / onclose / onerror` проверяют `if (ws !== this._ws) return;`, чтобы события закрытого сокета не затирали новое соединение.
- В `_stopAudio()` увеличивается счётчик поколений `_playGen`, а `_playNext(gen)` и `source.onended` игнорируют устаревшие коллбэки — две параллельные цепочки планирования буферов в одном `AudioContext` невозможны.

### Единая громкость с сервером
- Источник истины — `snapserver` (`ServerSettings`, `type === 3`, плюс push-уведомления `Client.OnVolumeChanged` через `/ws/radio`).
- Ползунок громкости локального клиента меняет `GainNode` мгновенно и с debounce (120 мс) отправляет `POST /api/snapcast/volume`.
- На сервере `set_client_volume()` сохраняет текущее состояние `muted` (не сбрасывает его в `false`).

### Версионирование и сброс кэша браузера
Версия продукта хранится в [web/VERSION](web/VERSION). При отдаче `index.html` [app.py](web/app.py) выставляет `Cache-Control: no-store` и добавляет `?v=<APP_VERSION>` к `/static/style.css`, `/static/snapclient.js` и `/static/app.js`. После каждого обновления версии браузер автоматически подтягивает свежие скрипты без `Ctrl+Shift+R`.

---

## 4. Структура `web/static/snapclient.js`

| Компонент | Назначение |
| :--- | :--- |
| `getSnapClientId()` | Стабильный UUID клиента в `localStorage` (`snapclient_uniqueId`) с fallback для plain HTTP (где нет `crypto.randomUUID`). |
| `parseFlacStreamInfo()` | Синхронный разбор `STREAMINFO` из `fLaC`-заголовка (частота, каналы, битность) ещё до завершения инициализации WASM. |
| `computeSoftSyncRate()` | Расчёт плавного коэффициента `playbackRate` для коррекции дрейфа без щелчков. |
| `BaseMessage`, `TimeMessage`, `JsonMessage`, `HelloMessage`, `ServerSettingsMessage`, `CodecMessage`, `WireChunkMessage` | Реализация бинарного протокола SnapStream v2 (little-endian, включая преднамеренный swap полей `sent`/`received`). |
| `DecodedChunk` | Единый контейнер стерео Float32 PCM с курсором чтения (`skipFrames`, `copyFrames`). |
| `FlacDecoder` / `PcmDecoder` | Декодер FLAC на базе `libflac.js` WASM (8/16/24/32-bit LE, буферизация чанков до готовности WASM) и fallback-декодер PCM. |
| `TimeProvider` | Перевод локального аудио-времени (`getOutputTimestamp` / `ctx.currentTime`) в серверное через медиану последних 100 замеров. |
| `AudioStream` | Очередь декодированных чанков, отбрасывание устаревших (`>5000 + bufferMs`), `hard sync` при `>50 мс`, `playbackRate` при `2–50 мс`. |
| `SnapClient` | Управление WebSocket, `AudioContext`, автопереподключением, поколениями `_playGen`, громкостью и коллбэками для UI. |

---

## 5. Когда лучше переключаться на `iframe` (`/snapweb/`)

- Нужно слушать поток с кодеком **`opus`** или **`ogg`** (пока не поддерживаются в `inline`).
- Нужны расширенные функции самого `snapweb` (группировка клиентов, ручной сдвиг latency на конкретном устройстве, переключение между несколькими стримами).

---

## 6. Быстрая диагностика

- **Слышны два потока / отключение гасит только один:** проверьте, не открыта ли в браузере вторая вкладка с `/snapweb/` или другой экземпляр `yt-dlp-web`, и не включена ли одновременно кнопка обычного радио (`🔊` `/radio/stream`).
- **Версия в UI не совпадает с новой:** посмотрите бейдж в заголовке **Settings** и строку `Starting yt-dlp-web v...` в `docker compose logs`.
- **Проверка WebSocket-прокси на сервере:**
  ```bash
  docker compose logs --tail=50 | grep -i "snapweb WS proxy"
  ```
- **Долгое подключение только на одном ПК:** откройте DevTools → Network → фильтр `WS` → проверьте статус `stream` (`(pending)` означает задержку до сервера — часто антивирус с веб-экраном, VPN или прокси; `101 Switching Protocols` означает задержку уже внутри браузера).
- **Отладочные логи:** чекбокс **Enable SnapClient debug logging** во вкладке **Settings** (в выключенном состоянии консоль остаётся чистой).

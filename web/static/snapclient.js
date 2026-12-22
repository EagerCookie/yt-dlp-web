/**
 * SnapCast inline browser client (FLAC via libflac.js WASM + PCM fallback).
 *
 * Improvements over the earlier port:
 * - Connects via same-origin wsUrl('/stream') proxy (no hardcoded port 1780).
 * - Supports codec=flac over plain HTTP LAN via libflac.js WASM (no WebCodecs needed).
 * - Click-free soft sync using AudioBufferSourceNode.playbackRate instead of sample drops.
 * - Single source of truth for volume/mute synced with snapserver.
 * - Quiet console by default (gated behind debug flag in Settings).
 */

// ─── Helpers ────────────────────────────────────────────────────────────────

function _snapUuidV4() {
    if (typeof crypto !== 'undefined' && typeof crypto.randomUUID === 'function') {
        return crypto.randomUUID();
    }
    return 'xxxxxxxx-xxxx-4xxx-yxxx-xxxxxxxxxxxx'.replace(/[xy]/g, (c) => {
        const r = (Math.random() * 16) | 0;
        return (c === 'x' ? r : (r & 0x3) | 0x8).toString(16);
    });
}

function getSnapClientId() {
    let id = localStorage.getItem('snapclient_uniqueId');
    if (!id) {
        id = _snapUuidV4();
        localStorage.setItem('snapclient_uniqueId', id);
    }
    return id;
}

function parseFlacStreamInfo(buffer) {
    // Expects "fLaC" magic (4 bytes) + metadata block header (4 bytes) + STREAMINFO (34 bytes).
    if (!buffer || buffer.byteLength < 26) return null;
    const view = new DataView(buffer);
    const isFlac =
        view.getUint8(0) === 0x66 && // f
        view.getUint8(1) === 0x4c && // L
        view.getUint8(2) === 0x61 && // a
        view.getUint8(3) === 0x43;   // C
    if (!isFlac) return null;

    // STREAMINFO starts at byte 8; sample rate (20b), channels-1 (3b), bps-1 (5b) at offset 18..21
    const b18 = view.getUint8(18);
    const b19 = view.getUint8(19);
    const b20 = view.getUint8(20);
    const b21 = view.getUint8(21);
    const fmt = new SampleFormat();
    fmt.rate = (b18 << 12) | (b19 << 4) | (b20 >> 4);
    fmt.channels = ((b20 >> 1) & 0x07) + 1;
    fmt.bits = (((b20 & 0x01) << 4) | (b21 >> 4)) + 1;
    return fmt;
}

function computeSoftSyncRate(ageMs, deadbandMs = 2, hardSyncMs = 50, maxAdjust = 0.002) {
    if (Math.abs(ageMs) <= deadbandMs || Math.abs(ageMs) > hardSyncMs) {
        return 1.0;
    }
    // Positive age means we are playing behind server time -> speed up slightly.
    const delta = Math.max(-maxAdjust, Math.min(maxAdjust, ageMs * 0.0001));
    return 1.0 + delta;
}

// ─── Protocol Messages ──────────────────────────────────────────────────────

class Tv {
    constructor(sec = 0, usec = 0) {
        this.sec = sec;
        this.usec = usec;
    }

    setMilliseconds(ms) {
        this.sec = Math.floor(ms / 1000);
        this.usec = Math.floor(ms * 1000) % 1000000;
        if (this.usec < 0) {
            this.usec += 1000000;
        }
    }

    getMilliseconds() {
        return this.sec * 1000 + this.usec / 1000;
    }
}

class BaseMessage {
    constructor() {
        this.type = 0;
        this.id = 0;
        this.refersTo = 0;
        this.received = new Tv();
        this.sent = new Tv();
        this.size = 0;
    }

    deserialize(buffer) {
        const view = new DataView(buffer);
        this.type = view.getUint16(0, true);
        this.id = view.getUint16(2, true);
        this.refersTo = view.getUint16(4, true);
        this.received = new Tv(view.getInt32(6, true), view.getInt32(10, true));
        this.sent = new Tv(view.getInt32(14, true), view.getInt32(18, true));
        this.size = view.getUint32(22, true);
    }

    serialize() {
        this.size = 26 + this.getSize();
        const buffer = new ArrayBuffer(this.size);
        const view = new DataView(buffer);
        view.setUint16(0, this.type, true);
        view.setUint16(2, this.id, true);
        view.setUint16(4, this.refersTo, true);
        // Intentional perspective swap matching snapserver expectations.
        view.setInt32(6, this.sent.sec, true);
        view.setInt32(10, this.sent.usec, true);
        view.setInt32(14, this.received.sec, true);
        view.setInt32(18, this.received.usec, true);
        view.setUint32(22, this.size, true);
        return buffer;
    }

    getSize() {
        return 0;
    }
}

class TimeMessage extends BaseMessage {
    constructor(buffer) {
        super();
        this.latency = new Tv();
        if (buffer) this.deserialize(buffer);
        this.type = 4;
    }

    deserialize(buffer) {
        super.deserialize(buffer);
        const view = new DataView(buffer);
        this.latency = new Tv(view.getInt32(26, true), view.getInt32(30, true));
    }

    serialize() {
        const buffer = super.serialize();
        const view = new DataView(buffer);
        view.setInt32(26, this.latency.sec, true);
        view.setInt32(30, this.latency.usec, true);
        return buffer;
    }

    getSize() {
        return 8;
    }
}

class JsonMessage extends BaseMessage {
    constructor(buffer) {
        super();
        this.json = null;
        if (buffer) this.deserialize(buffer);
    }

    deserialize(buffer) {
        super.deserialize(buffer);
        const view = new DataView(buffer);
        const size = view.getUint32(26, true);
        this.json = JSON.parse(new TextDecoder().decode(buffer.slice(30, 30 + size)));
    }

    serialize() {
        const encoded = new TextEncoder().encode(JSON.stringify(this.json));
        const buffer = super.serialize();
        const view = new DataView(buffer);
        view.setUint32(26, encoded.length, true);
        new Uint8Array(buffer, 30, encoded.length).set(encoded);
        return buffer;
    }

    getSize() {
        return new TextEncoder().encode(JSON.stringify(this.json)).length + 4;
    }
}

class HelloMessage extends JsonMessage {
    constructor() {
        super();
        this.type = 5;
        this.mac = '00:00:00:00:00:00';
        this.hostname = 'Browser';
        this.version = '0.31.0';
        this.clientName = 'yt-dlp-web';
        this.os = navigator.platform || 'web';
        this.arch = 'web';
        this.instance = 1;
        this.uniqueId = '';
        this.snapStreamProtocolVersion = 2;
    }

    serialize() {
        this.json = {
            MAC: this.mac,
            HostName: this.hostname,
            Version: this.version,
            ClientName: this.clientName,
            OS: this.os,
            Arch: this.arch,
            Instance: this.instance,
            ID: this.uniqueId,
            SnapStreamProtocolVersion: this.snapStreamProtocolVersion,
        };
        return super.serialize();
    }
}

class ServerSettingsMessage extends JsonMessage {
    constructor(buffer) {
        super(buffer);
        this.type = 3;
        this.bufferMs = 1000;
        this.latency = 0;
        this.volumePercent = 100;
        this.muted = false;
        if (this.json) {
            this.bufferMs = this.json.bufferMs ?? 1000;
            this.latency = this.json.latency ?? 0;
            this.volumePercent = this.json.volume ?? 100;
            this.muted = !!this.json.muted;
        }
    }
}

class CodecMessage extends BaseMessage {
    constructor(buffer) {
        super();
        this.codec = '';
        this.payload = new ArrayBuffer(0);
        if (buffer) this.deserialize(buffer);
        this.type = 1;
    }

    deserialize(buffer) {
        super.deserialize(buffer);
        const view = new DataView(buffer);
        const codecSize = view.getInt32(26, true);
        this.codec = new TextDecoder('utf-8').decode(buffer.slice(30, 30 + codecSize));
        const payloadSize = view.getInt32(30 + codecSize, true);
        this.payload = buffer.slice(34 + codecSize, 34 + codecSize + payloadSize);
    }
}

class WireChunkMessage extends BaseMessage {
    constructor(buffer) {
        super();
        this.timestamp = new Tv();
        this.payload = new ArrayBuffer(0);
        if (buffer) this.deserialize(buffer);
        this.type = 2;
    }

    deserialize(buffer) {
        super.deserialize(buffer);
        const view = new DataView(buffer);
        this.timestamp = new Tv(view.getInt32(26, true), view.getInt32(30, true));
        this.payload = buffer.slice(38);
    }
}

class SampleFormat {
    constructor() {
        this.rate = 44100;
        this.channels = 2;
        this.bits = 16;
    }

    msRate() {
        return this.rate / 1000;
    }

    sampleSize() {
        return this.bits === 24 ? 4 : this.bits / 8;
    }

    frameSize() {
        return this.channels * this.sampleSize();
    }
}

// ─── Unified Decoded Audio Chunk (Float32 stereo) ───────────────────────────

class DecodedChunk {
    constructor(timestamp, sampleFormat, left, right) {
        this.timestamp = timestamp;
        this.sampleFormat = sampleFormat;
        this.left = left;
        this.right = right;
        this.idx = 0;
    }

    totalFrames() {
        return this.left.length;
    }

    startMs() {
        return this.timestamp.getMilliseconds() + this.idx / this.sampleFormat.msRate();
    }

    durationMs() {
        return (this.left.length - this.idx) / this.sampleFormat.msRate();
    }

    isEndOfChunk() {
        return this.idx >= this.left.length;
    }

    skipFrames(frames) {
        const skip = Math.max(0, Math.min(Math.floor(frames), this.left.length - this.idx));
        this.idx += skip;
        return skip;
    }

    copyFrames(targetLeft, targetRight, targetOffset, maxFrames) {
        const avail = this.left.length - this.idx;
        const count = Math.max(0, Math.min(avail, maxFrames));
        if (count > 0) {
            targetLeft.set(this.left.subarray(this.idx, this.idx + count), targetOffset);
            targetRight.set(this.right.subarray(this.idx, this.idx + count), targetOffset);
            this.idx += count;
        }
        return count;
    }
}

// ─── Decoders: PCM + FLAC (libflac.js WASM) ─────────────────────────────────

class PcmDecoder {
    constructor() {
        this.sampleFormat = new SampleFormat();
    }

    setHeader(buffer) {
        const view = new DataView(buffer);
        this.sampleFormat.rate = view.getUint32(24, true);
        this.sampleFormat.channels = view.getUint16(22, true);
        this.sampleFormat.bits = view.getUint16(34, true);
        return this.sampleFormat;
    }

    decode(wireChunk) {
        const fmt = this.sampleFormat;
        const frameSize = fmt.frameSize();
        const frames = Math.floor(wireChunk.payload.byteLength / frameSize);
        if (frames <= 0) return null;

        const left = new Float32Array(frames);
        const right = new Float32Array(frames);
        const normalize = 2 ** (fmt.bits - 1);

        if (fmt.bits >= 24) {
            const src = new Int32Array(wireChunk.payload, 0, frames * fmt.channels);
            for (let i = 0; i < frames; i++) {
                left[i] = src[i * fmt.channels] / normalize;
                right[i] = fmt.channels > 1 ? src[i * fmt.channels + 1] / normalize : left[i];
            }
        } else {
            const src = new Int16Array(wireChunk.payload, 0, frames * fmt.channels);
            for (let i = 0; i < frames; i++) {
                left[i] = src[i * fmt.channels] / normalize;
                right[i] = fmt.channels > 1 ? src[i * fmt.channels + 1] / normalize : left[i];
            }
        }
        return new DecodedChunk(wireChunk.timestamp, fmt, left, right);
    }

    destroy() {}
}

function _readSignedLeSamples(channelBytes, frames, bitsPerSample) {
    const out = new Float32Array(frames);
    if (!channelBytes || frames <= 0) return out;
    const bytesPerSample = Math.max(1, Math.round(channelBytes.byteLength / frames));
    const view = new DataView(channelBytes.buffer, channelBytes.byteOffset, channelBytes.byteLength);
    const norm = Math.pow(2, bitsPerSample - 1);

    for (let i = 0; i < frames; i++) {
        const off = i * bytesPerSample;
        if (off + bytesPerSample > channelBytes.byteLength) break;
        let sample = 0;
        if (bytesPerSample === 1) {
            sample = view.getInt8(off);
        } else if (bytesPerSample === 2) {
            sample = view.getInt16(off, true);
        } else if (bytesPerSample === 3) {
            sample = view.getUint8(off) | (view.getUint8(off + 1) << 8) | (view.getInt8(off + 2) << 16);
        } else {
            sample = view.getInt32(off, true);
        }
        out[i] = sample / norm;
    }
    return out;
}

class FlacDecoder {
    constructor(logFn) {
        this._log = logFn || (() => {});
        this.sampleFormat = new SampleFormat();
        this._decoder = 0;
        this._ready = false;
        this._header = null;
        this._inputBytes = new Uint8Array(0);
        this._inputOffset = 0;
        this._pendingChunks = [];
        this._outLeft = [];
        this._outRight = [];
        this._outFrames = 0;
        this._onReadyChunks = null;
        this._destroyed = false;
    }

    setHeader(buffer, onReadyChunks) {
        this._header = new Uint8Array(buffer.slice(0));
        this._onReadyChunks = onReadyChunks || null;
        const parsed = parseFlacStreamInfo(buffer);
        if (parsed) {
            this.sampleFormat = parsed;
        }
        this._ensureWasmReady();
        return this.sampleFormat;
    }

    _ensureWasmReady() {
        const flac = window.Flac;
        if (!flac) {
            this._log('libflac.js not loaded');
            return;
        }
        if (typeof flac.isReady === 'function' && flac.isReady()) {
            this._initDecoder();
            return;
        }
        if (typeof flac.on === 'function') {
            flac.on('ready', () => {
                if (!this._destroyed) this._initDecoder();
            });
        } else {
            const prev = flac.onready;
            flac.onready = () => {
                if (typeof prev === 'function') prev();
                if (!this._destroyed) this._initDecoder();
            };
        }
    }

    _initDecoder() {
        if (this._ready || this._destroyed || !this._header) return;
        const flac = window.Flac;
        const dec = flac.create_libflac_decoder(false);
        if (!dec) {
            this._log('Failed to create libflac decoder');
            return;
        }
        this._decoder = dec;
        this._inputBytes = this._header;
        this._inputOffset = 0;

        const readCb = (maxBytes) => {
            const remaining = this._inputBytes.byteLength - this._inputOffset;
            if (remaining <= 0) {
                return { buffer: new Uint8Array(0), readDataLength: 0, error: false };
            }
            const len = Math.min(remaining, maxBytes);
            const slice = this._inputBytes.subarray(this._inputOffset, this._inputOffset + len);
            this._inputOffset += len;
            return { buffer: slice, readDataLength: len, error: false };
        };

        const writeCb = (data, frameHeader) => {
            if (!data || !data.length) return;
            const frames = frameHeader.blocksize || 0;
            const bps = frameHeader.bitsPerSample || this.sampleFormat.bits || 16;
            const left = _readSignedLeSamples(data[0], frames, bps);
            const right = data.length > 1 ? _readSignedLeSamples(data[1], frames, bps) : left;
            this._outLeft.push(left);
            this._outRight.push(right);
            this._outFrames += frames;
        };

        const errorCb = (errCode, errMsg) => {
            this._log('FLAC decode warning:', errCode, errMsg);
        };

        const metadataCb = (meta) => {
            if (meta && meta.sampleRate) {
                this.sampleFormat.rate = meta.sampleRate;
                this.sampleFormat.channels = meta.channels;
                this.sampleFormat.bits = meta.bitsPerSample;
            }
        };

        const status = flac.init_decoder_stream(dec, readCb, writeCb, errorCb, metadataCb);
        if (status !== 0) {
            this._log('init_decoder_stream failed:', status);
            flac.FLAC__stream_decoder_delete(dec);
            this._decoder = 0;
            return;
        }

        flac.FLAC__stream_decoder_process_until_end_of_metadata(dec);
        this._ready = true;
        this._inputBytes = new Uint8Array(0);
        this._inputOffset = 0;

        // Flush any chunks buffered while WASM was initializing.
        if (this._pendingChunks.length && this._onReadyChunks) {
            const queued = this._pendingChunks.splice(0);
            const decodedList = [];
            for (const wc of queued) {
                const d = this.decode(wc);
                if (d) decodedList.push(d);
            }
            if (decodedList.length) this._onReadyChunks(decodedList);
        }
    }

    decode(wireChunk) {
        if (!this._ready) {
            if (this._pendingChunks.length < 30) {
                this._pendingChunks.push(wireChunk);
            }
            return null;
        }
        const flac = window.Flac;
        this._inputBytes = new Uint8Array(wireChunk.payload);
        this._inputOffset = 0;
        this._outLeft = [];
        this._outRight = [];
        this._outFrames = 0;

        let guard = 0;
        while (this._inputOffset < this._inputBytes.byteLength && guard++ < 64) {
            const ok = flac.FLAC__stream_decoder_process_single(this._decoder);
            const state = flac.FLAC__stream_decoder_get_state(this._decoder);
            if (!ok || state >= 4) {
                // Reset decoder stream position for next independent frame chunk.
                if (typeof flac.FLAC__stream_decoder_flush === 'function') {
                    flac.FLAC__stream_decoder_flush(this._decoder);
                }
                break;
            }
        }

        if (this._outFrames <= 0) return null;
        if (this._outLeft.length === 1) {
            return new DecodedChunk(wireChunk.timestamp, this.sampleFormat, this._outLeft[0], this._outRight[0]);
        }

        const left = new Float32Array(this._outFrames);
        const right = new Float32Array(this._outFrames);
        let offset = 0;
        for (let i = 0; i < this._outLeft.length; i++) {
            left.set(this._outLeft[i], offset);
            right.set(this._outRight[i], offset);
            offset += this._outLeft[i].length;
        }
        return new DecodedChunk(wireChunk.timestamp, this.sampleFormat, left, right);
    }

    destroy() {
        this._destroyed = true;
        this._ready = false;
        this._pendingChunks.length = 0;
        if (this._decoder && window.Flac) {
            try {
                window.Flac.FLAC__stream_decoder_finish(this._decoder);
                window.Flac.FLAC__stream_decoder_delete(this._decoder);
            } catch (_) {}
        }
        this._decoder = 0;
    }
}

// ─── Time Synchronization ───────────────────────────────────────────────────

class TimeProvider {
    constructor() {
        this.ctx = null;
        this.diffBuffer = [];
        this.diff = 0;
    }

    setAudioContext(ctx) {
        this.ctx = ctx;
        this.reset();
    }

    reset() {
        this.diffBuffer.length = 0;
        this.diff = 0;
    }

    setDiff(c2s, s2c) {
        if (this.now() === 0) {
            this.reset();
            return;
        }
        if (this.diffBuffer.push((c2s - s2c) / 2) > 100) {
            this.diffBuffer.shift();
        }
        const sorted = [...this.diffBuffer].sort((a, b) => a - b);
        this.diff = sorted[Math.floor(sorted.length / 2)];
    }

    now() {
        if (!this.ctx) return performance.now();
        if (typeof this.ctx.getOutputTimestamp === 'function') {
            const ts = this.ctx.getOutputTimestamp();
            if (ts && ts.contextTime > 0) {
                return ts.contextTime * 1000;
            }
        }
        return this.ctx.currentTime * 1000;
    }

    nowSec() {
        return this.now() / 1000;
    }

    serverNow() {
        return this.now() + this.diff;
    }

    serverTime(localMs) {
        return localMs + this.diff;
    }
}

// ─── AudioStream (click-free playbackRate soft sync) ────────────────────────

class AudioStream {
    constructor(timeProvider, sampleFormat, bufferMs, logFn) {
        this._timeProvider = timeProvider;
        this._sampleFormat = sampleFormat;
        this._bufferMs = bufferMs;
        this._log = logFn || (() => {});
        this.chunks = [];
        this.chunk = null;
        this.lastAgeMs = 0;
    }

    addChunk(chunk) {
        this.chunks.push(chunk);
        while (this.chunks.length > 0) {
            const age = this._timeProvider.serverNow() - this.chunks[0].timestamp.getMilliseconds();
            if (age > 5000 + this._bufferMs) {
                this.chunks.shift();
                this._log('Dropping stale chunk, age:', age.toFixed(1));
            } else {
                break;
            }
        }
    }

    getNextBuffer(buffer, playTimeMs) {
        if (!this.chunk) {
            this.chunk = this.chunks.shift() || null;
        }

        const frames = buffer.length;
        const left = buffer.getChannelData(0);
        const right = buffer.getChannelData(1);
        let pos = 0;
        let playbackRate = 1.0;

        const serverPlayTimeMs = this._timeProvider.serverTime(playTimeMs);
        if (this.chunk) {
            let age = serverPlayTimeMs - this.chunk.startMs();
            const reqDurationMs = frames / this._sampleFormat.msRate();
            this.lastAgeMs = age;

            if (age < -reqDurationMs) {
                // Chunk belongs further in the future — output silence cleanly.
                left.fill(0);
                right.fill(0);
                return 1.0;
            }

            if (Math.abs(age) > 50) {
                // Hard sync only on large drift (>50 ms).
                while (this.chunk && age > this.chunk.durationMs()) {
                    this.chunk = this.chunks.shift() || null;
                    if (!this.chunk) break;
                    age = serverPlayTimeMs - this.chunk.startMs();
                }
                if (this.chunk) {
                    if (age > 0) {
                        this._log('Hard sync forward:', age.toFixed(1), 'ms');
                        this.chunk.skipFrames(age * this.chunk.sampleFormat.msRate());
                    } else if (age < 0) {
                        const silent = Math.min(frames, Math.floor(-age * this.chunk.sampleFormat.msRate()));
                        left.fill(0, 0, silent);
                        right.fill(0, 0, silent);
                        pos = silent;
                    }
                }
            } else {
                playbackRate = computeSoftSyncRate(age);
            }

            while (pos < frames && this.chunk) {
                pos += this.chunk.copyFrames(left, right, pos, frames - pos);
                if (this.chunk.isEndOfChunk()) {
                    this.chunk = this.chunks.shift() || null;
                }
            }
        }

        if (pos < frames) {
            left.fill(0, pos);
            right.fill(0, pos);
        }
        return playbackRate;
    }
}

// ─── SnapClient wrapper ─────────────────────────────────────────────────────

class SnapClient {
    constructor(options = {}) {
        this._ws = null;
        this._ctx = null;
        this._gainNode = null;
        this._connected = false;
        this._connecting = false;
        this._playing = false;
        this._lastError = '';
        this._onStateChange = null;
        this._onSettingsChange = null;

        this._clientId = getSnapClientId();
        this._clientName = options.clientName || `Browser (${navigator.platform || 'web'})`;
        this._debug = Boolean(options.debug);

        this._timeProvider = new TimeProvider();
        this._stream = null;
        this._decoder = null;
        this._codec = '';
        this._sampleFormat = null;
        this._serverSettings = null;
        this._volume = 100;
        this._muted = false;
        this._msgId = 0;
        this._syncHandle = null;

        this._playTime = 0;
        this._playGen = 0;
        this._audioBuffers = [];
        this._freeBuffers = [];
        this._bufferDurationMs = 80;
        this._bufferFrameCount = 3528;
        this._audioBufferCount = 3;
        this._bufferMs = 1000;
        this._latency = 0;
        this._manualLatencyMs = this._clampLatency(options.manualLatencyMs);

        this._autoReconnect = false;
        this._reconnectUrl = null;
        this._reconnectTimer = null;
        this._reconnectDelay = 1000;
    }

    _log(...args) {
        if (this._debug) console.log('[SnapClient]', ...args);
    }

    get clientId() { return this._clientId; }
    get connected() { return this._connected; }
    get connecting() { return this._connecting; }
    get playing() { return this._playing; }
    get lastError() { return this._lastError; }
    get codec() { return this._codec; }
    get volume() { return this._volume; }
    get muted() { return this._muted; }
    get bufferMs() { return this._bufferMs; }
    get manualLatencyMs() { return this._manualLatencyMs; }
    get sampleFormat() { return this._sampleFormat; }
    set onStateChange(fn) { this._onStateChange = fn; }
    set onSettingsChange(fn) { this._onSettingsChange = fn; }

    _clampLatency(ms) {
        const val = parseFloat(ms);
        if (!Number.isFinite(val)) return 0;
        return Math.max(-500, Math.min(500, Math.round(val)));
    }

    setManualLatency(ms) {
        this._manualLatencyMs = this._clampLatency(ms);
        this._log('Manual latency offset:', this._manualLatencyMs, 'ms');
    }

    configure({ clientName, debug, manualLatencyMs } = {}) {
        if (typeof clientName === 'string' && clientName.trim()) {
            this._clientName = clientName.trim();
        }
        if (typeof debug === 'boolean') {
            this._debug = debug;
        }
        if (manualLatencyMs !== undefined) {
            this._manualLatencyMs = this._clampLatency(manualLatencyMs);
        }
    }

    connect(streamUrl) {
        if (this._ws) this._closeWs();
        this._autoReconnect = true;
        this._reconnectUrl = streamUrl || wsUrl('/stream');
        this._reconnectDelay = 1000;
        this._connecting = true;
        this._lastError = '';
        this._clearReconnectTimer();
        // Unlock AudioContext inside the user gesture call stack.
        this._setupAudioContext();
        if (this._ctx && this._ctx.state === 'suspended') {
            this._ctx.resume().catch(() => {});
        }
        this._notifyState();
        this._doConnect(this._reconnectUrl);
    }

    disconnect() {
        this._autoReconnect = false;
        this._clearReconnectTimer();
        if (this._syncHandle) {
            clearInterval(this._syncHandle);
            this._syncHandle = null;
        }
        this._stopAudio();
        this._closeWs();
        if (this._decoder) {
            this._decoder.destroy();
            this._decoder = null;
        }
        if (this._ctx) {
            this._ctx.close().catch(() => {});
            this._ctx = null;
            this._gainNode = null;
        }
        this._connected = false;
        this._connecting = false;
        this._playing = false;
        this._lastError = '';
        this._codec = '';
        this._stream = null;
        this._sampleFormat = null;
        this._notifyState();
    }

    syncServerVolume(volumePercent, muted) {
        this._volume = Math.max(0, Math.min(100, volumePercent));
        this._muted = Boolean(muted);
        this._applyGain();
        if (this._onSettingsChange) {
            this._onSettingsChange({ volume: this._volume, muted: this._muted });
        }
    }

    _applyGain() {
        if (this._gainNode) {
            this._gainNode.gain.value = this._muted ? 0 : this._volume / 100;
        }
    }

    _notifyState() {
        if (this._onStateChange) this._onStateChange(this._connected, this._playing);
    }

    _doConnect(url) {
        this._closeWs();
        this._stopAudio();
        this._timeProvider = new TimeProvider();
        this._stream = null;
        this._playTime = 0;
        this._playing = false;

        try {
            const ws = new WebSocket(url);
            ws.binaryType = 'arraybuffer';
            this._ws = ws;

            ws.onopen = () => {
                if (ws !== this._ws) return;
                this._log('Connected to', url);
                this._connecting = false;
                this._connected = true;
                this._lastError = '';
                this._reconnectDelay = 1000;

                const hello = new HelloMessage();
                hello.hostname = this._clientName;
                hello.uniqueId = this._clientId;
                this._sendMessage(hello);

                this._syncTime();
                if (this._syncHandle) clearInterval(this._syncHandle);
                this._syncHandle = setInterval(() => this._syncTime(), 1000);
                this._notifyState();
            };

            ws.onmessage = (ev) => {
                if (ws !== this._ws) return;
                this._onMessage(ev);
            };

            ws.onclose = (ev) => {
                if (ws !== this._ws) return;
                this._log('Disconnected', ev.code, ev.reason || '');
                if (this._syncHandle) {
                    clearInterval(this._syncHandle);
                    this._syncHandle = null;
                }
                this._ws = null;
                this._stopAudio();
                this._connected = false;
                this._connecting = false;
                this._playing = false;
                if (this._autoReconnect && ev.code && ev.code !== 1000) {
                    this._lastError = ev.reason || `Closed (code ${ev.code})`;
                }
                this._notifyState();
                if (this._autoReconnect) this._scheduleReconnect();
            };

            ws.onerror = (err) => {
                if (ws !== this._ws) return;
                this._log('WebSocket error', err);
                this._lastError = 'WebSocket connection failed';
                this._notifyState();
            };
        } catch (e) {
            this._log('Failed to connect:', e);
            this._connecting = false;
            this._lastError = e.message || 'Failed to connect';
            this._notifyState();
            if (this._autoReconnect) this._scheduleReconnect();
        }
    }

    _scheduleReconnect() {
        this._clearReconnectTimer();
        this._log(`Reconnecting in ${this._reconnectDelay}ms...`);
        this._reconnectTimer = setTimeout(() => {
            this._reconnectTimer = null;
            if (this._autoReconnect && this._reconnectUrl) {
                this._connecting = true;
                this._notifyState();
                this._doConnect(this._reconnectUrl);
            }
        }, this._reconnectDelay);
        this._reconnectDelay = Math.min(this._reconnectDelay * 2, 10000);
    }

    _clearReconnectTimer() {
        if (this._reconnectTimer) {
            clearTimeout(this._reconnectTimer);
            this._reconnectTimer = null;
        }
    }

    _closeWs() {
        if (this._ws) {
            const ws = this._ws;
            this._ws = null;
            ws.onopen = null;
            ws.onmessage = null;
            ws.onerror = null;
            ws.onclose = null;
            if (ws.readyState === WebSocket.OPEN || ws.readyState === WebSocket.CONNECTING) {
                ws.close();
            }
        }
    }

    _setupAudioContext() {
        if (this._ctx) return true;
        const ACtor = window.AudioContext || window.webkitAudioContext;
        if (!ACtor) return false;
        const options = { latencyHint: 'interactive' };
        if (this._sampleFormat && this._sampleFormat.rate) {
            options.sampleRate = this._sampleFormat.rate;
        }
        this._ctx = new ACtor(options);
        this._gainNode = this._ctx.createGain();
        this._gainNode.connect(this._ctx.destination);
        this._applyGain();
        return true;
    }

    _stopAudio() {
        this._playGen += 1;
        while (this._audioBuffers.length > 0) {
            const buf = this._audioBuffers.pop();
            buf.source.onended = null;
            try { buf.source.stop(); } catch (_) {}
        }
        this._freeBuffers.length = 0;
        this._playing = false;
    }

    _onMessage(msg) {
        if (!(msg.data instanceof ArrayBuffer) || msg.data.byteLength < 26) return;
        const view = new DataView(msg.data);
        const type = view.getUint16(0, true);

        if (type === 1) {
            const codecMsg = new CodecMessage(msg.data);
            this._codec = codecMsg.codec;
            this._log('Codec:', this._codec);

            if (this._decoder) {
                this._decoder.destroy();
                this._decoder = null;
            }

            if (this._codec === 'flac') {
                this._decoder = new FlacDecoder((...a) => this._log(...a));
                this._sampleFormat = this._decoder.setHeader(codecMsg.payload, (chunks) => {
                    if (this._stream) {
                        for (const c of chunks) this._stream.addChunk(c);
                    }
                });
            } else if (this._codec === 'pcm') {
                this._decoder = new PcmDecoder();
                this._sampleFormat = this._decoder.setHeader(codecMsg.payload);
            } else {
                console.error(`[SnapClient] Unsupported codec: ${this._codec}`);
                this._notifyState();
                return;
            }

            if (this._sampleFormat.rate && this._ctx && this._sampleFormat.rate !== this._ctx.sampleRate) {
                this._stopAudio();
                this._ctx.close().catch(() => {});
                this._ctx = null;
                this._gainNode = null;
            }

            if (!this._setupAudioContext()) return;
            this._ctx.resume().catch(() => {});
            this._timeProvider.setAudioContext(this._ctx);
            this._applyGain();

            this._bufferFrameCount = Math.max(
                512,
                Math.floor(this._bufferDurationMs * this._sampleFormat.msRate())
            );
            this._latency = (this._ctx.baseLatency || 0) + (this._ctx.outputLatency || 0);
            this._stream = new AudioStream(
                this._timeProvider,
                this._sampleFormat,
                this._bufferMs,
                (...a) => this._log(...a)
            );
            this._stopAudio();
            this._play();

        } else if (type === 2) {
            if (!this._decoder || !this._stream) return;
            const decoded = this._decoder.decode(new WireChunkMessage(msg.data));
            if (decoded) this._stream.addChunk(decoded);

        } else if (type === 3) {
            this._serverSettings = new ServerSettingsMessage(msg.data);
            this._bufferMs = this._serverSettings.bufferMs - this._serverSettings.latency;
            this.syncServerVolume(this._serverSettings.volumePercent, this._serverSettings.muted);
            this._log('ServerSettings:', this._serverSettings);

        } else if (type === 4) {
            const time = new TimeMessage(msg.data);
            this._timeProvider.setDiff(
                time.latency.getMilliseconds(),
                this._timeProvider.now() - time.sent.getMilliseconds()
            );
        }
    }

    _sendMessage(msg) {
        msg.sent = new Tv();
        msg.sent.setMilliseconds(this._timeProvider.now());
        msg.id = ++this._msgId;
        if (this._ws && this._ws.readyState === WebSocket.OPEN) {
            this._ws.send(msg.serialize());
        }
    }

    _syncTime() {
        const t = new TimeMessage();
        t.latency.setMilliseconds(this._timeProvider.now());
        this._sendMessage(t);
    }

    _play() {
        if (!this._ctx || !this._stream) return;
        const gen = this._playGen;
        this._playTime = this._timeProvider.nowSec() + 0.12;
        for (let i = 0; i < this._audioBufferCount; i++) {
            this._playNext(gen);
        }
    }

    _playNext(gen) {
        if (gen !== this._playGen || !this._ctx || !this._stream || !this._connected) return;

        const nowSec = this._timeProvider.nowSec();
        if (this._playTime < nowSec) {
            this._playTime = nowSec + 0.04;
        }

        const buffer = this._freeBuffers.pop() || this._ctx.createBuffer(
            2,
            this._bufferFrameCount,
            this._sampleFormat.rate
        );
        // Positive manualLatencyMs delays playback later; negative advances it earlier.
        const playTimeMs = (this._playTime + this._latency) * 1000 - this._bufferMs - this._manualLatencyMs;
        const rate = this._stream.getNextBuffer(buffer, playTimeMs);

        const source = this._ctx.createBufferSource();
        source.buffer = buffer;
        source.playbackRate.value = rate;
        source.connect(this._gainNode);

        const entry = { buffer, source };
        this._audioBuffers.push(entry);
        source.onended = () => {
            if (gen !== this._playGen) return;
            const idx = this._audioBuffers.indexOf(entry);
            if (idx !== -1) {
                this._freeBuffers.push(this._audioBuffers.splice(idx, 1)[0].buffer);
            }
            this._playNext(gen);
        };
        source.start(this._playTime);
        this._playTime += (this._bufferFrameCount / rate) / this._sampleFormat.rate;

        if (!this._playing) {
            this._playing = true;
            this._notifyState();
        }
    }
}

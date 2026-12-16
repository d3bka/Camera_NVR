// Camera NVR live player: MSE (fMP4 over WebSocket) with automatic MJPEG fallback.
// Own implementation (no go2rtc player): 'sequence' mode = no timestamp gaps, and every failure is reported.
const CANDIDATES = ['avc1.640029', 'avc1.64002A', 'avc1.640033', 'hvc1.1.6.L153.B0', 'mp4a.40.2', 'mp4a.40.5', 'flac', 'opus'];
const MS = window.ManagedMediaSource || window.MediaSource;

export class LivePlayer {
  constructor(box, cid, opts = {}) {
    this.box = box; this.cid = cid; this.fallbackAfter = opts.fallbackAfter || 8000;
    this.st = {mode: 'mse', rx: 0, frames: 0, err: '', codec: ''};
    this.variant = '';  // '' camera stream as is, 't' H.264 transcode on the server
    this.closed = false;
    this.start();
    this.timer = setInterval(() => this.watch(), 1000);
  }
  wsUrl(q = '') { return location.origin.replace(/^http/, 'ws') + '/live/ws/' + this.cid + q; }
  start() {
    if (!MS) return this.jpeg('браузер без MediaSource');
    this.st.mode = 'mse';
    const v = this.video = document.createElement('video');
    v.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block'; v.muted = true; v.playsInline = true; v.autoplay = true; v.controls = false;
    this.box.appendChild(v);
    const ms = this.ms = new MS();
    v.disableRemotePlayback = true;
    if (window.ManagedMediaSource && MS === window.ManagedMediaSource) v.srcObject = ms; else v.src = URL.createObjectURL(ms);
    this.t0 = Date.now(); this.queue = [];
    ms.addEventListener('sourceopen', () => {
      const ws = this.ws = new WebSocket(this.wsUrl('?v=' + this.variant)); ws.binaryType = 'arraybuffer';
      ws.onopen = () => {
        const codecs = CANDIDATES.filter(c => MS.isTypeSupported(`video/mp4; codecs="${c}"`)).join();
        ws.send(JSON.stringify({type: 'mse', value: codecs}));
      };
      ws.onmessage = ev => {
        if (typeof ev.data === 'string') {
          const m = JSON.parse(ev.data);
          if (m.type === 'mse') {
            this.st.codec = m.value;
            try { this.sb = ms.addSourceBuffer(m.value); this.sb.mode = 'sequence'; }
            catch (e) { return this.fail('кодек не поддерживается браузером: ' + m.value); }
            this.sb.addEventListener('updateend', () => this.pump());
            this.sb.addEventListener('error', () => this.fail('ошибка декодера'));
            v.onerror = () => this.fail('видео: ' + (v.error ? v.error.code + ' ' + (v.error.message || '') : 'ошибка'));
          } else if (m.type === 'error') this.fail('go2rtc: ' + m.value);
          return;
        }
        this.st.rx += ev.data.byteLength; this.queue.push(new Uint8Array(ev.data)); this.pump();
      };
      ws.onclose = ev => { if (!this.closed && this.st.mode === 'mse') { this.st.err = 'соединение закрыто (' + ev.code + ')'; this.retry(); } };
    }, {once: true});
  }
  pump() {
    const sb = this.sb, v = this.video;
    if (!sb || sb.updating || !this.queue.length) return;
    let n = 0; for (const q of this.queue) n += q.length;
    const buf = new Uint8Array(n); let o = 0;
    for (const q of this.queue) { buf.set(q, o); o += q.length; }
    this.queue = [];
    try {
      const b = sb.buffered;
      if (b.length && b.end(b.length - 1) - b.start(0) > 20) { sb.remove(b.start(0), b.end(b.length - 1) - 8); this.queue.unshift(buf); return; }
      sb.appendBuffer(buf);
    } catch (e) { this.fail('appendBuffer: ' + e.name); return; }
    if (v.buffered.length) {
      const end = v.buffered.end(v.buffered.length - 1), start = v.buffered.start(0);
      if (v.currentTime < start || end - v.currentTime > 3) v.currentTime = Math.max(start, end - 0.4);
      if (v.paused) v.play().catch(() => {});
    }
  }
  watch() {
    if (!this.box.isConnected) return this.destroy();
    const v = this.video;
    if (this.st.mode === 'mse' && v) {
      if (v.readyState >= 2) { if (v.currentTime !== this.lastT) { this.lastT = v.currentTime; this.st.frames++; this.liveAt = Date.now(); this.st.err = ''; } }
      if (v.paused && v.readyState >= 2) v.play().catch(() => {});
      const idle = Date.now() - (this.liveAt || this.t0);
      if (idle > (this.variant ? 12000 : 6000)) this.fail(this.st.err || (this.st.rx ? 'MSE: данные есть, кадров нет' : 'MSE: нет данных'));
    }
  }
  get live() { return this.st.mode === 'jpeg' ? Date.now() - (this.liveAt || 0) < 5000 : Date.now() - (this.liveAt || 0) < 4000; }
  info() {
    const v = this.video, b = v && v.buffered; let r = '';
    if (b) for (let i = 0; i < b.length; i++) r += b.start(i).toFixed(1) + '-' + b.end(i).toFixed(1) + ' ';
    return `режим ${this.st.mode.toUpperCase()}${this.variant && this.st.mode === 'mse' ? '+перекодирование' : ''} · браузер получил ${Math.round(this.st.rx / 1024)} КБ` +
      (this.st.codec ? ` · ${this.st.codec}` : '') + (v ? ` · rs=${v.readyState} t=${v.currentTime.toFixed(1)} buf=${r || 'пусто'}` : '') +
      (this.st.err ? ` · ${this.st.err}` : '');
  }
  fail(msg) {
    this.st.err = msg;
    if (this.st.mode !== 'mse') return;
    if (!this.variant && MS && /codecs not matched/.test(msg)) {  // H.265 etc.: let the server re-encode to H.264
      this.teardown(); this.variant = 't'; this.st.rx = 0; this.st.codec = ''; this.liveAt = 0; this.start(); return;
    }
    this.jpeg(msg);
  }
  retry() { if (this.retrying) return; this.retrying = true; setTimeout(() => { this.retrying = false; if (this.closed || this.st.mode !== 'mse') return; this.teardown(); this.start(); }, 3000); }
  teardown() {
    if (this.ws) { this.ws.onclose = null; this.ws.onmessage = null; try { this.ws.close(); } catch (e) {} this.ws = null; }
    if (this.video) { this.video.onerror = null; this.video.removeAttribute('src'); this.video.load(); this.video.remove(); this.video = null; }
    this.sb = null; this.ms = null;
  }
  mjpeg(reason) { this.jpeg(reason); }
  // Most robust mode: single JPEG frames straight from the camera/NVR over plain HTTPS requests.
  jpeg(reason) {
    if (this.st.mode === 'jpeg') return;
    this.teardown();
    this.st.mode = 'jpeg'; this.st.err = reason || '';
    const img = this.img = document.createElement('img');
    img.className = 'mj'; img.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block'; this.box.appendChild(img);
    const loop = async () => {
      while (!this.closed) {
        const t = Date.now();
        try {
          const r = await fetch('/live/frame/' + this.cid + '?t=' + t, {cache: 'no-store', credentials: 'same-origin'});
          if (!r.ok) throw new Error('HTTP ' + r.status);
          const blob = await r.blob(); this.st.rx += blob.size;
          const url = URL.createObjectURL(blob);
          await new Promise(res => { img.onload = img.onerror = res; img.src = url; });
          URL.revokeObjectURL(url); this.liveAt = Date.now(); this.st.frames++; this.st.err = '';
        } catch (e) { this.st.err = 'кадр: ' + e.message; await new Promise(r => setTimeout(r, 2000)); }
        const big = this.box.clientWidth > 700;  // enlarged camera: faster
        await new Promise(r => setTimeout(r, Math.max(0, (big ? 300 : 900) - (Date.now() - t))));
      }
    };
    loop();
  }
  destroy() { this.closed = true; clearInterval(this.timer); this.teardown(); if (this.img) this.img.remove(); }
}

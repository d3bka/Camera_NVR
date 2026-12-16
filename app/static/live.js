// Camera NVR live player.
// 1) MP4: camera stream remuxed (no re-encoding, full fps) by ffmpeg on the agent/server -> WebSocket -> MSE.
// 2) Fallback: JPEG frames straight from the camera/NVR over plain HTTPS.
const MS = window.ManagedMediaSource || window.MediaSource;

function findBox(u8, name) {
  const a = name.charCodeAt(0), b = name.charCodeAt(1), c = name.charCodeAt(2), d = name.charCodeAt(3);
  for (let i = 4; i < u8.length - 4; i++) if (u8[i] === a && u8[i + 1] === b && u8[i + 2] === c && u8[i + 3] === d) return i;
  return -1;
}
function codecOf(init) {
  const h = x => x.toString(16).padStart(2, '0');
  const i = findBox(init, 'avcC');
  if (i > 0) return `avc1.${h(init[i + 5])}${h(init[i + 6])}${h(init[i + 7])}`;
  if (findBox(init, 'hvcC') > 0) return 'hvc1.1.6.L120.90';
  return 'avc1.640029';
}

export class LivePlayer {
  constructor(box, cid, opts = {}) {
    this.box = box; this.cid = cid;
    this.hi = opts.hi !== undefined ? opts.hi : box.clientWidth > 900;  // big view: main (full quality) stream
    this.at = opts.at || 0;  // archive: play the NVR recording from this unix time
    for (const k in localStorage) if (/^enc\d+$/.test(k)) localStorage.removeItem(k);
    this.st = {mode: 'mp4', rx: 0, frames: 0, err: '', codec: '', srv: 0};
    this.closed = false; this.attempts = 0;
    this.enc = Date.now() - (+localStorage['x264_' + cid] || 0) < 6 * 3600e3;  // needed a clean re-encode recently (re-checked after 6 h)
    MS ? this.start() : this.jpeg('браузер без MediaSource');
    this.timer = setInterval(() => this.watch(), 1000);
  }
  start() {
    this.attempts++;
    const v = this.video = document.createElement('video');
    v.style.cssText = 'position:absolute;inset:0;width:100%;height:100%;display:block';
    v.muted = true; v.playsInline = true; v.autoplay = true; v.controls = false; v.disableRemotePlayback = true;
    this.box.appendChild(v);
    const ms = this.ms = new MS();
    if (window.ManagedMediaSource && MS === window.ManagedMediaSource) v.srcObject = ms; else v.src = URL.createObjectURL(ms);
    v.onerror = () => this.fail('видео: ' + (v.error ? v.error.code + ' ' + (v.error.message || '') : 'ошибка'));
    this.t0 = Date.now(); this.queue = []; this.sb = null; this.liveAt = 0;
    ms.addEventListener('sourceopen', () => {
      const ws = this.ws = new WebSocket(location.origin.replace(/^http/, 'ws') + `/live/mp4/${this.cid}?q=${this.hi ? 'hi' : 'lo'}&enc=${this.enc ? 1 : 0}${this.at ? '&at=' + this.at : ''}`);
      ws.binaryType = 'arraybuffer';
      ws.onmessage = ev => {
        if (typeof ev.data === 'string') {
          const m = JSON.parse(ev.data);
          if (m.type === 'status') { this.st.srv = m.bytes; if (m.error) this.st.err = m.error; if (m.dead) this.dead = true; }
          return;
        }
        const u8 = new Uint8Array(ev.data); this.st.rx += u8.length;
        if (findBox(u8.subarray(0, 16), 'ftyp') === 4) {  // (new) init segment
          const codec = codecOf(u8);
          if (this.sb) { if (this.st.codec !== codec) return this.restart('новый поток'); this.queue.push(u8); return this.pump(); }
          this.st.codec = codec;
          const type = `video/mp4; codecs="${codec}"`;
          if (!MS.isTypeSupported(type)) return this.fail('браузер не умеет ' + codec + (codec.startsWith('hvc') ? ' (H.265: включите H.264 в NVR)' : ''));
          try { this.sb = ms.addSourceBuffer(type); this.sb.mode = 'sequence'; } catch (e) { return this.fail('addSourceBuffer: ' + e.name); }
          this.sb.addEventListener('updateend', () => this.pump());
        }
        this.queue.push(u8); this.pump();
      };
      ws.onclose = () => { if (!this.closed && this.st.mode === 'mp4') this.restart('соединение закрыто'); };
    }, {once: true});
  }
  pump() {
    const sb = this.sb, v = this.video;
    if (!sb || sb.updating || !this.queue.length || !this.ms || this.ms.readyState !== 'open') return;
    const b = sb.buffered;
    if (b.length && v.currentTime - b.start(0) > 15) { try { sb.remove(b.start(0), v.currentTime - 5); return; } catch (e) {} }
    let n = 0; for (const q of this.queue) n += q.length;
    const buf = new Uint8Array(n); let o = 0;
    for (const q of this.queue) { buf.set(q, o); o += q.length; }
    this.queue = [];
    try { sb.appendBuffer(buf); } catch (e) { this.fail('appendBuffer: ' + e.name); }
  }
  watch() {
    if (!this.box.isConnected) return this.destroy();
    const v = this.video;
    if (this.st.mode !== 'mp4' || !v) return;
    const b = v.buffered;
    if (b.length) {
      const start = b.start(0), end = b.end(b.length - 1);
      if (v.currentTime < start) v.currentTime = start;
      // stay live: jump if we fell behind, otherwise play slightly faster to catch up
      // (first time: the server replays the GOP from the last keyframe, jump straight to its live end)
      if (!this.at && end - v.currentTime > (this.jumped ? 3 : 0.8)) { v.currentTime = end - 0.3; this.jumped = true; }
      v.playbackRate = !this.at && end - v.currentTime > 1.2 ? 1.1 : 1;
      if (v.paused) v.play().catch(() => {});
    }
    if (v.readyState >= 2 && v.currentTime !== this.lastT) { this.lastT = v.currentTime; this.liveAt = Date.now(); this.st.frames++; this.st.err = ''; }
    // no picture for 15 s (first keyframe can take a few seconds): use JPEG frames
    if (Date.now() - (this.liveAt || this.t0) > 15000) this.fail(this.st.err || (this.st.rx ? 'данные есть, кадров нет' : 'видео не пришло'));
  }
  get live() { return Date.now() - (this.liveAt || 0) < (this.st.mode === 'jpeg' ? 5000 : 4000); }
  info() {
    const v = this.video, b = v && v.buffered; let r = '';
    if (b) for (let i = 0; i < b.length; i++) r += b.start(i).toFixed(1) + '-' + b.end(i).toFixed(1) + ' ';
    return `режим ${this.st.mode.toUpperCase()}${this.enc && this.st.mode === 'mp4' ? '+H264' : ''}${this.hi ? ' HD' : ''} · браузер получил ${Math.round(this.st.rx / 1024)} КБ` +
      (this.st.srv ? ` · сервер получил ${Math.round(this.st.srv / 1024)} КБ` : '') + (this.st.codec ? ` · ${this.st.codec}` : '') +
      (v ? ` · rs=${v.readyState} t=${v.currentTime.toFixed(1)} buf=${r || 'пусто'}` : '') + (this.st.err ? ` · ${this.st.err}` : '');
  }
  restart(why) {
    if (this.at && (this.liveAt || this.dead)) {  // archive ended: keep the picture, just stop
      if (this.ws) { this.ws.onclose = null; try { this.ws.close(); } catch (e) {} this.ws = null; }
      this.st.err = this.st.err || why; this.st.mode = 'end'; if (!this.liveAt) this.teardown(); return;
    }
    this.st.err = why; this.teardown();
    if (this.closed) return;
    if (this.dead || (this.attempts >= 3 && !this.everLive)) return this.fail(this.st.err || why);
    setTimeout(() => { if (!this.closed && this.st.mode === 'mp4') this.start(); }, 2000);
  }
  fail(msg) {
    if (this.st.mode !== 'mp4') return;
    this.st.err = msg;
    if (!this.enc && !this.dead) {  // browser rejected the camera's own stream: ask for a clean H.264 re-encode
      this.enc = true; localStorage['x264_' + this.cid] = Date.now();
      this.teardown(); this.attempts = 0; this.st.codec = '';
      return this.start();
    }
    if (this.at) { this.st.mode = 'end'; this.teardown(); return; }  // archive: no JPEG fallback, show the reason
    this.jpeg(msg);
  }
  teardown() {
    if (this.liveAt) this.everLive = true;
    if (this.ws) { this.ws.onclose = null; this.ws.onmessage = null; try { this.ws.close(); } catch (e) {} this.ws = null; }
    if (this.video) { this.video.onerror = null; this.video.removeAttribute('src'); this.video.load(); this.video.remove(); this.video = null; }
    this.sb = null; this.ms = null; this.queue = [];
  }
  // Fallback: single JPEG frames straight from the camera/NVR over plain HTTPS requests.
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
          const r = await fetch(`/live/frame/${this.cid}?hi=${this.hi ? 1 : 0}&t=${t}`, {cache: 'no-store', credentials: 'same-origin'});
          if (!r.ok) throw new Error('HTTP ' + r.status);
          const blob = await r.blob(); this.st.rx += blob.size;
          const url = URL.createObjectURL(blob);
          await new Promise(res => { img.onload = img.onerror = res; img.src = url; });
          URL.revokeObjectURL(url); this.liveAt = Date.now(); this.st.frames++;
          this.bad = 0;
        } catch (e) {  // camera/channel not answering: back off up to 30 s instead of hammering it
          this.bad = (this.bad || 0) + 1; this.st.err = 'кадр: ' + e.message;
          await new Promise(r => setTimeout(r, Math.min(30000, 2000 * 2 ** Math.min(this.bad - 1, 4))));
        }
        await new Promise(r => setTimeout(r, Math.max(0, (this.hi ? 150 : 700) - (Date.now() - t))));
      }
    };
    loop();
  }
  destroy() { this.closed = true; clearInterval(this.timer); this.teardown(); if (this.img) this.img.remove(); }
}

// Big view: show the already running light sub stream at once, switch to the HD main stream as soon as it plays.
export class SmartPlayer {
  constructor(box, cid) {
    this.box = box; this.cid = cid; this.closed = false;
    const layer = z => { const d = document.createElement('div'); d.style.cssText = `position:absolute;inset:0;z-index:${z}`; box.appendChild(d); return d; };
    this.loBox = layer(1); this.cur = this.lo = new LivePlayer(this.loBox, cid, {hi: false});
    this.hiBox = layer(0); this.hiBox.style.opacity = '0';
    this.hd = new LivePlayer(this.hiBox, cid, {hi: true});
    this.timer = setInterval(() => {
      if (!box.isConnected) return this.destroy();
      const h = this.hd;
      if (h && h.live && h.st.mode === 'mp4' && h.video && h.video.readyState >= 3) {  // HD is playing: swap
        this.hiBox.style.opacity = '1'; this.hiBox.style.zIndex = '2';
        this.cur = h; clearInterval(this.timer);
        setTimeout(() => { if (this.lo) { this.lo.destroy(); this.loBox.remove(); this.lo = null; } }, 300);
      } else if (h && h.st.mode !== 'mp4') {  // HD failed: stay on the sub stream
        h.destroy(); this.hiBox.remove(); this.hd = null; clearInterval(this.timer);
      }
    }, 200);
  }
  get live() { return this.cur.live; }
  get st() { return this.cur.st; }
  get hi() { return this.cur === this.hd; }
  get video() { return this.cur.video; }
  info() { return this.cur.info() + (this.cur === this.lo && this.hd ? ' · HD загружается…' : ''); }
  destroy() {
    this.closed = true; clearInterval(this.timer);
    if (this.lo) this.lo.destroy();
    if (this.hd) this.hd.destroy();
  }
}

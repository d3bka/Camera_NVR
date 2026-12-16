// Archive playback modal: plays the NVR recording around a moment (AI search results, snapshot strips).
import {LivePlayer} from '/static/live.js?v=10';
let P = null, cur = null;
const css = `#arc{position:fixed;inset:0;background:rgba(0,0,0,.82);z-index:1000;display:flex;align-items:center;justify-content:center;padding:16px}
#arc .w{width:min(1200px,100%);background:#0b0f17;border-radius:14px;overflow:hidden;box-shadow:0 20px 60px rgba(0,0,0,.5)}
#arc .v{position:relative;aspect-ratio:16/9;background:#000}#arc .v video{object-fit:contain}
#arc .bar{display:flex;gap:8px;align-items:center;flex-wrap:wrap;padding:10px 12px;color:#dbe2ee;font-size:14px}
#arc .bar b{margin-right:auto}#arc .st{padding:0 12px 10px;color:#8b95a7;font-size:12px}
#arc button{background:#1f2937;color:#fff;border:0;border-radius:8px;padding:7px 12px;cursor:pointer;font-size:14px}#arc button:hover{background:#374151}`;
function fmt(t) { return new Date(t * 1000).toLocaleString('ru-RU', {day: '2-digit', month: '2-digit', hour: '2-digit', minute: '2-digit', second: '2-digit'}); }
function play(at) {
  if (P) P.destroy();
  const v = document.querySelector('#arc .v'); v.replaceChildren();
  cur.at = at; document.querySelector('#arc .t').textContent = fmt(at);
  P = new LivePlayer(v, cur.cid, {hi: true, at: Math.round(at)});
}
export function openArchive(cid, at, title) {
  if (!document.getElementById('arc-css')) { const s = document.createElement('style'); s.id = 'arc-css'; s.textContent = css; document.head.appendChild(s); }
  close();
  const d = document.createElement('div'); d.id = 'arc';
  d.innerHTML = `<div class="w"><div class="v"></div><div class="bar"><b>🎞 ${title || ''} · <span class="t"></span></b>
    <button data-s="-60">⏪ 1 мин</button><button data-s="-15">−15 с</button><button data-s="15">+15 с</button><button data-s="60">1 мин ⏩</button>
    <button data-x>✕ Закрыть</button></div><div class="st">Загружаем запись с регистратора…</div></div>`;
  document.body.appendChild(d);
  d.onclick = e => {
    if (e.target === d || e.target.dataset.x !== undefined) return close();
    const s = e.target.dataset.s; if (s) play(cur.at + (+s) + (P && P.video ? P.video.currentTime : 0));
  };
  cur = {cid, at};
  play(at);
  const st = d.querySelector('.st');
  cur.timer = setInterval(() => {
    if (!P) return;
    const m = P.st.mode;
    st.textContent = m === 'end' ? (P.st.err || 'конец записи') : P.live ? 'Запись с регистратора · ' + fmt(cur.at + (P.video ? P.video.currentTime : 0))
      : (P.st.err ? P.st.err : 'Загружаем запись с регистратора…');
  }, 500);
  document.addEventListener('keydown', esc);
}
function esc(e) { if (e.key === 'Escape') close(); }
function close() {
  if (P) { P.destroy(); P = null; }
  if (cur) clearInterval(cur.timer);
  const d = document.getElementById('arc'); if (d) d.remove();
  document.removeEventListener('keydown', esc);
}
window.openArchive = openArchive;

// Тема и язык. Подключается в <head> до страницы, чтобы ничего не мигало.
// Код и сервер говорят по-русски, а здесь готовый текст переводится по словарю uz.js, в том числе ошибки и заметки.
(() => {
  const root = document.documentElement, store = { get: (k) => { try { return localStorage.getItem(k); } catch { return null; } }, set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* приватный режим */ } } };
  const theme = (t) => { root.dataset.theme = t; store.set('theme', t); };
  theme(store.get('theme') == 'dark' ? 'dark' : 'light');
  const lang = document.cookie.match(/(?:^|; )lang=(uz|ru)/)?.[1] || 'ru';
  root.lang = lang;

  const MON = 'января,февраля,марта,апреля,мая,июня,июля,августа,сентября,октября,ноября,декабря'.split(','), MUZ = 'yanvar,fevral,mart,aprel,may,iyun,iyul,avgust,sentabr,oktabr,noyabr,dekabr'.split(',');
  const WD = { вс: 'yak', пн: 'dush', вт: 'sesh', ср: 'chor', чт: 'pay', пт: 'juma', сб: 'shan' }, CYR = /[А-Яа-яЁё]/;
  const rules = lang == 'uz' ? UZ.rules.map(([a, b]) => [RegExp(a), b]) : [];
  function words(s) {
    const t = s.replace(/(\d+) ([а-я]+)/g, (m, d, w) => MON.includes(w) ? `${d}-${MUZ[MON.indexOf(w)]}` : m)
      .replace(/(^|[^А-Яа-яЁё])(сум|млн|вс|пн|вт|ср|чт|пт|сб|сегодня|завтра|или|дн\.|камер)(?![А-Яа-яЁё])/g, (m, a, w) => a + ({ сум: 'so‘m', млн: 'mln', сегодня: 'bugun', завтра: 'ertaga', или: 'yoki', 'дн.': 'kun', камер: 'kamera' }[w] || WD[w]));
    return CYR.test(t) ? s : t;  // перевели не всё: лучше целая русская фраза, чем смесь
  }
  function T(text) {
    if (lang != 'uz' || text == null || !CYR.test(text)) return text;
    const s = String(text), a = s.match(/^\s*/)[0], z = s.trim() ? s.match(/\s*$/)[0] : '', x = s.trim().replace(/\s*\n\s*/g, ' ');
    if (s.includes('\n') && !UZ.exact[x]) return s.split('\n').map(T).join('\n');
    if (Object.hasOwn(UZ.exact, x)) return a + UZ.exact[x] + z;
    const up = x[0].toUpperCase() + x.slice(1);
    if (up != x && Object.hasOwn(UZ.exact, up)) return a + UZ.exact[up][0].toLowerCase() + UZ.exact[up].slice(1) + z;
    for (const [re, to] of rules) { const m = x.match(re); if (m) return a + to.replace(/\$(\d)(?!\d)/g, (_, i) => T(m[i] ?? '')) + z; }
    return a + words(x) + z;
  }
  const ATTR = ['placeholder', 'aria-label', 'title'];
  function walk(n) {
    if (n.nodeType == 3) { const p = n.parentElement; if (!p || /^(SCRIPT|STYLE|TEXTAREA)$/.test(p.tagName) || p.closest('[data-raw]')) return; const t = T(n.data); if (t !== n.data) n.data = t; return; }
    if (n.nodeType != 1) return;
    for (const k of ATTR) if (n.hasAttribute(k)) { const v = n.getAttribute(k), t = T(v); if (t !== v) n.setAttribute(k, t); }
    for (const c of [...n.childNodes]) walk(c);
  }
  if (lang == 'uz') new MutationObserver((list) => {
    for (const m of list) if (m.type == 'childList') m.addedNodes.forEach(walk); else if (m.type == 'attributes') { const v = m.target.getAttribute(m.attributeName), t = T(v); if (t !== v) m.target.setAttribute(m.attributeName, t); } else walk(m.target);
  }).observe(root, { subtree: true, childList: true, characterData: true, attributes: true, attributeFilter: ATTR });

  const label = () => { for (const b of document.querySelectorAll('[data-theme-set]')) b.setAttribute('aria-label', root.dataset.theme == 'dark' ? 'Светлая тема' : 'Тёмная тема'); };
  document.addEventListener('DOMContentLoaded', label);
  document.addEventListener('click', (e) => {
    const l = e.target.closest?.('[data-lang]');
    if (e.target.closest?.('[data-theme-set]')) { theme(root.dataset.theme == 'dark' ? 'light' : 'dark'); label(); }
    else if (l && l.dataset.lang != lang) { document.cookie = `lang=${l.dataset.lang};path=/;max-age=31536000;samesite=lax`; location.reload(); }
  });
  window.T = T; window.LANG = lang;
})();

// Обучение: по очереди подсвечивает настоящие части кабинета, в конце показывает, что осталось до полной защиты.
// Работает на странице «Обзор»; с других страниц кнопка «?» ведёт туда.
(() => {
  const HOME = '/app/overview';
  const STEPS = [
    { at: '#road', h: 'Ваш план', t: 'Четыре шага до полной защиты. Готовые отмечаются сами, нажмите на шаг, чтобы перейти к нему.' },
    { at: '#pie', pad: 12, h: 'Все камеры сразу', t: 'Зелёные работают, красные потеряли связь. Наведите на цвет, чтобы выделить его, нажмите в списке справа, чтобы увидеть эти камеры.' },
    { at: '#strip', h: 'Главное в одну строку', t: 'Атаки за сутки, Telegram, сколько дней осталось и ваши объекты. Красное значит, что туда стоит заглянуть.' },
    { at: '#n-wall, .mnav a[href="/app"]', h: 'Видеостена', t: 'Все камеры на одном экране: 1, 4, 9, 16 и больше. Нажмите на камеру, чтобы открыть её крупно.' },
    { at: '#n-search, .mnav a[href="/search"]', h: 'Умный поиск', t: 'Напишите словами «красная машина у ворот», и ИИ найдёт эти кадры на всех камерах.' },
    { at: '#n-events, .mnav a[href="/events"]', h: 'Безопасность', t: 'Кто пытался войти в камеры: IP, страна, устройство и браузер. Самые активные адреса наверху.' },
    { at: '#b-add', h: 'Новые камеры', t: 'По одной или весь регистратор сразу через «Импорт с NVR». Проверка начинается через 30 секунд.' },
    { at: '#n-settings, .mnav a[href="/settings"]', h: 'Telegram и агенты', t: 'Подключите Telegram одной кнопкой. Камеры без белого IP подключаются через агента, без проброса портов.' },
    { at: '.prefs', h: 'Язык и тема', t: 'O‘zbekcha или русский, светлая или тёмная тема. Кнопка «?» снова откроет это обучение.' },
  ];
  const store = { get: (k) => { try { return localStorage.getItem(k); } catch { return '1'; } }, set: (k, v) => { try { localStorage.setItem(k, v); } catch { /* приватный режим */ } } };
  const T = window.T || ((s) => s), here = location.pathname == HOME;
  const esc = (s) => String(s).replace(/[&<>"]/g, (c) => ({ '&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;' }[c]));
  const pl = (n, a, b, c) => (n % 10 == 1 && n % 100 != 11 ? a : n % 10 >= 2 && n % 10 <= 4 && (n % 100 < 10 || n % 100 >= 20) ? b : c);

  document.addEventListener('click', (e) => {
    if (!e.target.closest('[data-tour]')) return;
    if (here) start(store.get('toured') ? STEPS.length : -1); else location.href = HOME + '?tour=1';
  });
  if (!here) { if (!store.get('toured') && location.pathname == '/app') location.replace(HOME + '?tour=1'); return; }

  const box = document.createElement('dialog');
  box.id = 'tour'; box.setAttribute('aria-labelledby', 'tu-h');
  box.innerHTML = '<div class="tu-o"></div><div class="tu-c"><h2 id="tu-h" tabindex="-1"></h2><div class="tu-b"></div><div class="tu-f"></div><button type="button" class="tu-x" data-t="close" aria-label="Закрыть обучение"><svg class="ic" viewBox="0 0 20 20" aria-hidden="true"><path d="m5 5 10 10M15 5 5 15"/></svg></button></div>';
  document.body.append(box);
  const [hole, card] = box.children, [head, body, foot] = card.children;
  let n = -1, timer, last = '';
  const seen = (el) => el && el.getClientRects().length && el.getBoundingClientRect().width > 0;
  const target = () => STEPS[n] ? [...document.querySelectorAll(STEPS[n].at)].find(seen) || null : null;

  function fit() {
    const el = target(), W = innerWidth, H = innerHeight, small = W < 680, cw = card.offsetWidth, ch = card.offsetHeight;
    const r = el && el.getBoundingClientRect(), key = [n, W, H, ch, r && [r.left, r.top, r.width, r.height].map(Math.round)].join();
    if (key == last) return; last = key;
    let x = (W - cw) / 2, y = (H - ch) / 2, q = { left: W / 2, top: H / 2, width: 0, height: 0 };
    if (r) {
      const p = STEPS[n].pad ?? 8, l = Math.max(6, r.left - p), t = Math.max(6, r.top - p);
      q = { left: l, top: t, width: Math.min(W - 6, r.right + p) - l, height: Math.min(H - 6, r.bottom + p) - t };
      const R = q.left + q.width, B = q.top + q.height, g = 16, mid = (a, size, max) => Math.min(Math.max(a, 12), max - size - 12);
      if (small) { y = q.top + q.height / 2 > H / 2 ? 12 : H - ch - 12; x = 12; if (q.height > H - ch - 60) y = H - ch - 12; }
      else if (H - B > ch + g) { y = B + g; x = mid(q.left, cw, W); }
      else if (q.top > ch + g) { y = q.top - ch - g; x = mid(q.left, cw, W); }
      else if (W - R > cw + g) { x = R + g; y = mid(q.top, ch, H); }
      else if (q.left > cw + g) { x = q.left - cw - g; y = mid(q.top, ch, H); }
      else { x = W - cw - 24; y = H - ch - 24; }
    }
    for (const k in q) hole.style[k] = q[k] + 'px';
    hole.classList.toggle('nil', !r); card.style.left = x + 'px'; card.style.top = y + 'px';
  }
  const btn = (act, text, cls) => `<button type="button" class="${cls}" data-t="${act}">${T(text)}</button>`;
  function show(i) {
    const step = i - n; n = i;
    if (n >= 0 && n < STEPS.length) {
      const s = STEPS[n], el = target();
      if (!el) return show(n + (step < 0 ? -1 : 1));  // на телефоне или без шага этой части нет
      el.scrollIntoView({ block: 'center' });
      head.textContent = T(s.h); body.innerHTML = `<p>${esc(T(s.t))}</p>`;
      foot.innerHTML = `<span class="tu-n">${STEPS.map((_, k) => `<i${k <= n ? ' class="on"' : ''}></i>`).join('')}</span>${btn('prev', 'Назад', 'o')}${btn('next', 'Дальше', 'p')}`;
    } else if (n < 0) {
      head.textContent = T('Покажем, где что находится');
      body.innerHTML = `<p>${T('Минута, и вы знаете весь кабинет. В конце будет список: что уже готово и что осталось до полной защиты.')}</p><div class="lng big" role="group" aria-label="Til / Язык"><button type="button" data-lang="uz">O‘zbekcha</button><button type="button" data-lang="ru" data-raw>Русский</button></div>`;
      foot.innerHTML = btn('end', 'Сразу к списку', 'o') + btn('next', 'Показать', 'p');
    } else plan();
    card.classList.toggle('big', n < 0 || n >= STEPS.length);
    last = ''; fit(); foot.querySelector('.p')?.focus({ preventScroll: true });
  }
  function plan() {
    const a = [...document.querySelectorAll('#road li')].map((li) => ({ ok: li.dataset.ok == '1', n: li.querySelector('b').textContent, d: li.querySelector('small')?.textContent || '', href: li.querySelector('a').getAttribute('href') }));
    const left = a.filter((x) => !x.ok).length, next = a.findIndex((x) => !x.ok);
    head.textContent = left ? T(`До полной защиты: ${left} ${pl(left, 'шаг', 'шага', 'шагов')}`) : T('Всё готово, камеры под защитой');
    body.innerHTML = `<ol class="tu-r">${a.map((x, i) => `<li class="${x.ok ? 'ok' : i == next ? 'now' : ''}"><a href="${esc(x.href)}" data-t="go"><span class="tu-m">${x.ok ? '<svg class="ic" viewBox="0 0 20 20" aria-hidden="true"><path d="m4.500 10.500 3.700 3.700 7.300-8"/></svg>' : i + 1}</span><span><b>${esc(x.n)}</b><small>${esc(x.ok ? T('Готово') : x.d)}</small></span><svg class="ic" viewBox="0 0 20 20" aria-hidden="true"><path d="m8 5 5 5-5 5"/></svg></a></li>`).join('')}</ol>`;
    foot.innerHTML = btn('again', 'Показать ещё раз', 'o') + btn('close', 'Закрыть', 'p');
  }
  function start(i = -1) {
    if (box.open) return;
    n = i > 0 ? i : -2; box.showModal(); show(i); timer = setInterval(fit, 200);
  }
  function close() { clearInterval(timer); box.close(); store.set('toured', '1'); scrollTo(0, 0); }
  box.addEventListener('cancel', (e) => { e.preventDefault(); close(); });
  box.addEventListener('keydown', (e) => {
    if (n < 0 || n >= STEPS.length) return;
    if (e.key == 'ArrowRight') show(n + 1); else if (e.key == 'ArrowLeft') show(n - 1);
  });
  box.addEventListener('click', (e) => {
    const b = e.target.closest('[data-t]'); if (!b) return; const t = b.dataset.t;
    if (t == 'go') { store.set('toured', '1'); return; }
    if (t == 'next') show(n + 1); else if (t == 'prev') show(n - 1);
    else if (t == 'end') show(STEPS.length); else if (t == 'again') show(0); else close();
  });
  addEventListener('resize', fit);
  if (!store.get('toured') || new URLSearchParams(location.search).has('tour')) {
    if (location.search.includes('tour')) history.replaceState(null, '', HOME);
    start(store.get('toured') ? STEPS.length : -1);
  }
})();

// The page reads fine without this script: it only animates ready blocks.
(() => {
  const still = matchMedia('(prefers-reduced-motion: reduce)').matches;
  if (still) return;
  const $ = (s) => document.querySelector(s), clamp = (x) => Math.min(1, Math.max(0, x));
  const seen = (el, fn, part = 0.35) => new IntersectionObserver((e, o) => { if (e[0].isIntersecting) { o.disconnect(); fn(); } }, { threshold: part }).observe(el);
  const lang = document.documentElement.lang;

  // A week passes with the scroll: the dead camera stays black, nobody looks.
  const night = $('.night'), flip = $('.flip'), day = $('#nday'), word = $('#nword'), dim = $('.dim');
  const scroll = () => {
    const h = innerHeight, p = clamp(-night.getBoundingClientRect().top / (1.4 * h)), n = 1 + Math.round(p * 6);
    day.textContent = n; word.textContent = lang == 'uz' ? 'kun' : n == 1 ? 'день' : n < 5 ? 'дня' : 'дней';
    dim.style.setProperty('--d', clamp(p * 4)); dim.style.setProperty('--l', 0.75 - p * 0.35);
    const c = clamp(-flip.getBoundingClientRect().top / (0.9 * h)), st = flip.querySelector('.stick');
    st.style.setProperty('--c', c * c * 120 + '%'); st.style.setProperty('--o', clamp((c - 0.45) * 4));
  };
  let wait; addEventListener('scroll', () => { wait ??= requestAnimationFrame(() => { wait = null; scroll(); }); }, { passive: true });
  addEventListener('resize', scroll); scroll();

  // The alert fills in line by line.
  const alert = $('#alert'), rows = [...alert.querySelectorAll('dl div')];
  alert.classList.add('wait'); rows.forEach((r, i) => { r.style.transitionDelay = 0.2 + i * 0.25 + 's'; });
  seen(alert, () => alert.classList.remove('wait'));

  // AI search: the query is typed, then the frames appear.
  const find = $('#find'), ty = find.querySelector('.typing'), text = ty.dataset.text;
  find.classList.add('searching'); ty.textContent = '';
  find.querySelectorAll('figure').forEach((f, i) => { f.style.transitionDelay = i * 0.12 + 's'; });
  seen(find, () => { let i = 0; const step = () => { ty.textContent = text.slice(0, ++i); if (i < text.length) setTimeout(step, 55); else setTimeout(() => find.classList.remove('searching'), 300); }; setTimeout(step, 400); });
})();

/* The dashboard shell: page switching without reloads, side panel, accent picker, command palette. */
import {tip} from './charts.js';
import {$, $$, api, debounce, esc, icon, toast} from './core.js';

/* ── pages: one module each, swapped without a reload ── */
const PAGES = {queue: 'Queue', library: 'Library', failed: 'Failed', history: 'History', logs: 'Logs', system: 'System', settings: 'Settings'};
const ICONS = {queue: 'queue', library: 'library', failed: 'alert', history: 'clock', logs: 'logs', system: 'gear', settings: 'sliders'};
let leave = null, current = '';

async function show(path, push = true) {
  const url = new URL(path, location.href);
  const name = url.pathname.slice(1) in PAGES ? url.pathname.slice(1) : 'queue';
  if (push && location.href !== url.href) history.pushState(null, '', url);
  document.title = `${PAGES[name]} · TeleBatch`;
  $('#pageTitle').textContent = PAGES[name];
  tip.hide();
  $$('#side nav a').forEach(a => { if (a.getAttribute('href') === '/' + name) a.setAttribute('aria-current', 'page'); else a.removeAttribute('aria-current'); });
  $$('.tabs a').forEach(a => { if (a.getAttribute('href') === '/' + name) { a.setAttribute('aria-current', 'page'); a.scrollIntoView({block: 'nearest', inline: 'center'}); } else a.removeAttribute('aria-current'); });
  const mine = current = name + url.search;
  try {
    const version = new URL(import.meta.url).search;
    const module = await import(`./${name}.js${version}`);
    if (current !== mine) return;
    const swap = async () => {
      if (leave) leave();
      leave = null;
      const page = $('#page');
      page.innerHTML = '';
      leave = module.mount(page, url.searchParams) || null;
      scrollTo(0, 0);
    };
    if (document.startViewTransition && !document.hidden && !matchMedia('(prefers-reduced-motion:reduce)').matches)
      document.startViewTransition(swap);
    else swap();
  } catch (e) { toast(`The page could not be loaded (${e.message}).`, 'bad'); }
}

document.addEventListener('click', e => {
  const a = e.target.closest('a[href^="/"]');
  if (!a || e.ctrlKey || e.metaKey || e.shiftKey || a.target || a.hasAttribute('download')) return;
  e.preventDefault();
  closeSide(false);
  show(a.getAttribute('href'));
});
addEventListener('popstate', () => { closeSide(false); show(location.href, false); });
const logout = async () => { try { await api('/logout', {method: 'POST'}); } finally { location.href = '/login'; } };
$('#logout').onclick = logout;

/* ── side panel: the tabs on a phone (≤980px), a <dialog> drawer ── */
const side = $('#side'), menuButton = $('#menuButton');
menuButton.innerHTML = icon('menu');
side.innerHTML = `<div class="in"><div class="row between"><a class="brand" href="/queue"><span class="mark" aria-hidden="true"></span><span>TeleBatch</span></a>
    <button class="btn ico" type="button" data-close aria-label="Close menu">${icon('x')}</button></div>
  <nav aria-label="Sections">${Object.entries(PAGES).map(([n, t]) => `<a href="/${n}">${icon(ICONS[n])}<span>${t}</span></a>`).join('')}</nav>
  <div class="foot"><button class="btn sm" type="button" data-logout>Log out</button></div></div>`;
let returnFocus = true;
function openSide() {
  if (side.open) return;
  returnFocus = true;
  side.showModal();
  menuButton.setAttribute('aria-expanded', 'true');
  const here = $('nav a[aria-current]', side) || $('nav a', side);
  if (here) here.focus();
}
function closeSide(focusBack = true) {
  if (!side.open) return;
  returnFocus = focusBack;
  side.close();
}
side.addEventListener('close', () => {
  menuButton.setAttribute('aria-expanded', 'false');
  if (returnFocus && getComputedStyle(menuButton).display !== 'none') menuButton.focus();
});
menuButton.onclick = openSide;
side.onclick = e => {
  if (e.target === side) return closeSide();  // a tap on the backdrop
  if (e.target.closest('[data-close]')) return closeSide();
  if (e.target.closest('[data-logout]')) logout();
};
let swipe = null;  // drag the panel to the left to close it
side.addEventListener('pointerdown', e => { if (e.pointerType !== 'mouse') swipe = {x: e.clientX, y: e.clientY}; }, {passive: true});
side.addEventListener('pointerup', e => {
  if (swipe && swipe.x - e.clientX > 60 && Math.abs(e.clientY - swipe.y) < 50) closeSide();
  swipe = null;
}, {passive: true});
side.addEventListener('pointercancel', () => { swipe = null; }, {passive: true});
matchMedia('(min-width: 981px)').addEventListener('change', e => { if (e.matches) closeSide(false); });

/* cursor spotlight on tiles */
document.addEventListener('pointermove', e => {
  const tile = e.target.closest && e.target.closest('.tile');
  if (!tile) return;
  const r = tile.getBoundingClientRect();
  tile.style.setProperty('--mx', `${e.clientX - r.left}px`);
  tile.style.setProperty('--my', `${e.clientY - r.top}px`);
}, {passive: true});

/* ── theme ── */
const ACCENTS = {aurora: ['#8b5cf6', '#2dd4bf'], ocean: ['#3b82f6', '#22d3ee'], sunset: ['#f97316', '#ec4899'],
                 forest: ['#10b981', '#a3e635'], rose: ['#f43f5e', '#a78bfa'], gold: ['#eab308', '#fb923c']};
const themeButton = $('#themeButton'), pop = $('#themePop'), root = document.documentElement;
themeButton.innerHTML = icon('palette');
$('#accents').innerHTML = Object.entries(ACCENTS).map(([n, [a, b]]) =>
  `<button data-accent="${n}" style="--c1:${a};--c2:${b}" title="${n}" aria-label="${n}"></button>`).join('');
const read = () => { try { return JSON.parse(localStorage.getItem('telebatch.theme') || '{}'); } catch (e) { return {}; } };
function paint() {
  const t = read();
  $$('#modes button').forEach(b => b.setAttribute('aria-pressed', b.dataset.mode === (t.mode || 'auto')));
  $$('#accents button').forEach(b => b.setAttribute('aria-pressed', b.dataset.accent === (t.accent || 'aurora')));
}
function save(patch) {
  const t = Object.assign(read(), patch);
  try { localStorage.setItem('telebatch.theme', JSON.stringify(t)); } catch (e) { /* private window */ }
  if (t.mode === 'dark' || t.mode === 'light') root.dataset.theme = t.mode; else delete root.dataset.theme;
  if (t.accent && t.accent !== 'aurora') root.dataset.accent = t.accent; else delete root.dataset.accent;
  paint();
}
const togglePop = on => { pop.hidden = !on; themeButton.setAttribute('aria-expanded', on); };
themeButton.onclick = e => { e.stopPropagation(); togglePop(pop.hidden); };
pop.onclick = e => {
  e.stopPropagation();
  const b = e.target.closest('button');
  if (b && b.dataset.mode) save({mode: b.dataset.mode});
  if (b && b.dataset.accent) save({accent: b.dataset.accent});
};
document.addEventListener('click', () => togglePop(false));
paint();

/* ── command palette (Ctrl+K) ── */
const palette = $('#palette'), input = $('#paletteInput'), list = $('#paletteList');
let options = [], picked = 0;
const pages = q => Object.entries(PAGES).filter(([, t]) => t.toLowerCase().includes(q))
  .map(([n, t]) => ({label: t, hint: 'Page', go: () => show('/' + n)}));
function draw() {
  picked = Math.max(0, Math.min(picked, options.length - 1));
  list.innerHTML = options.map((o, i) => `<button role="option" data-i="${i}" aria-selected="${i === picked}">
    <span class="clip">${esc(o.label)}</span><span class="sub">${esc(o.hint)}</span></button>`).join('') || '<div class="empty">Nothing found</div>';
  const on = $('[aria-selected=true]', list);
  if (on) on.scrollIntoView({block: 'nearest'});
}
let asked = 0;
const lookUp = debounce(async q => {
  const mine = ++asked;
  if (q.length < 2) return;
  try {
    const d = await api('/api/search?q=' + encodeURIComponent(q));
    if (mine !== asked) return;
    options = [...pages(q.toLowerCase()),
      ...d.batches.map(b => ({label: b.name, hint: `Batch · ${b.items}`, go: () => show('/library?batch=' + b.id)})),
      ...d.files.map(f => ({label: f.title, hint: f.batch_name, go: () => {
        const link = f.parts[0] && f.parts[0].link;
        if (link) open(link, '_blank', 'noopener'); else toast('This file has no link');
      }}))];
    draw();
  } catch (e) { /* typing on */ }
}, 180);
function openPalette() { input.value = ''; options = pages(''); picked = 0; draw(); palette.showModal(); input.focus(); }
function run(i) { const o = options[i]; palette.close(); if (o) o.go(); }
input.oninput = () => { const q = input.value.trim(); options = pages(q.toLowerCase()); picked = 0; draw(); lookUp(q); };
input.onkeydown = e => {
  if (e.key === 'ArrowDown') { picked++; draw(); } else if (e.key === 'ArrowUp') { picked--; draw(); }
  else if (e.key === 'Enter') run(picked); else return;
  e.preventDefault();
};
list.onclick = e => { const b = e.target.closest('button'); if (b) run(Number(b.dataset.i)); };
palette.onclick = e => { if (e.target === palette) palette.close(); };
$('#paletteButton').onclick = openPalette;
addEventListener('keydown', e => {
  if ((e.ctrlKey || e.metaKey) && e.key.toLowerCase() === 'k' && !$('dialog[open]')) { e.preventDefault(); openPalette(); }
});

show(location.href, false);

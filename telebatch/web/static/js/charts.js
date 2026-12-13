/* Charts without a library. Colours come from the stylesheet: an element with
   data-k="0..8" (categorical), data-stage="downloading…" or data-tone="ok…"
   gets --st, the colour of that thing on every page and in both modes.
   Labels and numbers are set as text, never as HTML. */

const NS = 'http://www.w3.org/2000/svg';
const colour = (el, c = {}) => {
  if (c.k !== undefined && c.k !== null) el.dataset.k = c.k;
  else if (c.stage) el.dataset.stage = c.stage;
  else if (c.tone) el.dataset.tone = c.tone;
  return el;
};
const make = (tag, cls, text) => { const el = document.createElement(tag); if (cls) el.className = cls; if (text !== undefined) el.textContent = text; return el; };

/* One tooltip for the whole dashboard. Anything with data-tip shows it on
   hover and keyboard focus (data-tipv: a second line with the value). Charts
   that track the pointer themselves sit inside [data-tipzone] and call
   tip.show() directly. */
export const tip = (() => {
  let box = null, owner = null;
  const node = () => {
    if (!box) { box = make('div', 'ctip'); box.setAttribute('role', 'tooltip'); box.hidden = true; document.body.append(box); }
    return box;
  };
  function place(x, y) {
    const b = node(), w = b.offsetWidth, h = b.offsetHeight, pad = 10;
    let left = x + 14, top = y + 14;
    if (left + w > innerWidth - pad) left = Math.max(pad, x - w - 14);
    if (top + h > innerHeight - pad) top = Math.max(pad, y - h - 14);
    b.style.transform = `translate(${Math.round(left)}px,${Math.round(top)}px)`;
  }
  /* rows: [{label, value, k|stage|tone}] */
  function show(x, y, title, rows = [], from = null) {
    const b = node();
    b.replaceChildren();
    if (title) b.append(make('b', '', title));
    for (const r of rows) {
      const tr = make('div', 'tr');
      if (r.k !== undefined || r.stage || r.tone) tr.append(colour(make('i'), r));
      tr.append(make('span', '', r.label ?? ''));
      if (r.value !== undefined && r.value !== '') tr.append(make('em', '', r.value));
      b.append(tr);
    }
    b.hidden = false;
    owner = from;
    place(x, y);
  }
  const hide = () => { if (box) box.hidden = true; owner = null; };
  const target = e => {
    const el = e.target.closest && e.target.closest('[data-tip]');
    return el && !el.closest('[data-tipzone]') ? el : null;
  };
  const fromEl = (el, x, y) => {
    const d = el.dataset;
    const swatch = d.k !== undefined || d.stage || d.tone ? {k: d.k, stage: d.stage, tone: d.tone} : {};
    show(x, y, d.tip, d.tipv ? [{...swatch, label: d.tipl || '', value: d.tipv}] : [], el);
  };
  document.addEventListener('pointerover', e => { const el = target(e); if (el) fromEl(el, e.clientX, e.clientY); else if (owner && !owner.contains(e.target)) hide(); }, {passive: true});
  document.addEventListener('pointermove', e => { if (owner && box && !box.hidden) place(e.clientX, e.clientY); }, {passive: true});
  document.addEventListener('pointerout', e => { if (owner && !owner.contains(e.relatedTarget)) hide(); }, {passive: true});
  document.addEventListener('focusin', e => {
    const el = target(e);
    if (el) { const r = el.getBoundingClientRect(); fromEl(el, r.left + r.width / 2, r.bottom); } else hide();
  });
  document.addEventListener('focusout', hide);
  addEventListener('scroll', hide, {passive: true, capture: true});
  addEventListener('keydown', e => { if (e.key === 'Escape') hide(); });
  return {show, hide};
})();

/* A label that does not fit its segment is hidden (the legend and the tooltip
   still carry it). Measured against the width the segment is heading for:
   while widths glide, the current one says nothing. */
export function fitLabels(root = document) {
  const bars = root.classList && root.classList.contains('segbar') ? [root] : root.querySelectorAll('.segbar');
  for (const bar of bars) {
    const width = bar.clientWidth;
    for (const i of bar.children) {
      const s = i.firstChild;
      if (s && s.textContent) s.style.visibility = s.scrollWidth > width * (i._share || 0) - 6 ? 'hidden' : '';
    }
  }
}
let refit = 0;
addEventListener('resize', () => { clearTimeout(refit); refit = setTimeout(() => fitLabels(document), 150); }, {passive: true});

/* parts: [{key, label, value, k|stage|tone}]. Widths are shares of `total`
   (default: the sum), so a run's bar keeps the open rest as empty track.
   Segments are kept and resized, so they glide instead of flickering. */
export function segbar(box, parts, {total, labels = false, name = ''} = {}) {
  const sum = parts.reduce((n, p) => n + (p.value || 0), 0), all = total || sum || 1;
  box.classList.add('segbar');
  box.setAttribute('role', 'img');
  box.setAttribute('aria-label', (name ? name + ': ' : '') + (parts.filter(p => p.value).map(p => `${p.label} ${p.value.toLocaleString()}`).join(', ') || 'nothing'));
  const old = new Map([...box.children].map(el => [el.dataset.key, el]));
  let prev = null;
  for (const p of parts) {
    let el = old.get(String(p.key));
    if (el) old.delete(String(p.key));
    else { el = make('i'); el.dataset.key = p.key; el.append(make('span')); el.style.width = '0%'; }
    delete el.dataset.k; delete el.dataset.stage; delete el.dataset.tone;
    colour(el, p);
    el.hidden = !p.value;
    el.dataset.tip = p.label;
    el.dataset.tipv = `${(p.value || 0).toLocaleString()} · ${Math.round((p.value || 0) / all * 100)}%`;
    el.firstChild.textContent = labels && p.value ? p.value.toLocaleString() : '';
    const want = prev ? prev.nextSibling : box.firstChild;
    if (want !== el) box.insertBefore(el, want);
    el._share = (p.value || 0) / all;
    requestAnimationFrame(() => { el.style.width = `${el._share * 100}%`; });
    prev = el;
  }
  old.forEach(el => el.remove());
  if (labels) fitLabels(box);
}

/* The key to a chart. With onpick the entries are buttons (a filter);
   `picked` is the key that is on. */
export function legend(box, parts, {onpick = null, picked = '', counts = true} = {}) {
  box.classList.add('legend');
  box.replaceChildren(...parts.map(p => {
    const el = colour(make(onpick ? 'button' : 'span', 'key'), p);
    if (onpick) { el.type = 'button'; el.setAttribute('aria-pressed', String(p.key === picked)); el.onclick = () => onpick(p.key === picked ? '' : p.key); }
    el.append(make('span', '', p.label));
    if (counts) el.append(make('b', '', (p.value || 0).toLocaleString()));
    return el;
  }));
}

/* 0, 1, 2, 5, 10, 20, 50… above max. */
export function niceTop(max) {
  if (!(max > 0)) return 1;
  const p = 10 ** Math.floor(Math.log10(max)), f = max / p;
  return (f <= 1 ? 1 : f <= 2 ? 2 : f <= 5 ? 5 : 10) * p;
}

/* Columns: items [{label, value, tip?}], one colour. */
export function columns(box, items, {k = 1, stage, tone, unit = '', every = 0} = {}) {
  const top = niceTop(Math.max(0, ...items.map(i => i.value)));
  box.classList.add('plot');
  box.setAttribute('role', 'img');
  box.setAttribute('aria-label', items.map(i => `${i.label}: ${i.value}`).join(', '));
  if (!box.firstChild) box.append(make('div', 'yax'), make('div', 'cols'), make('div', 'xax'));
  const [yax, cols, xax] = box.children;
  yax.replaceChildren(make('span', '', top.toLocaleString()), make('span', '', (top / 2).toLocaleString()), make('span', '', '0'));
  while (cols.children.length > items.length) cols.lastChild.remove();
  while (cols.children.length < items.length) { const i = make('i'); i.tabIndex = 0; cols.append(i); }
  items.forEach((item, n) => {
    const el = cols.children[n];
    colour(el, {k: stage || tone ? undefined : k, stage, tone});
    el.classList.toggle('zero', !item.value);
    el.style.height = `${item.value / top * 100}%`;
    el.dataset.tip = item.tip || item.label;
    el.dataset.tipv = `${item.value.toLocaleString()}${unit ? ' ' + unit : ''}`;
    el.setAttribute('aria-label', `${item.tip || item.label}: ${item.value}`);
  });
  const step = every || Math.max(1, Math.ceil(items.length / 5));
  const end = items.length - 1;  // counted back from the newest, so it always has its label
  xax.replaceChildren(...items.map((item, n) => make('span', '', (end - n) % step === 0 ? item.label : '')));
}

/* Horizontal bars: rows [{key, label, value, k|stage|tone}]. With onpick
   each row is a button; `picked` is pressed. */
export function hbars(box, rows, {onpick = null, picked = '', empty = 'Nothing yet.'} = {}) {
  const max = Math.max(1, ...rows.map(r => r.value));
  box.classList.add('hbs');
  if (!rows.length) { box.replaceChildren(make('div', 'sub', empty)); return; }
  box.replaceChildren(...rows.map(r => {
    const el = colour(make(onpick ? 'button' : 'div', 'hb'), r);
    if (onpick) { el.type = 'button'; el.setAttribute('aria-pressed', String(r.key === picked)); el.onclick = () => onpick(r.key === picked ? '' : r.key); }
    const nm = make('span', 'nm clip', r.label);
    nm.title = r.label;
    const bar = make('span', 'bar'), fill = make('i');
    fill.style.width = `${r.value / max * 100}%`;
    bar.append(fill);
    el.append(nm, make('span', 'n', r.value.toLocaleString()), bar);
    return el;
  }));
}

/* A small trend line (no axes) into an <svg> with .line and .area paths. */
export function sparkline(svg, values) {
  if (values.length < 2) return;
  const max = Math.max(...values), min = Math.min(...values), lo = min * .85, hi = max * 1.15 || 1;
  const d = values.map((v, i) => `${i ? 'L' : 'M'}${(i / (values.length - 1) * 100).toFixed(1)} ${(38 - (v - lo) / (hi - lo || 1) * 34).toFixed(1)}`).join(' ');
  svg.querySelector('.line').setAttribute('d', d);
  svg.querySelector('.area').setAttribute('d', d + ' L100 40 L0 40 Z');
}

/* Lines over time with a crosshair. series: [{key, label, k|stage|tone,
   values: [number|null]}], times: [unix s], fmt: value → text. */
export function lineChart(box, {series, times, fmt = String, label = t => t}) {
  if (!box._chart) {
    box.dataset.tipzone = '';
    box.classList.add('lines2');
    const svg = document.createElementNS(NS, 'svg');
    svg.setAttribute('viewBox', '0 0 100 100');
    svg.setAttribute('preserveAspectRatio', 'none');
    svg.setAttribute('aria-hidden', 'true');
    const grid = document.createElementNS(NS, 'path');
    grid.setAttribute('class', 'grid');
    grid.setAttribute('d', 'M0 50H100M0 99.5H100');
    svg.append(grid);
    const top = make('span', 'ytop'), xh = make('i', 'xh');
    xh.hidden = true;
    box.append(svg, top, xh);
    box._chart = {svg, top, xh, paths: new Map(), dots: new Map()};
    const at = e => {
      const c = box._chart, r = box.getBoundingClientRect(), n = c.times.length;
      if (n < 2) return;
      const i = Math.max(0, Math.min(n - 1, Math.round((e.clientX - r.left) / r.width * (n - 1))));
      const x = i / (n - 1) * 100;
      c.xh.hidden = false;
      c.xh.style.left = x + '%';
      const rows = [];
      for (const s of c.series) {
        const v = s.values[i], dot = c.dots.get(s.key);
        dot.hidden = v === null || v === undefined;
        if (!dot.hidden) { dot.style.left = x + '%'; dot.style.top = (100 - v / c.max * 100) + '%'; }
        rows.push({...s, value: v === null || v === undefined ? '–' : fmt(v)});
      }
      tip.show(e.clientX, e.clientY, c.label(c.times[i]), rows, box);
    };
    const leave = () => { const c = box._chart; c.xh.hidden = true; c.dots.forEach(d => { d.hidden = true; }); tip.hide(); };
    box.addEventListener('pointermove', at);
    box.addEventListener('pointerdown', at);
    box.addEventListener('pointerleave', leave);
  }
  const c = box._chart;
  const max = niceTop(Math.max(0, ...series.flatMap(s => s.values.filter(v => v !== null && v !== undefined))));
  Object.assign(c, {series, times, max, label});
  c.top.textContent = fmt(max);
  const n = times.length;
  for (const s of series) {
    let p = c.paths.get(s.key);
    if (!p) {
      const area = document.createElementNS(NS, 'path'), line = document.createElementNS(NS, 'path');
      area.setAttribute('class', 'area'); line.setAttribute('class', 'line');
      const g = document.createElementNS(NS, 'g');
      g.append(area, line);
      c.svg.append(g);
      const dot = make('i', 'pt');
      dot.hidden = true;
      box.append(dot);
      p = {g, area, line};
      c.paths.set(s.key, p);
      c.dots.set(s.key, dot);
    }
    for (const el of [p.g, c.dots.get(s.key)]) {
      el.removeAttribute('data-k'); el.removeAttribute('data-stage'); el.removeAttribute('data-tone');
      if (s.k !== undefined) el.setAttribute('data-k', s.k); else if (s.stage) el.setAttribute('data-stage', s.stage); else if (s.tone) el.setAttribute('data-tone', s.tone);
    }
    let d = '', first = -1, last = -1;
    s.values.forEach((v, i) => {
      if (v === null || v === undefined) return;
      const x = n > 1 ? i / (n - 1) * 100 : 0, y = 100 - v / max * 100;
      d += `${first < 0 || last !== i - 1 ? 'M' : 'L'}${x.toFixed(2)} ${y.toFixed(2)}`;
      if (first < 0) first = i;
      last = i;
    });
    p.line.setAttribute('d', d);
    p.area.setAttribute('d', first < 0 || last === first ? '' : `${d}L${(last / (n - 1) * 100).toFixed(2)} 100L${(first / (n - 1) * 100).toFixed(2)} 100Z`);
  }
  box.setAttribute('role', 'img');
  box.setAttribute('aria-label', series.map(s => `${s.label} now ${fmt(s.values[s.values.length - 1] || 0)}`).join(', '));
}

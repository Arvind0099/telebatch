/* The PDF watermark card of the System page: its settings, and previews drawn
   with the same sums as telebatch/postprocess/pdfmark.py (_content, _draw).
   textLength stretches the browser's font to Helvetica-Bold's width, so the
   preview shows where the text really lands. Everything shown is escaped. */
import {$, $$, api, ask, esc, toast} from './core.js';

// Helvetica-Bold advance widths for " " to "~" (1/1000 em): pdfmark._WIDTHS.
const WIDTHS = [
  278, 333, 474, 556, 556, 889, 722, 238, 333, 333, 389, 584, 278, 333, 278, 278,
  556, 556, 556, 556, 556, 556, 556, 556, 556, 556, 333, 333, 584, 584, 584, 611,
  975, 722, 722, 722, 722, 667, 611, 778, 722, 278, 556, 722, 611, 833, 722, 778,
  667, 778, 722, 667, 611, 722, 667, 944, 667, 667, 611, 333, 278, 333, 584, 556,
  333, 556, 611, 556, 611, 556, 333, 611, 611, 278, 278, 556, 278, 889, 611, 611,
  611, 611, 389, 556, 333, 611, 556, 778, 556, 556, 500, 389, 280, 389, 584];
const MAX_TILES = 300;
const NAMES = {diagonal: 'Diagonal', center: 'Centre', tiled: 'Tiled', bottom: 'Bottom', top: 'Top', corner: 'Corner'};
const SHAPES = {page: [612, 792], slide: [960, 540]};
const EXTRA = '€‚ƒ„…†‡ˆ‰Š‹ŒŽ‘’“”•–—˜™š›œžŸ';  // Windows-1252 beyond Latin-1
const KEYS = ['pdf_mark_enabled', 'pdf_mark_text', 'pdf_mark_style', 'pdf_mark_color', 'pdf_mark_opacity', 'pdf_mark_size'];

const unitWidth = text => {
  let n = 0;
  for (const ch of text) { const c = ch.codePointAt(0); n += c >= 32 && c <= 126 ? WIDTHS[c - 32] : 556; }
  return Math.max(n / 1000, 0.1);
};
// The first letter the PDF font can't write (it writes Windows-1252), or ''.
const unwritable = text => [...text].find(ch => { const c = ch.codePointAt(0); return !((c >= 32 && c <= 126) || (c >= 160 && c <= 255) || EXTRA.includes(ch)); }) || '';

/* pdfmark._content: where each copy of the text goes on a w x h page (PDF
   units, y up), as [size, angle, x, y] with (x, y) the middle of the text. */
function layout(text, style, scale, w, h) {
  const unit = unitWidth(text), short = Math.min(w, h), out = [];
  if (style === 'bottom' || style === 'top' || style === 'corner') {
    const size = Math.min(Math.max(6, short * 0.024 * scale), w * 0.92 / unit);
    const edge = Math.max(size * 0.9, h * 0.018);
    const x = style === 'corner' ? w - edge - unit * size / 2 : w / 2;
    out.push([size, 0, Math.max(x, w / 2), style === 'top' ? h - edge : edge]);
  } else if (style === 'center') {
    out.push([Math.max(6, Math.min(w * 0.6 * scale / unit, short * 0.16 * scale, w * 0.92 / unit)), 0, w / 2, h / 2]);
  } else if (style === 'tiled') {
    const size = Math.min(Math.max(6, short * 0.04 * scale), short * 0.8 / unit);
    let sx = Math.max(unit * size + size * 3, short * 0.2), sy = Math.max(size * 5, short * 0.14);
    while ((w / sx + 2) * (h / sy + 2) > MAX_TILES) { sx *= 1.25; sy *= 1.25; }
    for (let y = sy / 2, row = 0; y < h + sy / 2; y += sy, row++)
      for (let x = sx / 2 - (row % 2 ? sx / 2 : 0); x < w + sx / 2; x += sx) out.push([size, Math.PI / 6, x, y]);
  } else {
    const d = Math.hypot(w, h);
    out.push([Math.max(6, Math.min(d * 0.6 * scale / unit, short * 0.16 * scale, d * 0.8 / unit)), Math.atan2(h, w), w / 2, h / 2]);
  }
  return out;
}

/* pdfmark._draw, turned into SVG (y runs down there). */
function ink(text, style, scale, w, h, rgb, alpha) {
  const unit = unitWidth(text), f = v => v.toFixed(1);
  const fill = `rgb(${rgb.map(v => Math.round(v * 255)).join(',')})`;
  const runs = layout(text, style, scale, w, h).map(([size, a, x, y]) => {
    const cos = Math.cos(a), sin = Math.sin(a), half = unit * size / 2, drop = size * 0.35;
    const tx = x - half * cos + drop * sin, ty = h - (y - half * sin - drop * cos);
    return `<text x="${f(tx)}" y="${f(ty)}" font-size="${size.toFixed(2)}" textLength="${f(unit * size)}" lengthAdjust="spacingAndGlyphs" transform="rotate(${(-a * 180 / Math.PI).toFixed(2)} ${f(tx)} ${f(ty)})">${esc(text)}</text>`;
  });
  return `<g class="wm-ink" fill="${fill}" fill-opacity="${alpha.toFixed(2)}">${runs.join('')}</g>`;
}

/* Grey bars where a page's or a slide's words would be. */
function paper(w, h) {
  const bars = [], bar = (x, y, bw, bh, cls = '') => bars.push(`<rect class="wm-bar ${cls}" x="${x}" y="${y}" width="${bw}" height="${bh}" rx="${bh / 2}"/>`);
  if (w > h) {  // a slide
    bar(70, 60, 520, 34, 't');
    for (let i = 0; i < 5; i++) { bar(90, 150 + i * 64, 14, 14); bar(124, 150 + i * 64, [640, 560, 690, 470, 600][i], 14); }
  } else {
    bar(60, 70, 330, 20, 't');
    let y = 120;
    for (let p = 0; p < 6; p++) {
      for (let i = 0; i < 5 && y < h - 80; i++, y += 19) bar(60, y, i === 4 ? 260 + (p * 53) % 160 : 492 - ((p * 7 + i * 13) % 28), 8);
      y += 16;
    }
  }
  return `<rect class="wm-page" width="${w}" height="${h}"/>${bars.join('')}`;
}

function svg(v, colors, shape, style, thumb) {
  const [w, h] = SHAPES[shape], text = v.pdf_mark_text.trim() || 'Your text';
  // Thumbnails are small: the edge styles are drawn larger and the faint ones darker, so each stays visible.
  const edge = thumb && ['bottom', 'top', 'corner'].includes(style);
  const alpha = Math.max(0.01, Math.min(v.pdf_mark_opacity / 100, 1));
  return `<svg viewBox="0 0 ${w} ${h}" aria-hidden="true">${paper(w, h)}${ink(text, style, v.pdf_mark_size / 100 * (edge ? 2.2 : 1), w, h,
    colors[v.pdf_mark_color] || [0.35, 0.35, 0.35], thumb ? Math.max(alpha, 0.3) : alpha)}</svg>`;
}

export function mountWatermark(box) {
  let saved = null, draft = null, info = null, shape = 'page', frame = 0;
  box.innerHTML = '<div class="top"><span class="label">PDF watermark</span><span class="chip" id="wmState">…</span></div><div class="sub spaced">Loading…</div>';

  const by = key => info.options.find(o => o.key === key);
  const changed = () => KEYS.filter(k => draft[k] !== saved[k]);

  function build() {
    const style = by('pdf_mark_style'), color = by('pdf_mark_color'), strength = by('pdf_mark_opacity'), size = by('pdf_mark_size');
    box.innerHTML = `
      <div class="top"><span class="label">PDF watermark</span><span class="chip" id="wmState"></span></div>
      <div class="wm">
        <figure class="wm-preview">
          <div class="wm-big" id="wmBig" role="img"></div>
          <figcaption class="row"><span class="sub grow" id="wmSize"></span>
            <span class="wm-seg" role="group" aria-label="Preview on"><button type="button" data-shape="page">Page</button><button type="button" data-shape="slide">Slide</button></span></figcaption>
        </figure>
        <div class="wm-form">
          <label class="check"><input type="checkbox" id="wmOn"> Write it on every page of downloaded PDFs</label>
          <div><label class="label" for="wmText">Text</label>
            <div class="row"><input class="field slim" id="wmText" maxlength="${esc(by('pdf_mark_text').hi)}" autocomplete="off" spellcheck="false" placeholder="© My library — for personal study"><span class="sub mono" id="wmCount"></span></div>
            <div class="wm-hint" id="wmHint" hidden></div></div>
          <div><span class="label">Style</span><div class="wm-styles" id="wmStyles" role="group" aria-label="Style">${style.choices.map(s => `<button type="button" data-style="${esc(s)}" aria-label="${esc(NAMES[s] || s)}"><span class="wm-thumb"></span><span>${esc(NAMES[s] || s)}</span></button>`).join('')}</div></div>
          <div><span class="label">Colour</span><div class="wm-colors" role="group" aria-label="Colour">${color.choices.map(c => `<button type="button" data-color="${esc(c)}" title="${esc(c)}" aria-label="${esc(c)}" style="--c:rgb(${(info.colors[c] || [0, 0, 0]).map(v => Math.round(v * 255)).join(',')})"></button>`).join('')}</div></div>
          <label class="wm-row"><span class="label">Strength</span><input type="range" id="wmOpacity" min="${esc(strength.lo)}" max="${esc(strength.hi)}"><b class="mono" id="wmOpacityV"></b></label>
          <label class="wm-row"><span class="label">Size</span><input type="range" id="wmSizeIn" min="${esc(size.lo)}" max="${esc(size.hi)}"><b class="mono" id="wmSizeV"></b></label>
          <div class="row wrap"><button class="btn sm pri" id="wmSave" type="button">Save</button><button class="btn sm" id="wmUndo" type="button">Undo changes</button><span class="grow"></span><button class="btn sm" id="wmReset" type="button">Back to defaults</button></div>
          <div class="sub">PDFs downloaded from now on get it. Files already in the library stay as they are (send a batch again with “download again” to redo them). Locked and signed PDFs are left alone.</div>
          <div class="wm-hint" id="wmMissing" hidden>pikepdf is not installed, so PDFs are uploaded without a mark: <code>pip install -r requirements-pdf.txt</code> (the Docker image has it).</div>
        </div>
      </div>`;
  }

  function paint() {
    const el = id => $('#' + id, box);
    const bad = unwritable(draft.pdf_mark_text);
    el('wmOn').checked = draft.pdf_mark_enabled;
    if (el('wmText').value !== draft.pdf_mark_text) el('wmText').value = draft.pdf_mark_text;
    el('wmCount').textContent = `${[...draft.pdf_mark_text].length}/${by('pdf_mark_text').hi}`;
    el('wmOpacity').value = draft.pdf_mark_opacity; el('wmOpacityV').textContent = draft.pdf_mark_opacity + '%';
    el('wmSizeIn').value = draft.pdf_mark_size; el('wmSizeV').textContent = draft.pdf_mark_size + '%';
    $$('[data-style]', box).forEach(b => b.setAttribute('aria-pressed', b.dataset.style === draft.pdf_mark_style));
    $$('[data-color]', box).forEach(b => b.setAttribute('aria-pressed', b.dataset.color === draft.pdf_mark_color));
    $$('[data-shape]', box).forEach(b => b.setAttribute('aria-pressed', b.dataset.shape === shape));
    const hint = el('wmHint');
    hint.textContent = bad ? `Latin letters, digits and common symbols only: the PDF font has no “${bad}”.`
      : draft.pdf_mark_enabled && !draft.pdf_mark_text.trim() ? 'Nothing is written yet: the text is empty.' : '';
    hint.hidden = !hint.textContent;
    el('wmMissing').hidden = info.pdf_ready;
    const state = el('wmState');
    state.className = 'chip ' + (!saved.pdf_mark_enabled ? '' : !info.pdf_ready ? 'bad' : saved.pdf_mark_text.trim() ? 'ok' : 'warn');
    state.textContent = !saved.pdf_mark_enabled ? 'Off' : !info.pdf_ready ? 'On · pikepdf missing' : saved.pdf_mark_text.trim() ? 'On' : 'On · no text';
    const dirty = changed().length > 0;
    el('wmSave').disabled = !dirty || !!bad; el('wmUndo').disabled = !dirty;
    el('wmSave').textContent = dirty ? 'Save changes' : 'Saved';
    const [w, h] = SHAPES[shape];
    el('wmSize').textContent = `${shape === 'page' ? 'Letter page' : 'Slide'}, ${w} × ${h} pt · real size and strength`;
    cancelAnimationFrame(frame);  // typing redraws once per frame, not once per key
    frame = requestAnimationFrame(() => {
      const big = el('wmBig');
      if (!big) return;
      big.innerHTML = svg(draft, info.colors, shape, draft.pdf_mark_style, false);
      big.setAttribute('aria-label', `Preview: ${NAMES[draft.pdf_mark_style] || draft.pdf_mark_style}, ${draft.pdf_mark_color}, strength ${draft.pdf_mark_opacity}%, size ${draft.pdf_mark_size}%`);
      $$('[data-style]', box).forEach(b => { $('.wm-thumb', b).innerHTML = svg(draft, info.colors, 'page', b.dataset.style, true); });
    });
  }

  function take(d) {
    info = d;
    saved = Object.fromEntries(d.options.map(o => [o.key, o.value]));
    draft = {...saved};
    if (!$('#wmOn', box)) build();
    paint();
  }

  async function save(body, note) {
    try { take(await api('/api/postprocess', {method: 'PUT', body})); toast(note, 'ok'); }
    catch (e) { toast(e.message, 'bad'); }
  }

  box.oninput = e => {
    const t = e.target;
    if (!draft) return;
    if (t.id === 'wmText') draft.pdf_mark_text = t.value;
    else if (t.id === 'wmOpacity') draft.pdf_mark_opacity = Number(t.value);
    else if (t.id === 'wmSizeIn') draft.pdf_mark_size = Number(t.value);
    else if (t.id === 'wmOn') draft.pdf_mark_enabled = t.checked;
    else return;
    paint();
  };
  box.onclick = async e => {
    const b = e.target.closest('button');
    if (!b || !draft) return;
    if (b.dataset.style) draft.pdf_mark_style = b.dataset.style;
    else if (b.dataset.color) draft.pdf_mark_color = b.dataset.color;
    else if (b.dataset.shape) shape = b.dataset.shape;
    else if (b.id === 'wmUndo') draft = {...saved};
    else if (b.id === 'wmSave') {
      const body = Object.fromEntries(changed().map(k => [k, k === 'pdf_mark_text' ? draft[k].trim() : draft[k]]));
      b.disabled = true;
      return save(body, 'Watermark saved');
    } else if (b.id === 'wmReset') {
      if (!await ask({title: 'Back to the defaults?', text: 'The values from the environment (PDF_MARK_…) apply again.', confirm: 'Reset'})) return;
      return save(Object.fromEntries(KEYS.map(k => [k, null])), 'Back to the defaults');
    } else return;
    paint();
  };

  api('/api/postprocess').then(take).catch(e => {
    box.innerHTML = `<div class="top"><span class="label">PDF watermark</span></div><div class="sub spaced">${esc(e.message)}</div>`;
  });
  return () => { cancelAnimationFrame(frame); box.oninput = box.onclick = null; };
}

/* Settings page: the live settings by group; a change applies at once. */
import {$, $$, api, esc, icon, setNumber, setZone, toast} from './core.js';

/* Live settings. The server checks, stores and applies every change; this
   page only shows what it confirmed. One save at a time per setting: taps
   during a save are merged and only the last value goes next, so answers
   can't arrive out of order. An error redraws the last confirmed value. */

const WAIT = 350;  // −/+ taps are gathered this long before one save
const TUNE = '<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" aria-hidden="true"><path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/></svg>';

const range = it => it.kind === 'int' ? `${it.lo}–${it.hi}${it.unit ? ' ' + it.unit : ''}` : '';
const meta = it => [range(it), it.zero ? `0 = ${it.zero}` : '',
  `default ${it.shown_default}${it.env ? ` (${it.env})` : ''}`].filter(Boolean).join(' · ');

function control(it) {
  const name = esc(it.label);
  if (it.kind === 'int')
    return `<div class="stepper${it.unit ? ' unit' : ''}"><button type="button" data-step="-1" aria-label="Less">−</button><input type="number" inputmode="numeric" min="${it.lo}" max="${it.hi}" step="1" value="${esc(it.value)}" aria-label="${name}${it.unit ? ` (${esc(it.unit)})` : ''}">${it.unit ? `<span aria-hidden="true">${esc(it.unit)}</span>` : ''}<button type="button" data-step="1" aria-label="More">+</button></div>`;
  if (it.kind === 'bool')
    return `<button type="button" class="switch" role="switch" aria-checked="${Boolean(it.value)}" aria-label="${name}" data-toggle></button><span class="sub state">${it.value ? 'On' : 'Off'}</span>`;
  if (it.kind === 'choice')
    return `<select class="field slim fit" aria-label="${name}">${it.choices.map((c, i) => `<option value="${i}"${c === it.value ? ' selected' : ''}>${esc(c)}</option>`).join('')}</select>`;
  const text = Array.isArray(it.value) ? it.value.join(', ') : it.value;
  return `<input class="field slim" type="text" value="${esc(text)}" aria-label="${name}" autocomplete="off" spellcheck="false">`;
}

const row = it => `<div class="srow" data-key="${esc(it.key)}"><div class="what">
    <div class="row wrap"><b>${esc(it.label)}</b>${it.changed ? '<span class="chip a1">changed</span>' : ''}</div>
    ${it.help ? `<div class="sub">${esc(it.help)}</div>` : ''}<div class="sub meta">${esc(meta(it))}</div></div>
  <div class="act">${control(it)}${it.changed ? `<button type="button" class="btn sm" data-reset>Back to default (${esc(it.shown_default)})</button>` : ''}</div></div>`;

export function mount(page) {
  page.innerHTML = `
  <div class="two top-row">
    <section class="tile feat col between rise"><div><div class="top"><span class="label">Live settings</span><span class="gl">${TUNE}</span></div>
      <div class="big"><span id="nChanged">0</span><small>changed</small></div></div>
      <div class="sub">Changes are saved and apply at once, without a restart. Running files are never interrupted: fewer slots let them finish, a new limit applies to the next file. A changed value wins over its environment variable until <i>Back to default</i>.</div></section>
    <section class="tile col rise"><div class="top"><span class="label">Elsewhere</span><span class="gl">${icon('lock')}</span></div>
      <div class="sub spaced">In Telegram, owners change the same settings with <code>/control</code>. These stay in the environment and need a restart:</div>
      <div class="row wrap chips">${['Telegram credentials', 'Owner and sudo ids', 'Storage and backup chats', 'Data folder', 'MongoDB', 'Dashboard address and password', 'ALLOW_PRIVATE_URLS', 'TRUST_PROXY'].map(n => `<span class="chip">${esc(n)}</span>`).join('')}</div></section>
  </div>
  <div class="sgrid" id="groups"><div class="tile empty">Loading…</div></div>`;
  const items = new Map();   // key → the setting as the server last confirmed it
  const saving = new Map();  // key → {next}: a save is running; `next` is the merged follow-up
  const timers = new Map();  // key → {timer, value}: −/+ taps not sent yet
  const box = $('#groups', page);
  const rowOf = key => $$('.srow', box).find(r => r.dataset.key === key);

  function counts() {
    const all = [...items.values()];
    setNumber($('#nChanged', page), all.filter(it => it.changed).length);
    $$('.sgroup', box).forEach(g => {
      const n = all.filter(it => it.group === g.dataset.group && it.changed).length;
      $('[data-count]', g).textContent = n ? `${n} changed` : '';
    });
  }
  function redraw(key) {
    const old = rowOf(key), it = items.get(key);
    if (!old || !it || timers.has(key)) return;  // taps still coming: their save redraws
    const focusables = $$('button, input, select', old), at = focusables.indexOf(document.activeElement);
    old.insertAdjacentHTML('afterend', row(it));
    const fresh = old.nextElementSibling;
    old.remove();
    if (at >= 0) { const again = $$('button, input, select', fresh)[at]; if (again) again.focus(); }
    counts();
  }
  async function save(key, change) {
    if (saving.has(key)) { saving.get(key).next = change; return; }
    const state = {next: null};
    saving.set(key, state);
    const line = rowOf(key);
    if (line) line.setAttribute('aria-busy', 'true');
    for (let now = change; now; now = state.next) {
      state.next = null;
      try {
        const d = await api('/api/settings', {method: 'PATCH', body: {key, ...now}});
        items.set(key, d.setting);
        if (key === 'timezone' && d.clock) setZone(d.clock.zone, d.clock.label);
        if (!state.next) toast(`${d.setting.label}: ${now.reset ? 'back to ' : ''}${d.setting.shown}`, 'ok');
      } catch (e) {
        toast(e.message, 'bad');
      }
    }
    saving.delete(key);
    const done = rowOf(key);
    if (done) done.removeAttribute('aria-busy');
    redraw(key);  // what the server has now, whatever happened
  }
  function step(key, direction, input) {
    const it = items.get(key);
    let current = Number(input.value);
    if (!Number.isFinite(current) || input.value.trim() === '') current = it.value;
    const next = Math.max(it.lo, Math.min(current + direction * it.step, it.hi));
    // A value outside the range may stay, but a step never goes the wrong way.
    if (direction > 0 ? next <= current : next >= current) {
      toast(`That is the ${direction > 0 ? 'highest' : 'lowest'} value.`);
      return;
    }
    input.value = next;
    drop(key);
    timers.set(key, {value: next, timer: setTimeout(() => { timers.delete(key); save(key, {value: next}); }, WAIT)});
  }
  function drop(key) {  // forget taps that were not sent
    const waiting = timers.get(key);
    if (waiting) clearTimeout(waiting.timer);
    timers.delete(key);
  }
  const keyOf = target => { const r = target.closest('.srow'); return r && r.dataset.key; };

  page.onclick = e => {
    const key = keyOf(e.target); if (!key || !items.has(key)) return;
    const b = e.target.closest('button'); if (!b) return;
    const line = rowOf(key);
    if (b.dataset.step) step(key, Number(b.dataset.step), $('input', line));
    else if (b.hasAttribute('data-toggle')) {
      const on = b.getAttribute('aria-checked') !== 'true';
      b.setAttribute('aria-checked', on);  // the wish; the answer redraws it
      $('.state', line).textContent = on ? 'On' : 'Off';
      save(key, {value: on});
    } else if (b.hasAttribute('data-reset')) {
      drop(key);
      save(key, {reset: true});
    }
  };
  page.onchange = e => {
    const key = keyOf(e.target); if (!key || !items.has(key)) return;
    const it = items.get(key), t = e.target;
    if (t.tagName === 'SELECT') save(key, {value: it.choices[Number(t.value)]});
    else if (t.tagName === 'INPUT') {
      drop(key);  // the typed number wins over −/+
      save(key, {value: t.value.trim()});
    }
  };
  page.onkeydown = e => {
    if (e.target.tagName !== 'INPUT') return;
    if (e.key === 'Enter') { e.preventDefault(); e.target.blur(); }  // blur sends it (change)
    else if (e.key === 'Escape') { const key = keyOf(e.target); drop(key); redraw(key); }
  };

  (async () => {
    try {
      const d = await api('/api/settings');
      d.settings.forEach(it => items.set(it.key, it));
      const groups = [...new Set(d.settings.map(it => it.group))];
      box.innerHTML = groups.map((g, i) => `<section class="tile sgroup rise" style="--i:${i}" data-group="${esc(g)}">
        <div class="top"><span class="label">${esc(g)}</span><span class="sub" data-count></span></div>
        ${d.settings.filter(it => it.group === g).map(row).join('')}</section>`).join('')
        || '<div class="tile empty"><b>No live settings</b></div>';
      counts();
    } catch (e) {
      box.innerHTML = `<div class="tile empty"><b>The settings could not be loaded</b>${esc(e.message)}</div>`;
    }
  })();
  return () => {
    // Taps that were still gathering are sent, not lost.
    timers.forEach(({timer, value}, key) => { clearTimeout(timer); save(key, {value}); });
    timers.clear();
    page.onclick = page.onchange = page.onkeydown = null;
  };
}

/* History page: how every file ended (uploaded, known, failed, cancelled); search, share, clear. */
import {$, SHARING, TZ_LABEL, api, clearDialog, debounce, esc, icon, latest, setNumber, shareDialog, stat, toast, when} from './core.js';

const CLS = {uploaded: 'ok', existing: 'info', failed: 'bad', cancelled: 'warn'};
const LABEL = {uploaded: 'Uploaded', existing: 'Known', failed: 'Failed', cancelled: 'Cancelled'};
const SHOWN = 400;

export function mount(page) {
  page.innerHTML = `
  <section class="bento" aria-label="History">
    <div class="tile feat col between rise"><div><div class="label">History</div><div class="big"><span id="nAll">0</span><small>events</small></div><div class="sub" id="span">How every file ended.</div></div>
      <div class="row wrap">${SHARING ? `<button class="btn sm" id="share">${icon('share')} Share</button>` : ''}<button class="btn sm bad" id="clear">${icon('trash')} Clear…</button></div></div>
    ${stat('Uploaded', 'nuploaded', 'check', 'color:var(--ok)')}${stat('Known', 'nexisting', 'db', 'color:var(--info)')}${stat('Failed', 'nfailed', 'alert', 'color:var(--bad)')}${stat('Cancelled', 'ncancelled', 'stop', 'color:var(--warn)')}
    <div class="tile w4 h1 row wrap rise"><input class="field grow" id="q" type="search" placeholder="Filter by title, batch or reason…" aria-label="Filter" autocomplete="off">
      <select class="field fit" id="limit" aria-label="How many"><option value="200">Last 200</option><option value="1000">Last 1,000</option></select>
      ${Object.keys(CLS).map(k => `<button class="chip btnlike ${CLS[k]}" data-o="${k}" aria-pressed="true">${LABEL[k]}</button>`).join('')}</div>
  </section>
  <div class="tile list spaced" id="log"></div>`;
  const el = id => $('#' + id, page), on = new Set(Object.keys(CLS));
  let events = [];
  function draw() {
    const q = el('q').value.trim().toLowerCase();
    const rows = events.filter(e => on.has(e.outcome) && (!q || `${e.title} ${e.batch_name} ${e.reason}`.toLowerCase().includes(q)));
    el('log').innerHTML = rows.slice(0, SHOWN).map(e => `<div class="lrow"><time>${when(e.ts)}</time><span class="chip ${CLS[e.outcome] || ''} fix">${LABEL[e.outcome] || esc(e.outcome)}</span>
      <div class="grow"><b class="clip block" title="${esc(e.title)}">${esc(e.title)}</b><span class="sub clip block">${esc([e.batch_name, e.reason].filter(Boolean).join(' · '))}</span></div></div>`).join('')
      + (rows.length > SHOWN ? `<div class="lrow sub">… and ${rows.length - SHOWN} more: narrow the filter</div>` : '')
      || '<div class="empty"><b>Nothing to show</b></div>';
  }
  const load = latest(async signal => {
    events = (await api('/api/history?limit=' + el('limit').value, {signal})).events;
    setNumber(el('nAll'), events.length);
    Object.keys(CLS).forEach(k => setNumber(el('n' + k), events.filter(e => e.outcome === k).length));
    if (events.length) el('span').textContent = `${when(events[events.length - 1].ts)} to ${when(events[0].ts)}` + (TZ_LABEL ? ` (${TZ_LABEL})` : '');
    draw();
  });
  el('q').oninput = debounce(draw, 120);
  el('limit').onchange = load;
  page.onclick = async e => {
    try {
      if (e.target.closest('#share')) return shareDialog({kind: 'history', what: 'the history', params: {q: el('q').value.trim(), outcomes: [...on], limit: Number(el('limit').value)}});
      if (e.target.closest('#clear')) { if (await clearDialog({what: 'history', title: 'the history', note: 'Only this list: the library and the failure log stay.'}) !== null) load(); return; }
    } catch (err) { return toast(err.message, 'bad'); }
    const c = e.target.closest('[data-o]'); if (!c) return;
    const now = c.getAttribute('aria-pressed') !== 'true';
    c.setAttribute('aria-pressed', now); now ? on.add(c.dataset.o) : on.delete(c.dataset.o); draw();
  };
  load();
  return () => { page.onclick = null; };
}

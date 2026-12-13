/* Shared by every page. No framework, no CDN. */

export const $ = (sel, root = document) => root.querySelector(sel);
export const $$ = (sel, root = document) => [...root.querySelectorAll(sel)];
export const esc = s => String(s ?? '').replace(/[&<>"']/g,
  c => ({'&': '&amp;', '<': '&lt;', '>': '&gt;', '"': '&quot;', "'": '&#39;'}[c]));
export const httpLink = u => /^https?:\/\//i.test(u || '') ? u : '';
export const debounce = (fn, ms = 250) => { let t; return (...a) => { clearTimeout(t); t = setTimeout(() => fn(...a), ms); }; };

export const size = n => {
  n = Number(n) || 0;
  for (const unit of ['B', 'KB', 'MB', 'GB']) { if (n < 1024) return `${unit === 'B' ? n : n.toFixed(1)} ${unit}`; n /= 1024; }
  return `${n.toFixed(1)} TB`;
};
export const span = s => {
  s = Math.round(Number(s) || 0);
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return d ? `${d}d ${h}h` : h ? `${h}h ${m}m` : m ? `${m}m ${s % 60}s` : `${s}s`;
};

/* Times. The server stores Unix seconds and names its zone (TIMEZONE) in the
   page; every time is shown in that zone, whatever zone this device is in.
   TZ and TZ_LABEL are live bindings: setZone() updates them everywhere.
   Formatters are cached: making one per row is slow on long lists. */
export let TZ, TZ_LABEL = '';
const formats = new Map();
export function setZone(zone, label) {
  formats.clear();
  try { new Intl.DateTimeFormat(undefined, {timeZone: zone}); TZ = zone; TZ_LABEL = label || zone; }
  catch (e) {  // a browser that does not know the zone: this device's own
    TZ = undefined;
    try { TZ_LABEL = new Intl.DateTimeFormat(undefined, {timeZoneName: 'short'}).formatToParts(new Date()).find(p => p.type === 'timeZoneName').value; }
    catch (err) { TZ_LABEL = ''; }
  }
}
const zoneTag = document.querySelector('meta[name="tz"]');
setZone((zoneTag && zoneTag.content) || 'UTC', zoneTag && zoneTag.dataset.label);
export function dtf(options) {
  const key = JSON.stringify(options);
  if (!formats.has(key)) formats.set(key, new Intl.DateTimeFormat(undefined, {...options, timeZone: TZ}));
  return formats.get(key);
}
const show = (options, ts) => { try { return dtf(options).format(new Date(ts * 1000)); } catch (e) { return '–'; } };
const SHORT = {day: '2-digit', month: 'short', hour: '2-digit', minute: '2-digit'};
const CLOCK = {hour: '2-digit', minute: '2-digit', second: '2-digit'};
const FULL = {day: 'numeric', month: 'short', year: 'numeric', hour: '2-digit', minute: '2-digit'};
export const when = ts => ts ? show(SHORT, ts) : '–';                         // 13 Dec, 14:05
export const clockTime = ts => show(CLOCK, ts || Date.now() / 1000);          // 14:05:09 (now without ts)
export const fullTime = ts => ts ? `${show(FULL, ts)} ${TZ_LABEL}`.trim() : '–'; // 13 Dec 2026, 14:05 IST

const PATHS = {
  video: '<rect x="3" y="6" width="12" height="12" rx="2.5"/><path d="M15 10.5l6-3.5v10l-6-3.5"/>',
  doc: '<path d="M7 3h7l4 4v13a1 1 0 0 1-1 1H7a1 1 0 0 1-1-1V4a1 1 0 0 1 1-1z"/><path d="M14 3v4h4M9 13h6M9 17h4"/>',
  upload: '<path d="M12 16V4M7 9l5-5 5 5M5 20h14"/>', queue: '<path d="M4 7h16M4 12h16M4 17h10"/>',
  memory: '<rect x="5" y="5" width="14" height="14" rx="2.5"/><path d="M9 9h6v6H9zM9 2v3M15 2v3M9 19v3M15 19v3M2 9h3M2 15h3M19 9h3M19 15h3"/>',
  library: '<path d="M4 5h4v15H4zM10 5h4v15h-4zM16.5 6l3-.8 3 14-3 .8z" transform="translate(-1.5 0)"/>',
  lock: '<rect x="5" y="11" width="14" height="10" rx="2.5"/><path d="M8 11V8a4 4 0 0 1 8 0v3"/>',
  check: '<circle cx="12" cy="12" r="9"/><path d="M8 12.5l3 3 5-6"/>',
  db: '<ellipse cx="12" cy="6" rx="8" ry="3"/><path d="M4 6v6c0 1.7 3.6 3 8 3s8-1.3 8-3V6M4 12v6c0 1.7 3.6 3 8 3s8-1.3 8-3v-6"/>',
  alert: '<path d="M12 4l9 16H3z"/><path d="M12 10v4M12 17.2v.3"/>', stop: '<circle cx="12" cy="12" r="9"/><path d="M6 6l12 12"/>',
  clock: '<circle cx="12" cy="12" r="9"/><path d="M12 7v5l3 2"/>', cloud: '<path d="M7 18a4 4 0 0 1-.5-8A6 6 0 0 1 18 9a4.5 4.5 0 0 1-.5 9z"/>',
  users: '<circle cx="9" cy="8" r="3.5"/><path d="M3 20c0-4 3-6 6-6s6 2 6 6M16 5a3.5 3.5 0 0 1 0 6.5M18 14.5c2 .8 3 2.7 3 5.5"/>',
  palette: '<path d="M12 3a9 9 0 1 0 0 18c1.5 0 2-1 2-2s-.6-1.6-.6-2.6c0-1 .8-1.9 2-1.9H18a3 3 0 0 0 3-3c0-4.7-4-8.5-9-8.5z"/><circle cx="7.5" cy="11.5" r="1"/><circle cx="10" cy="7.5" r="1"/><circle cx="15" cy="7.5" r="1"/>',
  plus: '<path d="M12 5v14M5 12h14"/>', copy: '<rect x="8" y="8" width="12" height="12" rx="2.5"/><path d="M16 8V5.5A1.5 1.5 0 0 0 14.5 4h-9A1.5 1.5 0 0 0 4 5.5v9A1.5 1.5 0 0 0 5.5 16H8"/>',
  x: '<path d="M6 6l12 12M18 6L6 18"/>', menu: '<path d="M4 7h16M4 12h16M4 17h16"/>',
  gear: '<circle cx="12" cy="12" r="3"/><path d="M12 2.5v3M12 18.5v3M4.2 6l2.6 1.5M17.2 16.5l2.6 1.5M4.2 18l2.6-1.5M17.2 7.5L19.8 6"/><circle cx="12" cy="12" r="7"/>',
  share: '<circle cx="6" cy="12" r="2.5"/><circle cx="18" cy="6" r="2.5"/><circle cx="18" cy="18" r="2.5"/><path d="M8.2 10.9l7.6-3.8M8.2 13.1l7.6 3.8"/>',
  logs: '<path d="M5 4h14v16H5z"/><path d="M8 8h8M8 12h8M8 16h5"/>', link: '<path d="M10 14a4 4 0 0 0 5.7 0l3-3a4 4 0 0 0-5.7-5.7l-1 1M14 10a4 4 0 0 0-5.7 0l-3 3a4 4 0 0 0 5.7 5.7l1-1"/>',
  trash: '<path d="M4 7h16M10 11v6M14 11v6M6 7l1 13h10l1-13M9 7V4h6v3"/>', net: '<path d="M7 4v16M3 8l4-4 4 4M17 20V4M13 16l4 4 4-4"/>',
  disk: '<rect x="3" y="5" width="18" height="14" rx="2.5"/><path d="M3 14h18M16.5 16.5h.01"/>', restart: '<path d="M20 12a8 8 0 1 1-2.3-5.6M20 4v5h-5"/>',
  sliders: '<path d="M4 7h9M17 7h3M4 17h3M11 17h9"/><circle cx="15" cy="7" r="2"/><circle cx="9" cy="17" r="2"/>',
};
export const icon = name => `<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">${PATHS[name] || ''}</svg>`;

/* JSON in, JSON out. Errors carry the server's own message. `raw` sends a
   Blob or File as it is (a picture), instead of `body` as JSON. */
export async function api(url, {method = 'GET', body, raw, signal} = {}) {
  const type = raw ? {'Content-Type': raw.type || 'application/octet-stream'} : body ? {'Content-Type': 'application/json'} : {};
  const res = await fetch(url, {
    method, signal, credentials: 'same-origin',
    headers: {'X-Requested-With': 'telebatch', ...type},
    body: raw || (body ? JSON.stringify(body) : undefined),
  });
  if (res.status === 401) { location.href = '/login'; throw new Error('Signed out'); }
  let data = null;
  try { data = await res.json(); } catch (e) { /* not JSON */ }
  if (!res.ok || !data || data.ok === false)
    throw new Error((data && data.error) || (res.status === 503 ? 'The server is busy, try again.' : `Request failed (${res.status})`));
  return data;
}

/* One list request at a time: a newer one cancels the one in flight. */
export function latest(load) {
  let control = null;
  return async (...args) => {
    if (control) control.abort();
    const mine = control = new AbortController();
    try { return await load(mine.signal, ...args); }
    catch (e) { if (e.name !== 'AbortError') toast(e.message, 'bad'); return undefined; }
    finally { if (control === mine) control = null; }
  };
}

export function toast(text, kind = '') {
  const el = document.createElement('div');
  el.className = 'toast ' + kind;
  el.textContent = text;
  const host = $('#toasts');
  host.append(el);
  try {  // re-opened, so it is the newest thing in the top layer (above dialogs)
    if (host.matches(':popover-open')) host.hidePopover();
    host.showPopover();
  } catch (e) { /* no popover support */ }
  setTimeout(() => el.remove(), kind === 'bad' ? 6000 : 3000);
}

/* ask({...}) → the text, true, or null when cancelled. */
export function ask({title, text = '', label = '', value = '', type = 'text', confirm = 'OK', danger = false, input = false, html = ''}) {
  const dlg = $('#dialog');
  dlg.innerHTML = `<form method="dialog"><h3>${esc(title)}</h3>${text ? `<p>${esc(text)}</p>` : ''}${html}
    ${input ? `<input class="field" name="v" type="${type}" value="${esc(value)}" placeholder="${esc(label)}" autocomplete="off">` : ''}
    <div class="acts"><button class="btn" type="button" data-no>Cancel</button>
    <button class="btn ${danger ? 'bad' : 'pri'}" value="yes">${esc(confirm)}</button></div></form>`;
  dlg.onclick = dlg.onsubmit = null;  // left by shareDialog
  return new Promise(resolve => {
    $('[data-no]', dlg).onclick = () => dlg.close('no');
    dlg.onclose = () => resolve(dlg.returnValue !== 'yes' ? null : html ? $('form', dlg) : input ? $('input', dlg).value : true);
    dlg.returnValue = '';  // Escape keeps the old value: an earlier "yes" must not answer this one
    dlg.showModal();
    const field = $('input, textarea', dlg);
    if (field) { field.focus(); if (field.select) field.select(); }
  });
}

/* Copies, and says so on the button. Without HTTPS there is no clipboard
   API; the helper textarea must then sit inside the open dialog, because
   everything outside a modal is inert. */
export async function copyText(text, btn) {
  let done = false;
  try { await navigator.clipboard.writeText(text); done = true; }
  catch (e) {
    const t = document.createElement('textarea');
    t.value = text; t.readOnly = true; t.style.cssText = 'position:fixed;left:0;top:0;opacity:0';
    ($('dialog[open]') || document.body).append(t);
    t.focus(); t.select();
    try { done = document.execCommand('copy'); } catch (err) { /* blocked */ }
    t.remove();
  }
  if (btn && btn.isConnected) {
    btn.dataset.html ??= btn.innerHTML;
    btn.textContent = done ? (btn.classList.contains('ico') ? '✓' : 'Copied ✓') : 'Failed';
    clearTimeout(btn._t);
    btn._t = setTimeout(() => { btn.innerHTML = btn.dataset.html; }, 1500);
  }
  toast(done ? 'Copied' : 'The browser blocked copying. Select the text and press Ctrl+C.', done ? 'ok' : 'bad');
}

/* Numbers glide to their new value. */
export function setNumber(el, to) {
  if (!el) return;
  to = Number(to) || 0;
  const from = Number(el.dataset.v || 0);
  el.dataset.v = to;
  if (from === to || matchMedia('(prefers-reduced-motion:reduce)').matches || document.hidden) { el.textContent = to.toLocaleString(); return; }
  const start = performance.now();
  const step = now => {
    if (Number(el.dataset.v) !== to) return;
    const k = Math.min((now - start) / 450, 1), eased = 1 - Math.pow(1 - k, 3);
    el.textContent = Math.round(from + (to - from) * eased).toLocaleString();
    if (k < 1) requestAnimationFrame(step);
  };
  requestAnimationFrame(step);
}

/* Keyed update: rows stay in place and only change, so nothing flickers. */
export function syncList(box, items, key, create, update) {
  const old = new Map([...box.children].map(el => [el.dataset.key, el]));
  let prev = null;
  for (const item of items) {
    const k = String(key(item));
    let el = old.get(k);
    if (el) old.delete(k); else { el = create(item); el.dataset.key = k; }
    update(el, item);
    const want = prev ? prev.nextSibling : box.firstChild;
    if (want !== el) box.insertBefore(el, want);
    prev = el;
  }
  old.forEach(el => el.remove());
}

export const stat = (label, id, ic, style = '') => `<div class="tile w1 h1 stat rise"><div class="top"><span class="label">${label}</span><span class="gl">${icon(ic)}</span></div><div class="big" id="${id}" style="${style}">–</div></div>`;


/* Where a file is in the pipeline. The server decides it and sends it as
   `stage` (core/models.py stage_of, STAGES there in the same order); only an
   answer without one falls back to the state. */
export const STAGES = ['queued', 'preparing', 'downloading', 'processing', 'retrying', 'waiting', 'uploading'];
export const STAGE_LABEL = {queued: 'Queued', preparing: 'Preparing', downloading: 'Downloading', processing: 'Processing',
  retrying: 'Retrying', waiting: 'Waiting for upload', uploading: 'Uploading'};
export function stageOf(j) {
  if (j.stage && STAGE_LABEL[j.stage]) return j.stage;
  return {ready: 'waiting', downloading: 'downloading', processing: 'processing', uploading: 'uploading'}[j.state] || 'queued';
}

/* Shared links: on unless SHARE_LINKS=false; how long they live by default. */
const shareTag = document.querySelector('meta[name="share"]');
export const SHARING = !shareTag || shareTag.content !== 'off';
const SHARE_DEFAULT = (shareTag && shareTag.dataset.expiry) || '7d';
const EXPIRY = {'1h': '1 hour', '24h': '24 hours', '7d': '7 days'};

/* Readonly fields select themselves; [data-copytext] buttons copy their text. */
document.addEventListener('focusin', e => { if (e.target.matches && e.target.matches('input.field[readonly]')) e.target.select(); });
document.addEventListener('click', e => {
  const b = e.target.closest && e.target.closest('[data-copytext]');
  if (b) copyText(b.dataset.copytext, b);
});

/* Share a page as a link this bot serves itself (/s/…). what: shown in the
   title; links: offer to include source links. */
export function shareDialog({kind, params = {}, what = 'this page', links = false}) {
  if (!SHARING) { toast('Shared links are switched off (SHARE_LINKS).', 'bad'); return; }
  const dlg = $('#dialog'), mine = {};
  dlg._owner = mine;
  const expiry = kind === 'logs' ? '24h' : SHARE_DEFAULT;
  dlg.innerHTML = `<form method="dialog" class="share"><h3>Share ${esc(what)}</h3>
    <p>A read-only copy, as it is now, served by this bot. Anyone with the link can open it until it expires; revoke it any time on the System page. Secrets are masked and links are cut to their host${links ? ' unless you include them' : ''}.</p>
    <span class="label">Expires after</span>
    <div class="seg3" role="radiogroup" aria-label="Expires after">${Object.entries(EXPIRY).map(([v, t]) => `<label><input type="radio" name="exp" value="${v}" ${v === expiry ? 'checked' : ''}><span>${t}</span></label>`).join('')}</div>
    ${links ? '<label class="check"><input type="checkbox" name="links"> Include the source links (they can carry keys)</label>' : ''}
    <div class="acts"><button class="btn" type="button" data-no>Cancel</button><button class="btn pri" data-go>${icon('share')} Create link</button></div></form>`;
  dlg.returnValue = '';
  dlg.onclick = e => { if (e.target.closest('[data-no]')) dlg.close(); };
  dlg.onclose = () => { if (!dlg.open && dlg._owner === mine) { dlg.onclick = dlg.onsubmit = null; dlg._owner = null; } };
  dlg.onsubmit = async e => {
    e.preventDefault();
    const form = e.target, go = $('[data-go]', form);
    go.disabled = true; go.innerHTML = '<span class="spin"></span> Making the page…';
    try {
      const r = await api('/api/share', {method: 'POST', body: {kind, params, expires: form.elements.exp.value, links: !!(form.elements.links && form.elements.links.checked)}});
      if (dlg._owner !== mine || !dlg.open) { toast('Link made: it is listed on the System page.', 'ok'); return; }
      dlg.onsubmit = ev => ev.preventDefault();  // one link per dialog
      const field = (label, url) => `<span class="label">${label}</span><div class="linkbox"><input class="field slim" readonly value="${esc(url)}" aria-label="${label}">
        <button class="btn sm ico" type="button" data-copytext="${esc(url)}" title="Copy" aria-label="Copy">${icon('copy')}</button>
        <a class="btn sm ico" href="${esc(url)}" target="_blank" rel="noopener noreferrer" title="Open" aria-label="Open">${icon('link')}</a></div>`;
      dlg.innerHTML = `<form method="dialog" class="share"><h3>Link ready</h3>
        <p>${esc(r.title)} · expires ${esc(fullTime(r.expires_at))}</p>
        ${field('Page', r.live)}${field('Plain text', r.text)}
        ${r.local ? '<div class="note">This address only works on this machine or network. Set PUBLIC_URL to the address people reach the bot at.</div>' : ''}
        <div class="acts"><button class="btn pri" type="button" data-no>Done</button></div></form>`;
      const first = $('input', dlg); if (first) first.focus();
    } catch (err) {
      toast(err.message, 'bad');
      if (dlg._owner === mine && go.isConnected) { go.disabled = false; go.innerHTML = `${icon('share')} Create link`; }
    }
  };
  dlg.showModal();
  const checked = $('input[name=exp]:checked', dlg); if (checked) checked.focus();
}

/* Clear a list for one user or for everyone; the log only for everyone.
   Resolves to the number removed, or null. */
export async function clearDialog({what, title, note = ''}) {
  const d = await api('/api/clear?what=' + what);
  if (what === 'logs') {
    if (!d.total) { toast('The log is already empty.'); return null; }
    if (!await ask({title: `Clear ${title}?`, text: `${size(d.total)} of log lines go, for everyone. ${note}`.trim(), confirm: 'Clear', danger: true})) return null;
    const r = await api('/api/clear', {method: 'POST', body: {what}});
    toast(`Cleared ${size(r.removed)}`, 'ok');
    return r.removed;
  }
  if (!d.total) { toast('Nothing to clear.'); return null; }
  const unit = what === 'history' ? 'events' : 'files';
  const choice = (value, name, count, on) => `<label><input type="radio" name="who" value="${esc(value)}" ${on ? 'checked' : ''}><span class="grow">${esc(name)}</span><span class="n">${count.toLocaleString()}</span></label>`;
  const form = await ask({title: `Clear ${title}`, confirm: 'Clear', danger: true, html: `
    ${note ? `<p>${esc(note)}</p>` : ''}<span class="label">Whose ${unit}</span>
    <div class="pick">${choice('all', 'Everyone', d.total, true)}${d.users.map(u => choice(u.user_id, u.name, u.count, false)).join('')}</div>`});
  if (!form) return null;
  const who = form.elements.who.value;
  const r = await api('/api/clear', {method: 'POST', body: {what, user_id: who === 'all' ? null : who}});
  toast(`${r.removed.toLocaleString()} cleared (${r.who})`, 'ok');
  return r.removed;
}

/* Time left: null = not known yet. Whole minutes, never "0s". */
export const fmtLeft = s => {
  if (s === null || s === undefined) return 'estimating…';
  s = Math.round(Number(s) || 0);
  if (s < 60) return 'under a minute';
  const d = Math.floor(s / 86400), h = Math.floor(s % 86400 / 3600), m = Math.floor(s % 3600 / 60);
  return [d && `${d}d`, h && `${h}h`, m && `${m}m`].filter(Boolean).join(' ');
};

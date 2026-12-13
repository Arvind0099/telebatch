/* System page: health, sync and backups, restart, cookies, variables, API keys, default thumbnails, shared links. */
import {$, $$, SHARING, api, ask, esc, fullTime, icon, latest, setNumber, size, span, stat, toast, when} from './core.js';
import {mountApiTile} from './apikeys.js';
import {mountVars} from './vars.js';
import {cookieState, mountCookies} from './cookies.js';
import {mountWatermark} from './watermark.js';

const KIND = {queue: 'Queue', library: 'Library', batch: 'Batch', failures: 'Failures', failure: 'Failure', logs: 'Log', history: 'History', system: 'System'};
/* The next platform restart: a window (Heroku restarts a dyno once a day, 24 h
   to 24 h 216 min after it started). */
function restartText(r) {
  const now = Date.now() / 1000, a = r.earliest - now, b = r.latest - now;
  return b <= 0 ? 'Overdue' : a > 0 ? `in ${span(a)} to ${span(b)}` : `any time now, at the latest in ${span(b)}`;
}

const NAMES = {heavy_slots: 'Video slots', light_slots: 'Document slots', upload_slots: 'Upload slots', ready_limit: 'Waiting uploads, at most', attempts: 'Attempts per file', split_mb: 'Split above', backup_hours: 'Backup every', auto_resume: 'Resume after a restart'};

export function mount(page) {
  page.innerHTML = `
  <section class="bento" aria-label="System">
    <div class="tile feat col between rise"><div><div class="top"><span class="label">MongoDB sync</span><span class="gl">${icon('cloud')}</span></div><div class="big" id="sync">–</div><div class="sub" id="syncSub">&nbsp;</div></div></div>
    <div class="tile col between rise"><div><div class="top"><span class="label">Backup</span><span class="gl">${icon('db')}</span></div><div class="big mid" id="bk">–</div><div class="sub" id="bkSub">&nbsp;</div><div class="sub" id="libFile"></div></div><div class="row"><button class="btn sm pri" id="backup">Back up now</button><a class="btn sm" id="bkLink" target="_blank" rel="noopener" hidden>Open</a></div></div>
    ${stat('Files', 'nI', 'video')}${stat('Database', 'nDb', 'db')}${stat('Cache hits', 'nC', 'memory')}${stat('Cookies', 'nK', 'lock')}
    <div class="tile w3 h1 restart rise" id="restartTile" hidden><div class="top"><span class="label">Next platform restart</span><span class="gl">${icon('restart')}</span></div>
      <div><div class="big mid" id="rs">–</div><div class="sub" id="rsSub">&nbsp;</div></div></div>
    <div class="tile w3 h1 restart rise" id="workTile"><div class="top"><span class="label">Work folder · downloads in progress</span><span class="gl">${icon('disk')}</span></div>
      <div><div class="big mid"><span id="wk">–</span></div><div class="sub" id="wkSub">&nbsp;</div></div></div>
  </section>
  <section class="tile spaced" id="jar" aria-label="Cookies"></section>
  <section class="tile spaced" id="sharesBox"><div class="top"><span class="label">Shared links</span><span class="gl">${icon('share')}</span></div><div id="shares"></div></section>
  <div class="two"><section class="tile"><div class="top"><span class="label">Who has access</span><span class="gl">${icon('users')}</span></div><div id="users"></div><div class="row spaced"><button class="btn sm" id="addUser">${icon('plus')} Add user</button></div></section>
  <section class="tile"><div class="top"><span class="label">Settings · live</span><a class="btn sm" href="/settings">Change</a></div><div id="settings"></div><div class="label spaced">Sources</div><div class="row wrap chips" id="sources"></div></section></div>
  ${thumbTile()}
  <section class="tile spaced" id="watermark" aria-label="PDF watermark"></section>
  <section class="tile spaced" id="varsTile" aria-label="Variables"></section>
  <section class="tile spaced" id="api" aria-label="API access"></section>`;
  const el = id => $('#' + id, page);
  let pending = false;  // a restore did not work: a backup needs a "yes"
  const jar = mountCookies(el('jar'), c => { el('nK').textContent = cookieState(c)[2]; });
  const load = latest(async signal => {
    const d = await api('/api/system', {signal}), s = d.sync;
    el('sync').textContent = !s.enabled ? 'Off' : s.error ? 'Offline' : s.pending ? `${s.pending.toLocaleString()} to send` : 'In step';
    el('syncSub').textContent = !s.enabled ? 'SQLite and Telegram backups only.' : s.error || `Last push ${when(s.last_push)} · last pull ${when(s.last_pull)}`;
    const b = d.backup || {};
    el('bk').textContent = b.ts ? when(b.ts) : 'None yet';
    el('bkSub').textContent = b.ts ? `${size(b.size)} · ${(b.items || 0).toLocaleString()} files` : 'A backup is a copy of the library in Telegram.';
    el('bkLink').hidden = !/^https:/.test(b.link || ''); el('bkLink').href = b.link || '#';
    const db = d.database || {}, fix = db.last_repair;
    const [kind, line] = db.state === 'damaged' ? ['bad', `Library file damaged (${db.reason}). /restart repairs it.`]
      : db.restore_pending ? ['warn', `Restore pending (${db.restore_pending}). Automatic backups wait.`]
      : ['ok', fix ? `Library file healthy (repaired ${when(fix.ts)}: ${fix.note})` : 'Library file healthy'];
    const kept = db.rescued ? ` ${db.rescued.toLocaleString()} upload(s) kept in the rescue journal until the next start.` : '';
    el('libFile').innerHTML = `<span class="dot ${kind}"></span>${esc(line + kept)}`;
    pending = !!db.restore_pending;
    setNumber(el('nI'), d.totals.items);
    el('nDb').textContent = size(d.system.db_size); el('nC').textContent = d.cache.hit_rate + '%';
    el('nK').textContent = cookieState(d.cookies)[2]; jar.render(d.cookies);
    el('users').innerHTML = d.users.map(u => `<div class="lrow"><span class="grow"><b>${esc(u.note || 'User')}</b> <span class="sub mono">${esc(u.id)}</span></span><button class="btn ico bad" data-deny="${esc(u.id)}" aria-label="Remove">${icon('x')}</button></div>`).join('') || '<div class="sub spaced">Only the owners and sudo users from the configuration.</div>';
    const changed = new Set(d.changed || []), shown = d.shown || {};
    el('settings').innerHTML = Object.entries(NAMES).map(([k, n]) => `<div class="lrow"><span class="grow">${n}${changed.has(k) ? ' <span class="chip a1">changed</span>' : ''}</span><b class="mono">${esc(shown[k] ?? d.settings[k])}</b></div>`).join('')
      + `<div class="lrow"><span class="grow">Time zone${changed.has('timezone') ? ' <span class="chip a1">changed</span>' : ''}</span><b class="mono">${esc([d.clock.zone, d.clock.label, d.clock.offset].join(' · '))}</b></div>`
      + `<div class="lrow"><span class="grow">Up for</span><b class="mono">${span(d.system.uptime)}</b></div>`;
    el('sources').innerHTML = d.sources.map(n => `<span class="chip a2">${esc(n)}</span>`).join('');
    const rs = d.system.restart;
    el('restartTile').hidden = !rs;
    el('workTile').classList.toggle('w6', !rs);
    if (rs) {
      el('rs').textContent = restartText(rs);
      el('rsSub').textContent = `${rs.dyno} · ` + (rs.resumes ? 'running batches continue after it by themselves' : 'running batches wait for /resume after it');
    }
    el('wk').textContent = `${(d.system.work_mb || 0).toLocaleString()} MB`;
    el('wkSub').textContent = `${(d.system.work_files || 0).toLocaleString()} files · machine: ${d.system.disk_free_gb} GB free`;
    await shares(d.share || {on: SHARING, active: 0});
  });
  async function shares(info) {
    const box = el('shares');
    if (!info.on) { box.innerHTML = '<div class="sub spaced">Switched off (SHARE_LINKS=false): nothing can be shared and no link opens.</div>'; return; }
    const list = info.active ? (await api('/api/shares')).shares : [];
    box.innerHTML = list.map(x => `<div class="lrow"><span class="schip" data-k="${Object.keys(KIND).indexOf(x.kind) + 1}">${esc(KIND[x.kind] || x.kind)}</span>
      <span class="grow"><b class="clip block" title="${esc(x.title)}">${esc(x.title)}</b><span class="sub">made ${when(x.created_at)} · ${size(x.size)} · expires ${esc(x.expires_at ? fullTime(x.expires_at) : 'never')}</span></span>
      <button class="btn sm bad" data-revoke="${esc(x.id)}">Revoke</button></div>`).join('')
      || '<div class="sub spaced">None. Pages have a Share button: it makes a link to a read-only copy that this bot serves until it expires.</div>';
  }
  page.onclick = async e => {
    const b = e.target.closest('button'); if (!b) return;
    try {
      if (b.id === 'backup') {
        if (pending && !await ask({title: 'Back up anyway?', text: 'The last restore did not work. A backup now replaces the good one in the pin; restore that one first if you can.', confirm: 'Back up anyway', danger: true})) return;
        b.disabled = true;
        try { const r = await api('/api/backup', {method: 'POST', body: pending ? {force: true} : undefined}); toast(`Backup stored (${size(r.size)})`, 'ok'); } finally { b.disabled = false; }
      }
      else if (b.id === 'addUser') {
        const form = await ask({title: 'Give access', confirm: 'Add', html: '<label class="label" for="ui">Telegram id</label><input class="field" id="ui" name="uid" inputmode="numeric" placeholder="123456789"><label class="label" for="un">Name</label><input class="field" id="un" name="note" maxlength="60">'});
        if (!form) return;
        await api('/api/users', {method: 'POST', body: {id: form.elements.uid.value, note: form.elements.note.value}}); toast('Added', 'ok');
      } else if (b.dataset.revoke) {
        if (!await ask({title: 'Revoke this link?', text: 'It stops working at once, for everyone who has it.', confirm: 'Revoke', danger: true})) return;
        await api('/api/shares/' + b.dataset.revoke, {method: 'DELETE'}); toast('Revoked', 'ok');
      } else if (b.dataset.deny) {
        if (!await ask({title: 'Remove access?', text: 'Their running batches are cancelled.', confirm: 'Remove', danger: true})) return;
        await api('/api/users/' + b.dataset.deny, {method: 'DELETE'}); toast('Removed', 'ok');
      } else return;
      load();
    } catch (err) { toast(err.message, 'bad'); }
  };
  load();
  mountVars($('#varsTile', page));
  const leaveWatermark = mountWatermark($('#watermark', page));
  const apiTile = mountApiTile(el('api'));
  const stopThumbs = thumbs($('#thumbs', page));
  const timer = setInterval(() => { if (!document.hidden) { load(); apiTile.load(); } }, 15000);
  return () => { clearInterval(timer); page.onclick = null; apiTile.stop(); stopThumbs(); jar.destroy(); leaveWatermark(); };
}

/* ── default thumbnails: one for videos, one for documents ── */
const THUMB_KINDS = [['video', 'Videos', 'Audio files use it too. Without one, a frame of the video.'], ['document', 'Documents', 'Without one, Telegram shows a file icon.']];
const THUMB_MAX = 8 * 1024 * 1024;

function thumbTile() {
  return `<section class="tile spaced" id="thumbs"><div class="top"><span class="label">Default thumbnails</span><span class="gl">${icon('video')}</span></div>
    <div class="sub">For every upload of somebody without a thumbnail of their own (/thumb). A JPG, PNG or WebP picture becomes a JPEG of at most 320 px.</div>
    <div class="thumbs">${THUMB_KINDS.map(([kind, label, note]) => `<div class="thumb" data-kind="${kind}">
      <div class="pic"><img alt="${label}: the default thumbnail" hidden><span class="sub">None</span></div>
      <div class="grow"><b>${label}</b><div class="sub meta">${note}</div>
        <div class="row wrap spaced"><button class="btn sm pri" data-pick>${icon('upload')} Upload</button><button class="btn sm bad" data-unset hidden>Remove</button></div>
        <input type="file" accept="image/jpeg,image/png,image/webp" hidden></div></div>`).join('')}</div>
    <div class="sub spaced" data-hint hidden></div></section>`;
}

function thumbs(tile) {
  const notes = Object.fromEntries(THUMB_KINDS.map(([k, , note]) => [k, note]));
  function render(d) {
    for (const box of $$('.thumb', tile)) {
      const t = d.thumbs[box.dataset.kind] || {}, img = $('img', box);
      img.hidden = !t.set; $('.pic>.sub', box).hidden = t.set; $('[data-unset]', box).hidden = !t.set;
      if (t.set) img.src = `/api/thumbs/${box.dataset.kind}.jpg?v=${t.updated}`; else img.removeAttribute('src');
      $('.meta', box).textContent = t.set ? `${t.width}×${t.height} · ${size(t.size)} · ${when(t.updated)}` : notes[box.dataset.kind];
    }
    const hint = $('[data-hint]', tile);
    hint.hidden = !d.own;
    hint.textContent = d.own ? `${d.own.toLocaleString()} user(s) have a thumbnail of their own (/thumb), which is used instead` + (d.owner_has_own ? ', you as well.' : '.') : '';
  }
  const load = () => api('/api/thumbs').then(render).catch(e => toast(e.message, 'bad'));
  tile.onclick = async e => {
    const b = e.target.closest('button'), box = b && b.closest('.thumb');
    if (!box) return;
    if ('pick' in b.dataset) { $('input[type=file]', box).click(); return; }
    if (!await ask({title: 'Remove this default thumbnail?', text: 'Uploads without a thumbnail of their own get none (videos: a frame of the video).', confirm: 'Remove', danger: true})) return;
    try { render(await api('/api/thumbs/' + box.dataset.kind, {method: 'DELETE'})); toast('Removed', 'ok'); }
    catch (err) { toast(err.message, 'bad'); }
  };
  tile.onchange = async e => {
    const input = e.target, box = input.closest('.thumb'), file = input.files && input.files[0];
    input.value = '';
    if (!file || !box) return;
    if (file.size > THUMB_MAX) { toast('That picture is too big: at most 8 MB.', 'bad'); return; }
    const button = $('[data-pick]', box);
    button.disabled = true;
    try { render(await api('/api/thumbs/' + box.dataset.kind, {method: 'PUT', raw: file})); toast('Thumbnail saved', 'ok'); }
    catch (err) { toast(err.message, 'bad'); }
    finally { button.disabled = false; }
  };
  load();
  return () => { tile.onclick = tile.onchange = null; };
}

import {$, api, ask, esc, icon, latest, setNumber, size, span, stat, toast, when} from './core.js';
import {mountApiTile} from './apikeys.js';
import {mountVars} from './vars.js';

const NAMES = {heavy_slots: 'Video slots', light_slots: 'Document slots', upload_slots: 'Upload slots', ready_limit: 'Waiting uploads, at most', attempts: 'Attempts per file', split_mb: 'Split above', backup_hours: 'Backup every', auto_resume: 'Resume after a restart'};

export function mount(page) {
  page.innerHTML = `
  <section class="bento" aria-label="System">
    <div class="tile feat col between rise"><div><div class="top"><span class="label">MongoDB sync</span><span class="gl">${icon('cloud')}</span></div><div class="big" id="sync">–</div><div class="sub" id="syncSub">&nbsp;</div></div></div>
    <div class="tile col between rise"><div><div class="top"><span class="label">Backup</span><span class="gl">${icon('db')}</span></div><div class="big mid" id="bk">–</div><div class="sub" id="bkSub">&nbsp;</div><div class="sub" id="libFile"></div></div><div class="row"><button class="btn sm pri" id="backup">Back up now</button><a class="btn sm" id="bkLink" target="_blank" rel="noopener" hidden>Open</a></div></div>
    ${stat('Files', 'nI', 'video')}${stat('Database', 'nDb', 'db')}${stat('Cache hits', 'nC', 'memory')}${stat('Cookies', 'nK', 'lock')}
  </section>
  <div class="two"><section class="tile"><div class="top"><span class="label">Who has access</span><span class="gl">${icon('users')}</span></div><div id="users"></div><div class="row spaced"><button class="btn sm" id="addUser">${icon('plus')} Add user</button></div></section>
  <section class="tile"><div class="top"><span class="label">Settings · live</span><a class="btn sm" href="/settings">Change</a></div><div id="settings"></div><div class="label spaced">Sources</div><div class="row wrap chips" id="sources"></div></section></div>
  <section class="tile spaced" id="varsTile" aria-label="Variables"></section>
  <section class="tile spaced" id="api" aria-label="API access"></section>`;
  const el = id => $('#' + id, page);
  let pending = false;  // a restore did not work: a backup needs a "yes"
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
    el('nDb').textContent = size(d.system.db_size); el('nC').textContent = d.cache.hit_rate + '%'; el('nK').textContent = d.cookies ? 'Set' : 'None';
    el('users').innerHTML = d.users.map(u => `<div class="lrow"><span class="grow"><b>${esc(u.note || 'User')}</b> <span class="sub mono">${esc(u.id)}</span></span><button class="btn ico bad" data-deny="${esc(u.id)}" aria-label="Remove">${icon('x')}</button></div>`).join('') || '<div class="sub spaced">Only the owners and sudo users from the configuration.</div>';
    const changed = new Set(d.changed || []), shown = d.shown || {};
    el('settings').innerHTML = Object.entries(NAMES).map(([k, n]) => `<div class="lrow"><span class="grow">${n}${changed.has(k) ? ' <span class="chip a1">changed</span>' : ''}</span><b class="mono">${esc(shown[k] ?? d.settings[k])}</b></div>`).join('')
      + `<div class="lrow"><span class="grow">Time zone${changed.has('timezone') ? ' <span class="chip a1">changed</span>' : ''}</span><b class="mono">${esc([d.clock.zone, d.clock.label, d.clock.offset].join(' · '))}</b></div>`
      + `<div class="lrow"><span class="grow">Up for</span><b class="mono">${span(d.system.uptime)}</b></div>`;
    el('sources').innerHTML = d.sources.map(n => `<span class="chip a2">${esc(n)}</span>`).join('');
  });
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
      } else if (b.dataset.deny) {
        if (!await ask({title: 'Remove access?', text: 'Their running batches are cancelled.', confirm: 'Remove', danger: true})) return;
        await api('/api/users/' + b.dataset.deny, {method: 'DELETE'}); toast('Removed', 'ok');
      } else return;
      load();
    } catch (err) { toast(err.message, 'bad'); }
  };
  load();
  mountVars($('#varsTile', page));
  const apiTile = mountApiTile(el('api'));
  const timer = setInterval(() => { if (!document.hidden) { load(); apiTile.load(); } }, 15000);
  return () => { clearInterval(timer); page.onclick = null; apiTile.stop(); };
}

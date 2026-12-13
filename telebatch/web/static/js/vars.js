/* The Variables tile of the System page: the shared variables. Write-only:
   the server never sends a value, and the dialog is emptied as soon as it
   closes, so a typed value does not stay in the page. */
import {$, api, ask, copyText, esc, icon, latest, toast, when} from './core.js';

const KEEP = 'empty = keep the saved one';

export function mountVars(box) {
  box.innerHTML = `<div class="top"><span class="label">Variables</span><span class="gl">${icon('lock')}</span></div>
    <p class="sub vhelp">Tokens and keys for downloads. Write <b class="mono">{{NAME}}</b> in a link of one of its domains, or send it as a header to them. A value can be saved, never read back.</p>
    <div id="varList"><div class="sub spaced">Loading…</div></div>
    <div class="row spaced"><button class="btn sm" data-var-add>${icon('plus')} Add</button></div>`;
  let entries = [];
  const list = $('#varList', box);
  const load = latest(async signal => {
    const d = await api('/api/vars', {signal});
    entries = d.entries;
    list.innerHTML = entries.map(row).join('') || `<div class="sub spaced">${d.loaded ? 'None yet. Users can keep their own with /var in the bot.' : 'Loading…'}</div>`;
  });

  box.addEventListener('click', async e => {
    const b = e.target.closest('button'); if (!b) return;
    const entry = entries.find(v => v.name === (b.dataset.varEdit || b.dataset.varDel || b.dataset.varCopy));
    try {
      if (b.dataset.varCopy) { copyText(`{{${b.dataset.varCopy}}}`, b); return; }
      if (b.hasAttribute('data-var-add')) { if (!await edit(null)) return; }
      else if (b.dataset.varEdit) { if (!entry || !await edit(entry)) return; }
      else if (b.dataset.varDel) {
        if (!await ask({title: `Delete ${b.dataset.varDel}?`, text: 'Downloads that use it will stop working. The value cannot be read back.', confirm: 'Delete', danger: true})) return;
        await api('/api/vars/' + encodeURIComponent(b.dataset.varDel), {method: 'DELETE'});
        toast('Deleted', 'ok');
      } else return;
      load();
    } catch (err) { toast(err.message, 'bad'); }
  });

  load();
  const timer = setInterval(() => {
    if (!box.isConnected) clearInterval(timer);  // the page was left
    else if (!document.hidden && !$('dialog[open]')) load();
  }, 15000);
}

function row(v) {
  const state = v.set ? `<span class="chip ok">${esc(v.preview)} · ${esc(v.length)}</span>` : '<span class="chip warn">not set</span>';
  const where = v.hosts.length ? `Domains: ${v.hosts.join(', ')}${v.header ? ` · sent as header ${v.header}` : ''}` : 'No domain: only for plugins';
  const changed = [v.note, v.updated ? `changed ${when(v.updated)}` : ''].filter(Boolean).join(' · ');
  const copy = !v.declared && v.set && v.hosts.length
    ? `<button class="btn sm" data-var-copy="${esc(v.name)}" title="Copy {{${esc(v.name)}}} for a link" aria-label="Copy {{${esc(v.name)}}}">${icon('copy')} Copy</button>` : '';
  const del = v.set ? `<button class="btn ico bad" data-var-del="${esc(v.name)}" aria-label="Delete ${esc(v.name)}" title="Delete">${icon('x')}</button>` : '';
  return `<div class="lrow varrow"><span class="grow">
      <span class="row wrap vname"><b class="mono">${esc(v.name)}</b>${v.label ? `<span class="sub">${esc(v.label)}</span>` : ''}${state}</span>
      <span class="sub block">${esc(where)}</span>
      ${v.help ? `<span class="sub block">${esc(v.help)}</span>` : ''}
      ${changed ? `<span class="sub block">${esc(changed)}</span>` : ''}
    </span>
    <span class="row vacts">${copy}<button class="btn sm" data-var-edit="${esc(v.name)}">${v.set ? 'Change' : 'Set'}</button>${del}</span></div>`;
}

function form(v, draft) {
  const declared = v && v.declared;
  const note = v && v.set ? '<p>Changing the domains or the header needs the value again.</p>' : '';
  return `${v && v.help ? `<p>${esc(v.help)}</p>` : ''}${declared ? '' : note}
    ${v ? '' : `<label class="label" for="vName">Name</label><input class="field mono" id="vName" name="vname" maxlength="40" autocomplete="off" spellcheck="false" placeholder="SITE_TOKEN" value="${esc(draft.name)}">`}
    <label class="label" for="vValue">Value</label>
    <div class="row"><input class="field mono" id="vValue" name="vvalue" type="password" maxlength="4096" autocomplete="new-password" spellcheck="false" placeholder="${v && v.set ? KEEP : ''}"><button class="btn sm" type="button" data-show aria-pressed="false">Show</button></div>
    ${declared ? '' : `<label class="label" for="vHosts">Domains</label><input class="field" id="vHosts" name="vhosts" autocomplete="off" spellcheck="false" placeholder="site.com, cdn.site.com" value="${esc(draft.hosts)}">
    <label class="label" for="vHeader">Header (optional)</label><input class="field" id="vHeader" name="vheader" maxlength="60" autocomplete="off" spellcheck="false" placeholder="Authorization" value="${esc(draft.header)}">`}
    <label class="label" for="vNote">Note (optional)</label><input class="field" id="vNote" name="vnote" maxlength="120" autocomplete="off" value="${esc(draft.note)}">`;
}

/* Add (v = null), set or change one. Asks again after a refusal, with
   everything but the value kept. True when something was saved. */
async function edit(v) {
  let draft = {name: '', hosts: v ? v.hosts.join(', ') : '', header: v ? v.header : '', note: v ? v.note : ''};
  let refused = '';
  for (;;) {
    const answer = ask({title: v ? `${v.set ? 'Change' : 'Set'} ${v.name}` : 'Add a variable', confirm: 'Save', html: form(v, draft)});
    if (refused) { toast(refused, 'bad'); refused = ''; }  // after the dialog: above it, not under its backdrop
    const dlg = $('#dialog'), show = $('[data-show]', dlg);
    show.onclick = () => {
      const field = $('#vValue', dlg), hidden = field.type === 'password';
      field.type = hidden ? 'text' : 'password';
      show.textContent = hidden ? 'Hide' : 'Show';
      show.setAttribute('aria-pressed', String(hidden));
      field.focus();
    };
    const done = await answer;
    let body = null;
    if (done) {
      const f = done.elements;
      body = {name: v ? v.name : f.namedItem('vname').value, value: f.namedItem('vvalue').value, note: f.namedItem('vnote').value, new: !v};
      if (!v || !v.declared) { body.hosts = f.namedItem('vhosts').value; body.header = f.namedItem('vheader').value; }
      draft = {name: body.name, hosts: body.hosts ?? draft.hosts, header: body.header ?? draft.header, note: body.note};
    }
    dlg.innerHTML = '';  // the typed value must not stay in the page
    if (!body) return false;
    try {
      await api('/api/vars', {method: 'PUT', body});
      toast(`${body.name.trim() || 'Variable'} saved`, 'ok');
      return true;
    } catch (err) { refused = err.message; }
  }
}

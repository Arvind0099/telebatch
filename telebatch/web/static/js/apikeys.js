/* System page: API keys for other programs and the batches they sent
   (docs/API.md, "Batch API for your programs"). A key is shown once, in a
   dialog that forgets it when it closes; the server keeps only its SHA-256. */
import {$, api, ask, copyText, esc, icon, toast, when} from './core.js';

const KEY_ICON = '<svg class="ic" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><circle cx="8" cy="15" r="4"/><path d="M11 12l9-9M16 7l3 3M14 9l2 2"/></svg>';
const STATES = {queued: '', running: 'a1', paused: 'warn', done: 'ok', cancelled: 'warn', interrupted: 'bad'};
const EXAMPLE = {name: 'Course notes', links: ['https://example.com/notes.pdf', {title: 'Lecture 1', url: 'https://example.com/lecture-1.mp4'}]};

function examples(key) {
  const base = location.origin, body = JSON.stringify(EXAMPLE);
  return {
    curl: `curl -X POST ${base}/api/v1/batches \\\n  -H "Authorization: Bearer ${key}" \\\n  -H "Content-Type: application/json" \\\n  -d '${body}'`,
    python: `import requests\n\nanswer = requests.post(\n    "${base}/api/v1/batches",\n    headers={"Authorization": "Bearer ${key}"},\n    json=${body},\n)\nprint(answer.status_code, answer.json())  # 202: queued; poll answer.headers["Location"]`,
  };
}

export function mountApiTile(box) {
  box.innerHTML = `
    <div class="top"><span class="label">API access · programs that send batches</span><span class="gl">${KEY_ICON}</span></div>
    <div class="sub" data-api-note>&nbsp;</div>
    <div class="two">
      <div><div class="label">Keys</div><div data-api-keys></div><div class="row spaced"><button class="btn sm" data-api-new>${icon('plus')} New key</button></div></div>
      <div><div class="label">Recent batches from programs</div><div data-api-runs></div></div>
    </div>
    <details class="howto spaced"><summary class="label">How to send a batch</summary><div class="kv spaced">
      <div class="sub">Make a key, then send <span class="mono">POST /api/v1/batches</span> with it in a header (never in the address).
        The answer names the new batch; ask <span class="mono">GET /api/v1/batches/&lt;id&gt;</span> until its state is
        <span class="mono">done</span> or <span class="mono">cancelled</span>. Everything is in docs/API.md.</div>
      <pre class="code" data-api-howto></pre>
      <div class="sub">Each key acts as the person you choose: its batches are theirs (fair share, status card in their chat, /cancel).
        Deleting a key stops it at once; batches it sent keep running. Never put a key into a web page: every visitor could read it.</div>
    </div></details>`;
  const part = name => $(`[data-api-${name}]`, box);
  part('howto').textContent = examples('tbk_…').curl;
  let users = [];

  async function load() {
    try {
      const [k, b] = await Promise.all([api('/api/keys'), api('/api/apibatches?limit=20')]);
      users = k.users;
      part('note').textContent = k.enabled
        ? `${k.keys.length} of 20 keys. Programs reach ${location.origin}/api/v1 with one of them.`
        : 'Switched off (API_ENABLED=false): keys are kept, but /api/v1 answers 404.';
      part('keys').innerHTML = k.keys.map(e => `<div class="lrow"><span class="grow"><b>${esc(e.name)}</b> <span class="chip mono">${esc(e.hint)}</span>
        <span class="sub block">acts as ${esc(e.user)} · made ${esc(when(e.created_at))} · last used ${esc(when(e.last_used_at))}</span></span>
        <button class="btn ico bad" data-api-drop="${esc(e.id)}" data-api-name="${esc(e.name)}" aria-label="Delete key ${esc(e.name)}" title="Delete">${icon('x')}</button></div>`).join('')
        || '<div class="sub spaced">No keys yet. A key lets a script, a CI job or another bot queue batches here.</div>';
      part('runs').innerHTML = b.batches.map(r => `<div class="lrow"><span class="grow"><b class="clip block">${esc(r.name)}</b>
        <span class="sub block">${esc(r.key)} · ${r.settled.toLocaleString()} of ${r.total.toLocaleString()}${r.counts.failed ? ` · ${r.counts.failed.toLocaleString()} failed` : ''} · ${esc(when(r.created_at))}</span></span>
        <span class="chip ${STATES[r.state] ?? ''}">${esc(r.state)}</span>${r.state === 'queued' || r.state === 'running'
          ? `<button class="btn sm bad" data-api-cancel="${esc(r.id)}" data-api-name="${esc(r.name)}">Cancel</button>` : ''}</div>`).join('')
        || '<div class="sub spaced">Nothing sent through the API yet.</div>';
    } catch (err) { part('note').textContent = err.message; }
  }

  async function make() {
    const options = users.map(u => `<option value="${esc(u.id)}">${esc(u.label)} · ${esc(u.id)}</option>`).join('');
    const form = await ask({title: 'New API key', confirm: 'Make key', html: `
      <label class="label" for="akn">Name: the program that will use it</label><input class="field" id="akn" name="name" maxlength="60" required placeholder="Nightly sync" autocomplete="off">
      <label class="label" for="aku">Acts as</label><select class="field" id="aku" name="user">${options}</select>
      <p class="sub spaced">Its batches belong to this person: their status cards, their /cancel. The key is shown once.</p>`});
    if (!form) return;
    const made = await api('/api/keys', {method: 'POST', body: {name: form.elements.name.value, user_id: form.elements.user.value}});
    showOnce(made.key, made.entry);
  }

  /* The only place a key is ever shown. Closing the dialog removes it from
     the page; there is no way to see it again. */
  function showOnce(key, entry) {
    const dlg = $('#dialog'), ex = examples(key);
    dlg.classList.add('wide');
    dlg.innerHTML = `<form method="dialog"><h3>Key for “${esc(entry.name)}”</h3>
      <p>Copy it now: it is shown only this once. TeleBatch keeps nothing but a fingerprint of it.</p>
      <div class="row"><input class="field mono" readonly value="${esc(key)}" aria-label="The new API key" data-key-field>
        <button class="btn" type="button" data-copy="key">${icon('copy')} Copy</button></div>
      <div class="between spaced"><span class="label">curl</span><button class="btn sm" type="button" data-copy="curl">${icon('copy')} Copy</button></div><pre class="code">${esc(ex.curl)}</pre>
      <div class="between spaced"><span class="label">Python</span><button class="btn sm" type="button" data-copy="python">${icon('copy')} Copy</button></div><pre class="code">${esc(ex.python)}</pre>
      <div class="acts"><button class="btn pri" value="done">I have copied it</button></div></form>`;
    const field = $('[data-key-field]', dlg);
    field.addEventListener('focus', () => field.select());
    dlg.onclick = e => {
      const b = e.target.closest('[data-copy]');
      if (b) copyText(b.dataset.copy === 'key' ? key : ex[b.dataset.copy], b);
    };
    dlg.onclose = () => { dlg.innerHTML = ''; dlg.classList.remove('wide'); dlg.onclick = dlg.onclose = null; };
    dlg.returnValue = '';
    dlg.showModal();
    field.focus();
  }

  async function click(e) {
    const b = e.target.closest('button');
    if (!b) return;
    try {
      if ('apiNew' in b.dataset) await make();
      else if (b.dataset.apiDrop) {
        if (!await ask({title: `Delete the key “${b.dataset.apiName}”?`, text: 'That program can no longer send batches. Batches it sent keep running.', confirm: 'Delete key', danger: true})) return;
        await api('/api/keys/' + encodeURIComponent(b.dataset.apiDrop), {method: 'DELETE'}); toast('Key deleted', 'ok');
      } else if (b.dataset.apiCancel) {
        if (!await ask({title: `Cancel “${b.dataset.apiName}”?`, text: 'Everything still open is dropped. What is uploaded stays.', confirm: 'Cancel batch', danger: true})) return;
        const r = await api(`/api/apibatches/${encodeURIComponent(b.dataset.apiCancel)}/cancel`, {method: 'POST'});
        toast(`${r.cancelled} file(s) stopped`, 'ok');
      } else return;
      load();
    } catch (err) { toast(err.message, 'bad'); }
  }

  box.addEventListener('click', click);
  load();
  return {load, stop: () => box.removeEventListener('click', click)};
}

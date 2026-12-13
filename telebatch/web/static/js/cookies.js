/* The cookie jar card on the System page. The server only ever answers
   with counts and dates; a pasted jar is cleared from the page right after
   it was read. */
import {$, api, ask, dtf, esc, fullTime, icon, toast} from './core.js';

const MAX = 1024 * 1024;
const STEPS = [
  'Open a <b>private window</b> and sign in to YouTube there (a spare account is safest).',
  'In the same tab open <span class="mono">youtube.com/robots.txt</span>.',
  'Export with the “Get cookies.txt LOCALLY” extension (allow it in private windows).',
  '<b>Close the window. Do not sign out</b>: signing out ends the session.',
];
const day = ts => { try { return dtf({day: 'numeric', month: 'short', year: 'numeric'}).format(new Date(ts * 1000)); } catch (e) { return '–'; } };

/* [chip class, chip text, short word for a stat tile, line] in priority order. */
export function cookieState(c) {
  if (!c || !c.set) return ['', 'not set', 'None', 'YouTube downloads go without cookies; from server IPs YouTube often answers “Sign in to confirm you’re not a bot”.'];
  if (!c.valid) return ['bad', 'unreadable', 'Unreadable', 'Upload the file again.'];
  if (c.rejected_at) return ['bad', 'rejected by YouTube', 'Rejected', `On ${fullTime(c.rejected_at)} YouTube said these cookies are no longer valid: they were changed in the browser or signed out. Export them again as below and upload.`];
  const left = c.days_left;
  const [cls, chip, word] = !c.login ? ['warn', 'no login cookies', 'No login']
    : left !== null && left < 0 ? ['bad', 'expired', 'Expired']
    : left !== null && left < 7 ? ['warn', 'expires soon', 'Expiring'] : ['ok', 'signed in', 'Signed in'];
  const parts = [`${c.total.toLocaleString()} cookie${c.total === 1 ? '' : 's'}`, `${c.youtube} YouTube/Google`, `${c.login} login`];
  if (c.expires_at) parts.push(left < 0 ? `expired on ${day(c.expires_at)}` : `login valid until ${day(c.expires_at)} (${left} day${left === 1 ? '' : 's'})`);
  return [cls, chip, word, parts.join(' · ')];
}

export function toolsLine(t = {}) {
  const missing = !t.ejs || !t.deno;
  return `yt-dlp ${esc(t.yt_dlp || 'missing')} · challenge solver ${t.ejs ? 'yt-dlp-ejs ' + esc(t.ejs) : '<b>missing</b>'} · JS runtime ${t.deno ? 'deno' : '<b>missing</b>'}`
    + (missing ? ' <span class="warnline">— YouTube gives only some formats or none without them</span>' : '');
}

/* Fills `box` (a .tile) and returns {render(state), destroy()}. */
export function mountCookies(box, onChange = () => {}) {
  box.classList.add('jar');
  box.innerHTML = `
    <div class="top"><span class="label">Cookies for yt-dlp</span><span class="gl">${icon('lock')}</span></div>
    <div class="row wrap top-align spaced"><span class="chip" data-chip><span class="dot"></span><span></span></span><p class="sub grow" data-line></p></div>
    <div class="row wrap spaced">
      <button class="btn sm pri" data-up>${icon('upload')} <span>Upload</span></button>
      <button class="btn sm" data-paste>${icon('copy')} Paste</button>
      <button class="btn sm bad" data-rm hidden>${icon('x')} Remove</button>
      <span class="sub">or drop a <span class="mono">cookies.txt</span> here</span>
      <input type="file" accept=".txt,text/plain" data-file hidden>
    </div>
    <details class="howto"><summary>How to export cookies that keep working</summary>
      <ol>${STEPS.map(s => `<li>${s}</li>`).join('')}</ol>
      <p class="sub">Cookies taken from a browser where YouTube stays open are rotated and stop working within minutes. Any site’s jar works; the counts above look at YouTube’s sign-in cookies.</p>
    </details>
    <div class="sub tools" data-tools></div>`;
  const q = sel => $(sel, box);
  let state = null;

  function render(c) {
    if (!c) return;
    state = c;
    const [cls, chip, , line] = cookieState(c);
    const el = q('[data-chip]');
    el.className = 'chip ' + cls;
    el.lastElementChild.textContent = chip;
    q('[data-line]').textContent = line;
    q('[data-up] span').textContent = c.set ? 'Replace' : 'Upload';
    q('[data-rm]').hidden = !c.set;
    q('[data-tools]').innerHTML = toolsLine(c.tools);
  }

  async function save(text) {
    const r = await api('/api/cookies', {method: 'PUT', body: {text}});
    toast('Cookies saved', 'ok');
    render(r); onChange(r);
  }
  async function saveFile(file) {
    if (!file) return;
    if (file.size >= MAX) { toast('That is far too big for a cookie file (1 MB at most).', 'bad'); return; }
    try { await save(await file.text()); } catch (err) { toast(err.message, 'bad'); }
  }

  box.onclick = async e => {
    const b = e.target.closest('button');
    if (!b || !box.contains(b)) return;
    try {
      if ('up' in b.dataset) q('[data-file]').click();
      else if ('paste' in b.dataset) {
        const form = await ask({title: 'Paste cookies', text: 'A Netscape cookies.txt. It is never shown again, only counted.', confirm: 'Save',
          html: '<textarea class="field area" name="jar" rows="9" spellcheck="false" autocomplete="off" autocapitalize="off" aria-label="Cookies" placeholder="# Netscape HTTP Cookie File"></textarea>'});
        const text = form ? form.elements.jar.value : '';
        $('#dialog').innerHTML = '';  // a pasted session must not stay in the page
        if (text.trim()) await save(text);
      } else if ('rm' in b.dataset) {
        if (!await ask({title: 'Remove the cookies?', text: 'yt-dlp downloads then go without them.', confirm: 'Remove', danger: true})) return;
        const r = await api('/api/cookies', {method: 'DELETE'});
        toast('Cookies removed', 'ok');
        render(r); onChange(r);
      }
    } catch (err) { toast(err.message, 'bad'); }
  };
  const input = q('[data-file]');
  input.onchange = async () => { const file = input.files[0]; input.value = ''; await saveFile(file); };
  const over = e => { if ([...(e.dataTransfer?.types || [])].includes('Files')) { e.preventDefault(); box.classList.add('drop'); } };
  const out = e => { if (!box.contains(e.relatedTarget)) box.classList.remove('drop'); };
  const drop = e => { e.preventDefault(); box.classList.remove('drop'); saveFile(e.dataTransfer.files[0]); };
  box.addEventListener('dragover', over);
  box.addEventListener('dragleave', out);
  box.addEventListener('drop', drop);
  return {
    render,
    get state() { return state; },
    destroy() { box.onclick = null; input.onchange = null; box.removeEventListener('dragover', over); box.removeEventListener('dragleave', out); box.removeEventListener('drop', drop); },
  };
}

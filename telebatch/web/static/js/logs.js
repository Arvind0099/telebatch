/* Logs page: the live log (masked by the server); filter, copy, share, clear. */
import {$, $$, SHARING, TZ_LABEL, api, clearDialog, clockTime, copyText, debounce, esc, icon, setNumber, shareDialog, stat, toast} from './core.js';

const KEEP = 2500;

export function mount(page) {
  page.innerHTML = `
  <section class="bento" aria-label="Log">
    <div class="tile feat h1 stat rise"><div class="top"><span class="label">Bot log</span><span class="gl">${icon('queue')}</span></div><div class="big"><span id="nAll">0</span><small>lines</small></div></div>
    ${stat('Errors', 'nErr', 'alert', 'color:var(--bad)')}${stat('Warnings', 'nWarn', 'alert', 'color:var(--warn)')}
    <div class="tile h1 row wrap rise"><a class="btn sm" href="/api/logs/download" download>Download</a><button class="btn sm" id="copy">Copy shown</button><button class="btn sm" id="live" aria-pressed="true">Pause</button>${SHARING ? `<button class="btn sm" id="share">${icon('share')} Share</button>` : ''}<button class="btn sm bad" id="clear">Clear…</button><span class="sub">Times in ${esc(TZ_LABEL)}</span></div>
  </section>
  <div class="bar-row"><input class="field grow" id="q" type="search" placeholder="Filter lines…" aria-label="Filter lines" autocomplete="off">
    ${['DEBUG', 'INFO', 'WARNING', 'ERROR'].map(l => `<button class="chip btnlike ${{INFO: 'info', WARNING: 'warn', ERROR: 'bad'}[l] || ''}" data-l="${l}" aria-pressed="true">${l[0] + l.slice(1).toLowerCase()}</button>`).join('')}</div>
  <div class="tile viewer"><div class="lines" id="lines" tabindex="0" aria-label="Log lines"></div></div>`;
  const el = id => $('#' + id, page), on = new Set(['DEBUG', 'INFO', 'WARNING', 'ERROR', 'CRITICAL']);
  let entries = [], last = 0, live = true, busy = false, timer = 0;
  const passes = (e, q) => on.has(e.level === 'CRITICAL' ? 'ERROR' : e.level) && (!q || (e.msg + ' ' + e.src).toLowerCase().includes(q));
  const line = e => `<div class="ln ${e.level}"><time>${clockTime(e.t)}</time><span class="lvl">${e.level}</span><span class="msg"><span class="src">${esc(e.src)}</span> ${esc(e.msg)}</span></div>`;
  function draw(from = 0) {
    const box = el('lines'), q = el('q').value.trim().toLowerCase();
    const stick = box.scrollHeight - box.scrollTop - box.clientHeight < 60;
    const html = entries.slice(from).filter(e => passes(e, q)).map(line).join('');
    if (from) box.insertAdjacentHTML('beforeend', html); else box.innerHTML = html || '<div class="empty">Nothing to show</div>';
    while (box.children.length > KEEP) box.firstElementChild.remove();
    if (stick || !from) box.scrollTop = box.scrollHeight;
    setNumber(el('nAll'), entries.length);
    setNumber(el('nErr'), entries.filter(e => e.level === 'ERROR' || e.level === 'CRITICAL').length);
    setNumber(el('nWarn'), entries.filter(e => e.level === 'WARNING').length);
  }
  async function load() {
    if (busy) return;
    busy = true;
    try {
      const d = await api('/api/logs?since=' + last);
      if (d.last < last) { entries = []; last = 0; return; }  // the bot restarted
      last = d.last;
      const from = entries.length;
      entries = entries.concat(d.entries);
      if (entries.length > KEEP) { entries = entries.slice(-KEEP); draw(); } else if (d.entries.length || !from) draw(from);
    } catch (e) { /* next tick */ } finally { busy = false; }
  }
  page.onclick = async e => {
    if (e.target.closest('#share')) {
      const levels = [...on].filter(l => l !== 'CRITICAL');
      return shareDialog({kind: 'logs', what: 'the log', params: {q: el('q').value.trim(), levels}});
    }
    if (e.target.closest('#clear')) {
      try {
        if (await clearDialog({what: 'logs', title: 'the log', note: 'The log file on the server is emptied too.'}) === null) return;
        entries = []; draw();  // the numbering goes on: only newer lines come next
      } catch (err) { toast(err.message, 'bad'); }
      return;
    }
    const c = e.target.closest('[data-l]');
    if (c) { const now = c.getAttribute('aria-pressed') !== 'true'; c.setAttribute('aria-pressed', now); now ? on.add(c.dataset.l) : on.delete(c.dataset.l); return draw(); }
    if (e.target.closest('#copy')) return copyText($$('#lines .ln', page).map(l => l.innerText.replace(/\n+/g, ' ')).join('\n'), e.target.closest('#copy'));
    const b = e.target.closest('#live');
    if (b) { live = !live; b.textContent = live ? 'Pause' : 'Go on'; b.setAttribute('aria-pressed', live); if (live) load(); }
  };
  el('q').oninput = debounce(() => draw(), 150);
  timer = setInterval(() => { if (live && !document.hidden) load(); }, 2500);
  load();
  return () => { clearInterval(timer); page.onclick = null; };
}

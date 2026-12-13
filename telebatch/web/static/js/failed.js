import {$, TZ_LABEL, api, ask, copyText, debounce, esc, fullTime, httpLink, icon, latest, setNumber, toast, when} from './core.js';

const PAGE = 25;

export function mount(page) {
  page.innerHTML = `
  <section class="bento" aria-label="Failures">
    <div class="tile feat col between rise"><div><div class="top"><span class="label">Failed files</span><span class="gl bad">${icon('alert')}</span></div>
      <div class="big"><span id="nAll">0</span><small><span id="nOpen">0</span> not retried</small></div><div class="sub" id="last">&nbsp;</div></div>
      <div class="row wrap"><button class="btn sm bad" id="clear">Clear log</button></div></div>
    <div class="tile w4 col rise"><div class="label">Why files fail · tap one to filter</div><div id="reasons" class="reasons grow"></div></div>
  </section>
  <div class="bar-row"><input class="field grow" id="q" type="search" placeholder="Search title, batch or link…" aria-label="Search failures" autocomplete="off">
    <label class="check"><input type="checkbox" id="openOnly"> Not retried only</label><span class="chip bad btnlike" id="active" hidden></span>
    <button class="btn sm pri" id="retryPage">Retry this page</button><span class="sub" id="range"></span><button class="btn sm" id="prev">← Prev</button><button class="btn sm" id="next">Next →</button></div>
  <div id="list"></div>`;
  const st = {q: '', reason: '', open: false, offset: 0, rows: []};
  const el = id => $('#' + id, page);

  const card = f => `<details class="tile fx" data-id="${esc(f.id)}"><summary><time>${when(f.ts)}</time><span class="chip ${f.resolved ? '' : 'bad'} why clip" title="${esc(f.reason)}">${esc(f.reason || 'failed')}</span>
      <span class="grow"><b class="clip block" title="${esc(f.title)}">${esc(f.title)}</b><span class="sub clip block">${esc(f.batch_name)}</span></span><span class="chip">${f.resolved ? 'retried' : esc(f.stage)}</span><span class="chev" aria-hidden="true">⌄</span></summary>
    <div class="body"><div class="kv"><div class="row between"><span class="label">Link</span><span class="row">${httpLink(f.url) ? `<a class="btn sm" href="${esc(f.url)}" target="_blank" rel="noopener">Open</a>` : ''}<button class="btn sm" data-copy="url">Copy</button></span></div><pre class="code" data-f="url">${esc(f.url)}</pre></div>
      ${f.command ? `<div class="kv"><div class="row between"><span class="label">Command · secrets hidden</span><button class="btn sm" data-copy="command">Copy</button></div><pre class="code" data-f="command">${esc(f.command)}</pre></div>` : ''}
      ${f.detail ? `<div class="kv"><div class="row between"><span class="label">Output</span><button class="btn sm" data-copy="detail">Copy</button></div><pre class="code" data-f="detail">${esc(f.detail)}</pre></div>` : ''}
      <div class="row wrap"><button class="btn sm pri" data-retry ${f.resolved ? 'disabled' : ''}>Retry</button><button class="btn sm" data-report>Copy full report</button></div></div></details>`;

  const load = latest(async signal => {
    el('prev').disabled = el('next').disabled = true;
    const d = await api(`/api/failures?q=${encodeURIComponent(st.q)}&reason=${encodeURIComponent(st.reason)}&open=${st.open ? 1 : 0}&offset=${st.offset}&limit=${PAGE}`, {signal});
    st.rows = d.failures;
    setNumber(el('nAll'), d.summary.total); el('nOpen').textContent = d.summary.unresolved.toLocaleString();
    el('last').textContent = d.summary.last ? `Last one ${when(d.summary.last)} ${TZ_LABEL}`.trim() : 'Nothing has failed.';
    const max = Math.max(1, ...d.summary.reasons.map(r => r.count));
    el('reasons').innerHTML = d.summary.reasons.map(r => `<button class="rz" data-reason="${esc(r.reason)}" aria-pressed="${r.reason === st.reason}"><span class="nm clip" title="${esc(r.reason)}">${esc(r.reason)}</span><span class="n">${r.count.toLocaleString()}</span><span class="bar"><i style="width:${r.count / max * 100}%"></i></span></button>`).join('') || '<div class="sub">No failures recorded.</div>';
    el('active').hidden = !st.reason; el('active').textContent = st.reason + '  ✕';
    el('retryPage').disabled = !d.failures.some(f => !f.resolved);
    el('range').textContent = d.total ? `${st.offset + 1}–${st.offset + d.failures.length} of ${d.total.toLocaleString()}` : '';
    el('prev').disabled = st.offset <= 0; el('next').disabled = st.offset + PAGE >= d.total;
    el('list').innerHTML = d.failures.map(card).join('') || `<div class="tile empty"><b>${st.q || st.reason || st.open ? 'No failure matches' : 'No failures'}</b>${st.q || st.reason || st.open ? 'Clear the filters.' : 'Every file so far went through.'}</div>`;
  });

  const report = f => [`${f.title}`, `Batch:   ${f.batch_name}`, `When:    ${fullTime(f.ts)}`, `Stage:   ${f.stage}`, `Reason:  ${f.reason}`, '', 'Link:', f.url,
    ...(f.command ? ['', 'Command:', f.command] : []), ...(f.detail ? ['', 'Output:', f.detail] : [])].join('\n');
  const retry = async ids => { const r = await api('/api/failures/retry', {method: 'POST', body: {ids}}); toast(`${r.queued} file(s) queued`, 'ok'); load(); };

  page.onclick = async e => {
    const t = e.target, fx = t.closest('.fx'), row = fx && st.rows.find(f => f.id === fx.dataset.id);
    try {
      const cp = t.closest('[data-copy]'); if (cp) return copyText($(`[data-f="${cp.dataset.copy}"]`, fx).textContent, cp);
      if (t.closest('[data-report]')) return copyText(report(row), t.closest('button'));
      if (t.closest('[data-retry]')) return await retry([row.id]);
      if (t.closest('#retryPage')) return await retry(st.rows.filter(f => !f.resolved).map(f => f.id));
      const rz = t.closest('[data-reason]'); if (rz) { st.reason = st.reason === rz.dataset.reason ? '' : rz.dataset.reason; st.offset = 0; return load(); }
      if (t.closest('#active')) { st.reason = ''; st.offset = 0; return load(); }
      if (t.closest('#prev')) { st.offset = Math.max(0, st.offset - PAGE); return load(); }
      if (t.closest('#next')) { st.offset += PAGE; return load(); }
      if (t.closest('#clear') && await ask({title: 'Clear the failure log?', text: 'Files that were not retried can no longer be retried from here or with /retry.', confirm: 'Clear log', danger: true})) {
        await api('/api/failures', {method: 'DELETE'}); toast('Cleared', 'ok'); st.offset = 0; st.reason = ''; load();
      }
    } catch (err) { toast(err.message, 'bad'); }
  };
  el('q').oninput = debounce(e => { st.q = e.target.value.trim(); st.offset = 0; load(); });
  el('openOnly').onchange = e => { st.open = e.target.checked; st.offset = 0; load(); };
  load();
  return () => { page.onclick = null; };
}

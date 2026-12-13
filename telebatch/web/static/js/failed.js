/* Failed page: every failure with its reason, grouped by kind, failures per day; retry, share, clear. */
import {columns, hbars, legend, segbar} from './charts.js';
import {$, SHARING, TZ_LABEL, api, clearDialog, copyText, debounce, dtf, esc, fullTime, httpLink, icon, latest, setNumber, shareDialog, toast, when} from './core.js';

const PAGE = 25;
const STAGE_NAME = {download: 'Download', process: 'Processing', upload: 'Upload', resume: 'After a restart', '': 'Download'};
const dayLabel = start => dtf({day: 'numeric', month: 'short'}).format(new Date(start * 1000));
const weekday = start => dtf({weekday: 'short', day: 'numeric', month: 'short'}).format(new Date(start * 1000));

export function mount(page) {
  page.innerHTML = `
  <section class="bento" aria-label="Failures">
    <div class="tile feat col between rise"><div><div class="top"><span class="label">Failed files</span><span class="gl bad">${icon('alert')}</span></div>
      <div class="big"><span id="nAll">0</span><small><span id="nOpen">0</span> not retried</small></div><div class="sub" id="last">&nbsp;</div>
      <div class="counts"><div><span class="label">Today</span><b id="nToday">0</b></div><div><span class="label">Yesterday</span><b id="nYday">0</b></div><div><span class="label">Batches</span><b id="nBatches">0</b></div></div></div>
      <div class="row wrap spaced">${SHARING ? `<button class="btn sm" id="share">${icon('share')} Share</button>` : ''}<button class="btn sm bad" id="clear">${icon('trash')} Clear…</button></div></div>
    <div class="tile w4 col rise"><div class="top"><span class="label">Error types · tap one to filter</span><span class="sub" id="kindSum"></span></div>
      <div class="grow col vmid"><div class="segbar tall" id="kinds"></div><div id="kindKey"></div></div></div>
    <div class="tile w4 col rise"><div class="top"><span class="label">Failures per day</span><span class="sub" id="dayZone"></span></div><div id="days"></div></div>
    <div class="tile col rise"><div class="label">Batches with the most</div><div id="batches"></div></div>
    <div class="tile w4 col rise"><div class="label">Why files fail · tap one to filter</div><div id="reasons"></div></div>
    <div class="tile col rise"><div class="label">At which step</div><div id="stages"></div></div>
  </section>
  <div class="bar-row"><input class="field grow" id="q" type="search" placeholder="Search title, batch or link…" aria-label="Search failures" autocomplete="off">
    <label class="check"><input type="checkbox" id="openOnly"> Not retried only</label><button class="chip bad btnlike" id="active" hidden></button>
    <button class="btn sm pri" id="retryPage">Retry this page</button><span class="sub" id="range"></span><button class="btn sm" id="prev">← Prev</button><button class="btn sm" id="next">Next →</button></div>
  <div id="list"></div>`;
  const st = {q: '', reason: '', kind: '', open: false, offset: 0, rows: [], kinds: {}};
  const el = id => $('#' + id, page);
  const kindOf = k => st.kinds[k] || {label: k || 'Other', colour: 0};

  const card = f => `<details class="tile fx" data-id="${esc(f.id)}"><summary><time>${when(f.ts)}</time><span class="schip why clip" data-k="${kindOf(f.kind).colour}" title="${esc(kindOf(f.kind).label)}: ${esc(f.reason)}">${esc(f.reason || 'failed')}</span>
      <span class="grow"><b class="clip block" title="${esc(f.title)}">${esc(f.title)}</b><span class="sub clip block">${esc(f.batch_name)}</span></span><span class="chip">${f.resolved ? 'retried' : esc(STAGE_NAME[f.stage] || f.stage)}</span><span class="chev" aria-hidden="true">⌄</span></summary>
    <div class="body"><div class="kv"><div class="row between"><span class="label">Link</span><span class="row">${httpLink(f.url) ? `<a class="btn sm" href="${esc(f.url)}" target="_blank" rel="noopener noreferrer">Open</a>` : ''}<button class="btn sm" data-copy="url">Copy</button></span></div><pre class="code" data-f="url">${esc(f.url)}</pre></div>
      ${f.command ? `<div class="kv"><div class="row between"><span class="label">Command · secrets hidden</span><button class="btn sm" data-copy="command">Copy</button></div><pre class="code" data-f="command">${esc(f.command)}</pre></div>` : ''}
      ${f.detail ? `<div class="kv"><div class="row between"><span class="label">Output</span><button class="btn sm" data-copy="detail">Copy</button></div><pre class="code" data-f="detail">${esc(f.detail)}</pre></div>` : ''}
      <div class="row wrap"><button class="btn sm pri" data-retry ${f.resolved ? 'disabled' : ''}>Retry</button><button class="btn sm" data-report>Copy full report</button>${SHARING ? `<button class="btn sm" data-share>${icon('share')} Share</button>` : ''}</div></div></details>`;

  function charts(s) {
    st.kinds = Object.fromEntries(s.kinds.map(k => [k.kind, k]));
    const kinds = s.kinds.map(k => ({key: k.kind, label: k.label, k: k.colour, value: k.count}));
    segbar(el('kinds'), kinds, {labels: true, name: 'Error types'});
    legend(el('kindKey'), kinds.filter(k => k.value || k.key === st.kind), {onpick: kind => { st.kind = kind; st.offset = 0; load(); }, picked: st.kind});
    el('kindSum').textContent = s.total ? `${s.total.toLocaleString()} in all` : '';
    columns(el('days'), s.days.map(d => ({label: dayLabel(d.start), tip: weekday(d.start), value: d.count})), {tone: 'bad', unit: 'failed'});
    el('dayZone').textContent = TZ_LABEL ? `days in ${TZ_LABEL}` : '';
    const n = s.days.length;
    el('nToday').textContent = n ? s.days[n - 1].count.toLocaleString() : '0';
    el('nYday').textContent = n > 1 ? s.days[n - 2].count.toLocaleString() : '0';
    el('nBatches').textContent = (s.batch_count || 0).toLocaleString();
    hbars(el('batches'), s.batches.slice(0, 6).map(b => ({key: b.batch, label: b.batch || '(no batch)', value: b.count, k: 0})),
      {onpick: name => { st.q = name; el('q').value = name; st.offset = 0; load(); }, picked: st.q, empty: 'No failures recorded.'});
    hbars(el('reasons'), s.reasons.slice(0, 8).map(r => ({key: r.reason, label: r.reason, value: r.count, k: kindOf(r.kind).colour})),
      {onpick: reason => { st.reason = reason; st.offset = 0; load(); }, picked: st.reason, empty: 'No failures recorded.'});
    hbars(el('stages'), Object.entries(s.stages).sort((a, b) => b[1] - a[1]).map(([k, v]) => ({key: k, label: STAGE_NAME[k] || k, value: v, stage: k === 'upload' ? 'uploading' : k === 'resume' ? 'retrying' : k === 'process' ? 'processing' : 'downloading'})),
      {empty: 'Nothing yet.'});
  }

  const load = latest(async signal => {
    el('prev').disabled = el('next').disabled = true;
    const d = await api(`/api/failures?q=${encodeURIComponent(st.q)}&reason=${encodeURIComponent(st.reason)}&kind=${encodeURIComponent(st.kind)}&open=${st.open ? 1 : 0}&offset=${st.offset}&limit=${PAGE}`, {signal});
    st.rows = d.failures;
    const s = d.summary;
    setNumber(el('nAll'), s.total); el('nOpen').textContent = s.unresolved.toLocaleString();
    el('last').textContent = s.last ? `Last one ${when(s.last)} ${TZ_LABEL}`.trim() : 'Nothing has failed.';
    charts(s);
    const filters = [st.kind && kindOf(st.kind).label, st.reason].filter(Boolean);
    el('active').hidden = !filters.length; el('active').textContent = filters.join(' · ') + '  ✕';
    el('active').title = 'Clear the type and reason filters';
    el('retryPage').disabled = !d.failures.some(f => !f.resolved);
    el('range').textContent = d.total ? `${st.offset + 1}–${st.offset + d.failures.length} of ${d.total.toLocaleString()}` : '';
    el('prev').disabled = st.offset <= 0; el('next').disabled = st.offset + PAGE >= d.total;
    const filtered = st.q || st.reason || st.kind || st.open;
    el('list').innerHTML = d.failures.map(card).join('') || `<div class="tile empty"><b>${filtered ? 'No failure matches' : 'No failures'}</b>${filtered ? 'Clear the filters.' : 'Every file so far went through.'}</div>`;
  });

  const report = f => [`${f.title}`, `Batch:   ${f.batch_name}`, `When:    ${fullTime(f.ts)}`, `Stage:   ${f.stage}`, `Kind:    ${kindOf(f.kind).label}`, `Reason:  ${f.reason}`, '', 'Link:', f.url,
    ...(f.command ? ['', 'Command:', f.command] : []), ...(f.detail ? ['', 'Output:', f.detail] : [])].join('\n');
  const retry = async ids => { const r = await api('/api/failures/retry', {method: 'POST', body: {ids}}); toast(`${r.queued} file(s) queued`, 'ok'); load(); };

  page.onclick = async e => {
    const t = e.target, fx = t.closest('.fx'), row = fx && st.rows.find(f => f.id === fx.dataset.id);
    try {
      const cp = t.closest('[data-copy]'); if (cp) return copyText($(`[data-f="${cp.dataset.copy}"]`, fx).textContent, cp);
      if (t.closest('[data-report]')) return copyText(report(row), t.closest('button'));
      if (t.closest('[data-retry]')) return await retry([row.id]);
      if (t.closest('[data-share]')) return shareDialog({kind: 'failure', params: {id: row.id}, what: `“${row.title}”`, links: true});
      if (t.closest('#retryPage')) return await retry(st.rows.filter(f => !f.resolved).map(f => f.id));
      if (t.closest('#active')) { st.reason = ''; st.kind = ''; st.offset = 0; return load(); }
      if (t.closest('#prev')) { st.offset = Math.max(0, st.offset - PAGE); return load(); }
      if (t.closest('#next')) { st.offset += PAGE; return load(); }
      if (t.closest('#share')) return shareDialog({kind: 'failures', what: st.kind || st.reason || st.q || st.open ? 'these failures' : 'the failure log', links: true,
        params: {q: st.q, reason: st.reason, kind: st.kind, open: st.open}});
      if (t.closest('#clear') && await clearDialog({what: 'failures', title: 'the failure log', note: 'Files that were not retried can then no longer be retried, from here or with /retry.'}) !== null) {
        st.offset = 0; st.reason = ''; st.kind = ''; load();
      }
    } catch (err) { toast(err.message, 'bad'); }
  };
  el('q').oninput = debounce(e => { st.q = e.target.value.trim(); st.offset = 0; load(); });
  el('openOnly').onchange = e => { st.open = e.target.checked; st.offset = 0; load(); };
  load();
  return () => { page.onclick = null; };
}

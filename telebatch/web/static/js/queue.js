/* Queue page: running batches live, + New batch, time left, the Remaining list, charts, restart countdown. */
import {legend, lineChart, segbar, sparkline} from './charts.js';
import {$, SHARING, STAGES, STAGE_LABEL, TZ_LABEL, api, ask, clearDialog, clockTime, debounce, dtf, esc, fmtLeft, icon, setNumber, shareDialog, size, span, stageOf, syncList, toast, when} from './core.js';

const CIRCLE = 339.3;
const TICK = 4000, SAMPLES = 90;  // the network and disk charts: one sample every 4 s, the last 6 minutes
const OUTCOMES = [['uploaded', 'Uploaded', 'ok'], ['existing', 'Known', 'info'], ['failed', 'Failed', 'bad'], ['cancelled', 'Cancelled', 'warn']];
const rate = v => `${size(v)}/s`;
const hhmmss = t => dtf({hour: '2-digit', minute: '2-digit', second: '2-digit'}).format(new Date(t * 1000));

/* "continues after the restart" when a run would outlast the next platform restart. */
function restartNote(restart, eta) {
  if (!restart || !eta) return '';
  if (Date.now() / 1000 + eta < restart.earliest) return '';
  return restart.resumes ? ' · continues after the platform restart' : ' · a platform restart comes first: /resume after it';
}

const REMAINING = 50;  // files per page in the Remaining drawer
const qualityName = q => q === 'best' ? 'Best' : q === 'audio' ? 'Audio only' : /^\d+$/.test(q || '') ? q + 'p' : String(q || '');
// '12 left (10 videos · 2 documents) · about 6h 20m'; '' once nothing is open
const leftLine = (left, eta, rough) => {
  if (!left || !left.total) return '';
  const kinds = [left.heavy && plural(left.heavy, 'video'), left.light && plural(left.light, 'document')].filter(Boolean);
  const time = eta === null || eta === undefined ? 'estimating the time…' : `${rough ? 'roughly' : 'about'} ${fmtLeft(eta)}`;
  return `${left.total.toLocaleString()} left` + (kinds.length ? ` (${kinds.join(' · ')})` : '') + ` · ${time}`;
};

export function mount(page) {
  page.innerHTML = `
  <section class="bento" aria-label="Overview">
    <div class="tile feat rise"><div class="ringbox">
      <svg class="ring" viewBox="0 0 120 120" role="img" aria-label="Overall progress"><circle class="track" cx="60" cy="60" r="54"/><circle class="val" id="ring" cx="60" cy="60" r="54"/></svg>
      <div class="grow"><div class="label">Overall progress</div><div class="big grad"><span id="pct">0</span><small>%</small></div>
        <div class="sub" id="pctSub">Connecting…</div>
        <div class="row wrap chips"><span class="chip ok"><span class="dot"></span><span id="nUp">0</span> uploaded</span><span class="chip info"><span id="nEx">0</span> known</span><span class="chip bad"><span id="nFl">0</span> failed</span></div>
      </div></div></div>
    <div class="tile col rise"><div class="top"><span class="label">Memory · bot and downloads</span><span class="gl">${icon('memory')}</span></div>
      <div class="big"><span id="mem">0</span><small>MB</small></div><div class="sub" id="memSub">&nbsp;</div>
      <svg class="spark" id="spark" viewBox="0 0 100 40" preserveAspectRatio="none" role="img" aria-label="Memory over the last minutes"><path class="area"/><path class="line"/></svg></div>
    ${['heavy:Videos:video', 'light:Documents:doc', 'upload:Uploads:upload'].map(s => { const [k, label, ic] = s.split(':'); return `
    <div class="tile w1 h1 stat rise"><div class="top"><span class="label">${label}</span><span class="gl">${icon(ic)}</span></div>
      <div><div class="big"><span id="${k}B">0</span><small>/ <span id="${k}L">0</span></small></div><div class="slots" id="${k}S"></div></div></div>`; }).join('')}
    <div class="tile w1 h1 stat rise"><div class="top"><span class="label">Waiting</span><span class="gl">${icon('queue')}</span></div><div class="big" id="waiting">0</div></div>
    <div class="tile w4 col rise"><div class="top"><span class="label">Pipeline now</span><span class="sub" id="pipeSum">&nbsp;</span></div>
      <div class="grow col vmid"><div class="segbar tall" id="pipe"></div><div id="pipeKey"></div></div><div class="sub" id="restart" hidden></div></div>
    <div class="tile col rise"><div class="top"><span class="label">Network</span><span class="gl">${icon('net')}</span></div>
      <div class="duo"><div><span class="key line" data-stage="downloading">Download</span><b id="down">–</b></div><div><span class="key line" data-stage="uploading">Upload</span><b id="upl">–</b></div></div>
      <div id="net"></div></div>
    <div class="tile h1 stat rise"><div class="top"><span class="label">Time left</span><span class="gl">${icon('clock')}</span></div>
      <div><div class="big" id="left">–</div><div class="sub clip" id="leftSub">&nbsp;</div></div></div>
    <div class="tile h1 disk rise"><div class="col between"><div class="top"><span class="label">Work folder</span><span class="gl">${icon('disk')}</span></div>
      <div class="big mid"><span id="work">0</span><small>MB · <span id="workFiles">0</span> files</small></div><div class="sub" id="machine">&nbsp;</div></div>
      <svg class="spark" id="workSpark" viewBox="0 0 100 40" preserveAspectRatio="none" role="img" aria-label="Work folder size over the last minutes"><path class="area"/><path class="line"/></svg></div>
    <div class="tile h1 strip rise"><div><span class="label">Uptime</span><b id="up">–</b></div>
      <div><span class="label">CPU</span><b id="cpu">–</b></div><div><span class="label">Processes</span><b id="procs">–</b></div><span class="grow"></span>
      <span class="sub"><span class="dot" id="live"></span> <span id="stamp">Connecting…</span></span></div>
  </section>
  <div id="holds"></div>
  <div class="head"><h2>Batches</h2><div class="row wrap">${SHARING ? `<button class="btn sm" id="share">${icon('share')} Share</button>` : ''}<button class="btn sm" id="clear">${icon('trash')} Clear…</button><button class="btn pri" id="add">${icon('plus')} New batch</button></div></div>
  <div id="runs"></div>
  <div id="doneBox" hidden><div class="head"><h2>Just finished</h2></div><div class="tile list" id="done"></div></div>
  <div class="shade" id="rShade"></div>
  <aside class="drawer remaining" id="rDrawer" aria-label="Remaining files" aria-hidden="true">
    <div class="dhead"><div class="row top-align"><div class="grow"><div class="label">Remaining</div><h2 id="rName"></h2><div class="sub" id="rCounts">&nbsp;</div></div>
      <button class="btn ico" id="rClose" aria-label="Close">${icon('x')}</button></div></div>
    <div class="dtools"><div class="row wrap"><input class="field grow slim" id="rq" type="search" placeholder="Search by number or title…" aria-label="Search the remaining files" autocomplete="off">
      <div class="seg3 lanes" id="rLane" role="group" aria-label="Show"><button data-lane="" aria-pressed="true">All</button><button data-lane="heavy" aria-pressed="false">Videos</button><button data-lane="light" aria-pressed="false">Documents</button></div></div></div>
    <div class="dlist" id="rList"></div>
    <div class="dfoot"><span class="grow sub" id="rRange"></span><button class="btn sm" id="rPrev" disabled>← Prev</button><button class="btn sm" id="rNext" disabled>Next →</button></div>
  </aside>`;

  const memory = [], samples = [], work = [];
  const runsBox = $('#runs', page);
  let last = null;

  function slots(el, busy, limit) {
    if (el.children.length !== Math.min(limit, 12)) el.innerHTML = '<i></i>'.repeat(Math.min(limit, 12));
    [...el.children].forEach((d, i) => d.classList.toggle('on', i < busy));
  }
  /* The network and disk charts sample the latest picture at a steady pace
     (the stream only speaks when something changed). Paused while hidden. */
  function sample() {
    if (document.hidden || !last) return;
    let down = 0, up = 0;
    for (const r of last.runs) for (const j of r.jobs) {
      if (j.state === 'downloading') down += j.speed || 0; else if (j.state === 'uploading') up += j.speed || 0;
    }
    samples.push({t: Date.now() / 1000, down, up});
    if (samples.length > SAMPLES) samples.shift();
    $('#down', page).textContent = rate(down); $('#upl', page).textContent = rate(up);
    lineChart($('#net', page), {times: samples.map(x => x.t), fmt: rate, label: hhmmss, series: [
      {key: 'down', label: 'Download', stage: 'downloading', values: samples.map(x => x.down)},
      {key: 'up', label: 'Upload', stage: 'uploading', values: samples.map(x => x.up)}]});
    work.push(last.system.work_mb || 0); if (work.length > SAMPLES) work.shift();
    sparkline($('#workSpark', page), work);
  }
  const ticker = setInterval(sample, TICK);

  const newJob = () => {
    const el = document.createElement('div');
    el.className = 'jrow';
    el.innerHTML = `<span class="idx"></span><div class="grow"><div class="name clip"></div><div class="sub clip meta"></div><div class="bar"><i></i></div></div>
      <span class="schip st"><span></span></span><button class="btn ico bad" data-cancel-job title="Cancel this file" aria-label="Cancel this file">${icon('x')}</button>`;
    return el;
  };
  const fillJob = (el, j) => {
    const stage = stageOf(j);
    el.className = 'jrow ' + j.state;
    el.dataset.id = j.id;
    el.dataset.stage = stage;
    $('.idx', el).textContent = j.position;
    const name = $('.name', el); name.textContent = j.title; name.title = j.url;
    const active = j.state === 'downloading' || j.state === 'uploading';
    $('.meta', el).textContent = j.state === 'processing' ? j.phase || 'Processing' : active ? [j.phase, j.percent ? j.percent + '%' : '', j.total ? `${size(j.done)} of ${size(j.total)}` : j.done ? size(j.done) : '',
      j.speed ? size(j.speed) + '/s' : '', j.eta ? span(j.eta) + ' left' : ''].filter(Boolean).join(' · ') : (j.state === 'queued' && j.phase) || (j.lane === 'light' ? 'Document' : 'Media');
    $('.bar>i', el).style.width = (active ? j.percent : j.state === 'ready' || j.state === 'processing' ? 100 : 0) + '%';
    const st = $('.st', el);
    st.dataset.stage = stage;
    st.classList.toggle('live', active && stage !== 'processing' && !!j.speed);  // only while bytes move
    st.firstElementChild.textContent = STAGE_LABEL[stage];
  };
  const newRun = () => {
    const el = document.createElement('section');
    el.className = 'tile panel';
    el.innerHTML = `<div class="row wrap"><span class="ava"></span><div class="grow"><b class="what clip"></b><div class="sub who"></div></div>
      <div class="row wrap chips"></div>${SHARING ? `<button class="btn sm ico" data-share-run title="Share this batch's progress" aria-label="Share this batch's progress">${icon('share')}</button>` : ''}<button class="btn sm" data-remaining aria-haspopup="dialog">Remaining</button><button class="btn sm bad" data-cancel-run>Cancel</button></div>
      <div class="done"></div><div class="sub prog"></div><div class="sub left"></div><div class="jobs"></div><div class="sub more" hidden></div>`;
    return el;
  };
  const fillRun = (el, r) => {
    const c = r.counts, n = k => c[k] || 0, total = r.total || 1;
    el.dataset.id = r.id;
    $('.ava', el).textContent = (r.name.match(/[\p{L}\p{N}]/u) || ['#'])[0].toUpperCase();
    $('.what', el).textContent = r.name;
    $('.who', el).textContent = [r.user || `user ${r.user_id}`, 'started ' + when(r.started)].join(' · ');
    const stages = {};
    for (const j of r.jobs) if (j.state !== 'queued') { const s = stageOf(j); stages[s] = (stages[s] || 0) + 1; }
    if (r.waiting) stages.queued = r.waiting;
    $('.chips', el).innerHTML = (r.via === 'api' ? '<span class="chip a2" title="Sent by a program through the API">API</span>' : '')
      + STAGES.filter(s => stages[s]).map(s => `<span class="schip" data-stage="${s}">${stages[s].toLocaleString()} ${esc(STAGE_LABEL[s].toLowerCase())}</span>`).join('')
      + (n('failed') ? `<span class="chip bad">${n('failed')} failed</span>` : '');
    segbar($('.done', el), OUTCOMES.map(([k, label, tone]) => ({key: k, label, tone, value: n(k)})), {total, name: 'Done'});
    $('.prog', el).textContent = `${r.settled.toLocaleString()} of ${r.total.toLocaleString()} done · ${n('uploaded')} uploaded, ${n('existing')} known`;
    const left = leftLine(r.left, r.eta, r.eta_rough);
    $('.left', el).textContent = left && left + restartNote(last && last.system.restart, r.eta);
    syncList($('.jobs', el), r.jobs, j => j.id, newJob, fillJob);
    const more = $('.more', el); more.hidden = !r.hidden;
    more.textContent = `+ ${r.hidden.toLocaleString()} more waiting`;
  };

  function pipeline(d) {
    const count = Object.fromEntries(STAGES.map(s => [s, 0]));
    for (const r of d.runs) {
      count.queued += r.waiting;
      for (const j of r.jobs) if (j.state !== 'queued') count[stageOf(j)]++;
    }
    const parts = STAGES.map(s => ({key: s, label: STAGE_LABEL[s], stage: s, value: count[s]}));
    const open = parts.reduce((n, p) => n + p.value, 0);
    segbar($('#pipe', page), parts, {labels: true, name: 'Pipeline now'});
    legend($('#pipeKey', page), parts);
    $('#pipeSum', page).textContent = open ? `${open.toLocaleString()} open file${open === 1 ? '' : 's'}` : 'Nothing open';
    const rs = d.system.restart, note = $('#restart', page);
    note.hidden = !rs;
    if (rs) {
      const now = Date.now() / 1000, a = rs.earliest - now, b = rs.latest - now;
      note.textContent = `Next platform restart (${rs.dyno}): ${b <= 0 ? 'overdue' : a > 0 ? `in ${span(a)} to ${span(b)}` : `any time now, at the latest in ${span(b)}`}`
        + (rs.resumes ? '. Batches continue after it by themselves.' : '. Then /resume.');
    }
  }

  function render(d) {
    last = d;
    const sum = k => d.runs.reduce((n, r) => n + (r.counts[k] || 0), 0);
    const total = d.runs.reduce((n, r) => n + r.total, 0), settled = d.runs.reduce((n, r) => n + r.settled, 0);
    const pct = total ? Math.round(settled / total * 100) : 0;
    setNumber($('#pct', page), pct);
    $('#ring', page).style.strokeDashoffset = CIRCLE * (1 - pct / 100);
    $('#pctSub', page).textContent = total ? `${settled.toLocaleString()} of ${total.toLocaleString()} files` : 'Nothing running';
    setNumber($('#nUp', page), sum('uploaded')); setNumber($('#nEx', page), sum('existing')); setNumber($('#nFl', page), sum('failed'));
    setNumber($('#waiting', page), d.runs.reduce((n, r) => n + r.waiting, 0));
    timeLeft(d.estimate);
    for (const [k, s] of Object.entries(d.slots)) {
      if (!$(`#${k}B`, page)) continue;  // a kind without a tile (process: shown on the files)
      $(`#${k}B`, page).textContent = s.busy; $(`#${k}L`, page).textContent = s.limit; slots($(`#${k}S`, page), s.busy, s.limit);
    }
    const s = d.system;
    setNumber($('#mem', page), s.memory_mb);
    $('#memSub', page).textContent = s.memory_limit_mb ? `${Math.round(s.memory_mb / s.memory_limit_mb * 100)}% of ${s.memory_limit_mb} MB` : 'all processes together';
    memory.push(s.memory_mb); if (memory.length > 120) memory.shift();
    sparkline($('#spark', page), memory);
    pipeline(d);
    setNumber($('#work', page), Math.round(s.work_mb || 0)); $('#workFiles', page).textContent = (s.work_files || 0).toLocaleString();
    $('#machine', page).textContent = `Machine: ${s.disk_free_gb} GB free` + (s.disk_used_pct ? ` · ${s.disk_used_pct}% used` : '');
    if (!samples.length) sample();
    $('#up', page).textContent = span(s.uptime);
    $('#cpu', page).textContent = Math.round(s.cpu) + '%'; $('#procs', page).textContent = s.processes;
    holds(d.holds || []);
    if (!d.runs.length) {
      if (!$('.empty', runsBox)) runsBox.innerHTML = `<div class="tile panel empty"><b>All quiet</b>Send a batch file to the bot, or add links here.</div>`;
    } else {
      const e = $('.empty', runsBox); if (e) e.remove();
      syncList(runsBox, d.runs, r => r.id, newRun, fillRun);
    }
    $('#doneBox', page).hidden = !d.finished.length;
    syncList($('#done', page), d.finished, r => r.id, () => { const el = document.createElement('a'); el.className = 'lrow'; return el; }, (el, r) => {
      el.href = '/library?batch=' + r.batch_id;
      el.innerHTML = `<span class="grow clip"><b>${esc(r.name)}</b></span>` + [['uploaded', 'ok'], ['existing', 'info'], ['failed', 'bad'], ['cancelled', 'warn']]
        .filter(([k]) => r.counts[k]).map(([k, cls]) => `<span class="chip ${cls}">${r.counts[k]} ${k === 'existing' ? 'known' : k}</span>`).join('') + `<span class="sub">${when(r.finished)}</span>`;
    });
  }

  /* A site that refuses this server: its links wait, nothing fails. */
  function holds(list) {
    const box = $('#holds', page);
    const html = list.map(h => {
      const mins = Math.max(1, Math.round(h.left / 60));
      return `<div class="tile banner"><span class="gl warn">${icon('alert')}</span><div class="grow"><b>${esc(h.site)} refuses this server</b>
        <div class="sub">${h.held.toLocaleString()} link(s) wait, ${mins} min left${h.streak > 1 ? ` (wait ${h.streak} in a row)` : ''}. Nothing is marked failed; the other links go on. A restart usually gets the server another IP address.</div></div></div>`;
    }).join('');
    if (box.innerHTML !== html) box.innerHTML = html;
  }

  /* Time left over everything running: the batches share the slots. */
  function timeLeft(est) {
    const left = (est && est.left) || {total: 0, heavy: 0, light: 0};
    const big = $('#left', page), sub = $('#leftSub', page);
    if (!left.total) {
      big.textContent = '–'; big.classList.remove('soft');
      sub.textContent = 'Nothing running'; sub.title = '';
      return;
    }
    big.textContent = est.eta === null ? fmtLeft(null) : (est.rough ? '≈ ' : '') + fmtLeft(est.eta);
    big.classList.toggle('soft', est.eta === null);
    const text = [plural(left.total, 'file') + ' left', left.heavy && plural(left.heavy, 'video'), left.light && plural(left.light, 'document')].filter(Boolean).join(' · ')
      + (est.eta === null ? ' · known after about a minute of progress' : est.rough ? ' · early estimate' : '')
      + restartNote(last && last.system.restart, est.eta);
    sub.textContent = text; sub.title = text;
  }

  /* The Remaining drawer: every open file of one batch, 50 at a time. The
     live status lists only the first waiting ones. */
  const R = {id: null, q: '', lane: '', offset: 0, control: null, opener: null, last: 0, hover: false};
  const byId = id => $('#' + id, page);
  const newRest = () => {
    const row = document.createElement('div');
    row.className = 'vrow rrow';
    row.innerHTML = `<span class="idx"></span><div class="grow"><div class="nm clip3"></div><div class="sub kind"></div></div>
      <span class="schip st"><span></span></span><button class="btn ico bad" data-rcancel title="Cancel this file">${icon('x')}</button>`;
    return row;
  };
  const fillRest = (row, f) => {
    row.className = 'vrow rrow';  // a cancel that failed leaves the row as it was
    $('[data-rcancel]', row).disabled = false;
    row.dataset.id = f.id;
    $('.idx', row).textContent = f.position;
    const name = $('.nm', row); name.textContent = f.title; name.title = f.title;
    $('.kind', row).textContent = f.lane === 'light' ? 'Document' : ['Video', qualityName(f.quality)].filter(Boolean).join(' · ');
    const stage = stageOf(f), st = $('.st', row);
    st.dataset.stage = stage;
    st.firstElementChild.textContent = STAGE_LABEL[stage];
    $('[data-rcancel]', row).setAttribute('aria-label', `Cancel file ${f.position}`);
  };
  async function loadRemaining(quiet = false) {
    if (!R.id) return;
    if (R.control) R.control.abort();
    const control = R.control = new AbortController();
    R.last = Date.now();
    if (!quiet) byId('rPrev').disabled = byId('rNext').disabled = true;
    try {
      const d = await api(`/api/runs/${encodeURIComponent(R.id)}/remaining?q=${encodeURIComponent(R.q)}&lane=${R.lane}&offset=${R.offset}&limit=${REMAINING}`, {signal: control.signal});
      if (control !== R.control) return;
      if (R.offset && R.offset >= d.total) {  // cancels made the list shorter: its last page
        R.offset = Math.max(0, Math.ceil(d.total / REMAINING) - 1) * REMAINING;
        R.control = null;
        return await loadRemaining(quiet);
      }
      const c = d.counts;
      byId('rName').textContent = d.name;
      byId('rCounts').textContent = [plural(c.heavy + c.light, 'file'), c.heavy && plural(c.heavy, 'video'), c.light && plural(c.light, 'document')].filter(Boolean).join(' · ');
      byId('rRange').textContent = d.total ? `${(d.offset + 1).toLocaleString()}–${(d.offset + d.files.length).toLocaleString()} of ${d.total.toLocaleString()}` : '';
      byId('rPrev').disabled = d.offset <= 0;
      byId('rNext').disabled = d.offset + d.files.length >= d.total;
      const list = byId('rList');
      if (!d.files.length) list.innerHTML = `<div class="empty"><b>${R.q || R.lane ? 'Nothing matches' : 'Nothing left'}</b>${R.q || R.lane ? 'Try another search or filter.' : ''}</div>`;
      else { const empty = $('.empty', list); if (empty) empty.remove(); syncList(list, d.files, f => f.id, newRest, fillRest); }
      if (!quiet) list.scrollTop = 0;
    } catch (e) {
      if (e.name === 'AbortError') return;
      if (/not running/i.test(e.message)) { closeRemaining(); if (!quiet) toast(e.message); return; }
      if (!quiet) toast(e.message, 'bad');
    } finally {
      if (R.control === control) R.control = null;
    }
  }
  function openRemaining(id, button) {
    Object.assign(R, {id, q: '', lane: '', offset: 0, opener: button});
    byId('rq').value = '';
    $('#rLane', page).querySelectorAll('button').forEach(b => b.setAttribute('aria-pressed', b.dataset.lane === ''));
    byId('rName').textContent = $('.what', button.closest('.panel')).textContent;
    byId('rCounts').innerHTML = '&nbsp;'; byId('rRange').textContent = '';
    byId('rList').innerHTML = '<div class="empty">Loading…</div>';
    document.body.classList.add('open'); byId('rDrawer').setAttribute('aria-hidden', 'false');
    byId('rq').focus({preventScroll: true});
    loadRemaining();
  }
  function closeRemaining() {
    if (!R.id) return;
    if (R.control) R.control.abort();
    Object.assign(R, {id: null, control: null});
    document.body.classList.remove('open'); byId('rDrawer').setAttribute('aria-hidden', 'true');
    if (R.opener && R.opener.isConnected) R.opener.focus({preventScroll: true});
    R.opener = null;
  }
  byId('rq').oninput = debounce(e => { R.q = e.target.value.trim(); R.offset = 0; loadRemaining(); });
  // No quiet refresh under the mouse: rows moving up would put another file under the ✕.
  byId('rList').onpointerenter = e => { if (e.pointerType === 'mouse') R.hover = true; };
  byId('rList').onpointerleave = () => { R.hover = false; };
  const key = e => { if (e.key === 'Escape' && R.id && !$('dialog[open]')) closeRemaining(); };
  document.addEventListener('keydown', key);

  /* Live: the server sends a message whenever something changed. */
  let source = null, timer = 0;
  function connect() {
    source = new EventSource('/api/stream');
    source.onmessage = e => {
      render(JSON.parse(e.data));
      if (R.id && !R.control && !R.hover && Date.now() - R.last > 4000) loadRemaining(true);  // quietly, at most every 4 s
      $('#stamp', page).textContent = `Live · ${clockTime()} ${TZ_LABEL}`.trim();
      $('#live', page).className = 'dot live ok';
    };
    source.onerror = () => {
      $('#stamp', page).textContent = 'Reconnecting…';
      $('#live', page).className = 'dot warn';
      if (source.readyState === EventSource.CLOSED) {  // refused: signed out or restarting
        clearTimeout(timer);
        timer = setTimeout(() => api('/api/status').then(render).catch(() => {}).finally(connect), 3000);
      }
    };
  }
  const visible = () => { if (document.hidden) { if (source) source.close(); } else { if (source) source.close(); connect(); } };
  document.addEventListener('visibilitychange', visible);
  connect();

  page.onclick = async e => {
    if (e.target.id === 'rShade') return closeRemaining();
    const b = e.target.closest('button');
    if (!b) return;
    try {
      if (b.id === 'add') return await add();
      if ('remaining' in b.dataset) return openRemaining(b.closest('.panel').dataset.id, b);
      if (b.id === 'rClose') return closeRemaining();
      if (b.id === 'rPrev') { R.offset = Math.max(0, R.offset - REMAINING); return await loadRemaining(); }
      if (b.id === 'rNext') { R.offset += REMAINING; return await loadRemaining(); }
      if (b.dataset.lane !== undefined && b.closest('#rLane')) {
        R.lane = b.dataset.lane; R.offset = 0;
        $('#rLane', page).querySelectorAll('button').forEach(x => x.setAttribute('aria-pressed', x === b));
        return await loadRemaining();
      }
      if ('rcancel' in b.dataset) {
        const row = b.closest('.rrow');
        b.disabled = true; row.classList.add('gone');
        try { await api(`/api/jobs/${row.dataset.id}/cancel`, {method: 'POST'}); toast('File cancelled', 'ok'); }
        finally { loadRemaining(); }
        return;
      }
      if (b.id === 'share') return shareDialog({kind: 'queue', what: 'the queue'});
      if (b.id === 'clear') return await clearDialog({what: 'queue', title: 'the queue', note: 'Open files are cancelled the way /cancel does it (what is uploaded stays), and what an earlier run left for /resume is dropped.'});
      if ('shareRun' in b.dataset) { const panel = b.closest('.panel'); return shareDialog({kind: 'queue', params: {run_id: panel.dataset.id}, what: `“${$('.what', panel).textContent}”`}); }
      if ('cancelJob' in b.dataset) {
        const row = b.closest('.jrow');
        b.disabled = true; row.classList.add('gone');
        try { await api(`/api/jobs/${row.dataset.id}/cancel`, {method: 'POST'}); toast('File cancelled', 'ok'); }
        catch (err) { row.classList.remove('gone'); b.disabled = false; throw err; }
      } else if ('cancelRun' in b.dataset) {
        const panel = b.closest('.panel');
        if (!await ask({title: 'Cancel this batch?', text: `“${$('.what', panel).textContent}”: everything still open is dropped. What is uploaded stays.`, confirm: 'Cancel batch', danger: true})) return;
        const r = await api(`/api/runs/${panel.dataset.id}/cancel`, {method: 'POST'});
        toast(`${r.cancelled} file(s) stopped`, 'ok');
      }
    } catch (err) { toast(err.message, 'bad'); }
  };

  async function add() {
    const done = ask({title: 'New batch', confirm: 'Start', html: newBatchForm()});
    newBatch($('#dialog'));  // ask() has drawn the dialog already; wire it before waiting
    await done;
  }

  return () => {
    document.removeEventListener('visibilitychange', visible); document.removeEventListener('keydown', key);
    clearTimeout(timer); clearInterval(ticker); if (source) source.close(); page.onclick = null;
    if (R.control) R.control.abort();
    document.body.classList.remove('open');
  };
}

/* ── New batch: a file (chosen, dropped or pasted), checked as you type ── */
const QUALITIES = [['360', '360p'], ['480', '480p'], ['720', '720p'], ['1080', '1080p'], ['best', 'Best'], ['audio', 'Audio']];
const QUALITY_KEY = 'tb.quality';
const SHOWN_PROBLEMS = 6;
const storedQuality = () => { try { return localStorage.getItem(QUALITY_KEY) || '720'; } catch (e) { return '720'; } };
const plural = (n, one, many = one + 's') => `${Number(n).toLocaleString()} ${n === 1 ? one : many}`;
const cut = (s, n) => (s = String(s ?? '')).length > n ? s.slice(0, n - 1) + '…' : s;

function newBatchForm() {
  const picked = QUALITIES.some(([q]) => q === storedQuality()) ? storedQuality() : '720';
  return `<div class="nb">
    <label class="drop" id="nbDrop" tabindex="0">
      <input type="file" id="nbFile" accept=".txt,.json,text/plain,application/json" hidden>
      <span class="gl">${icon('upload')}</span>
      <span class="grow"><b class="block clip" id="nbFileName">Choose a .txt or .json file</b><span class="sub">or drop it here, or paste the lines below</span></span>
    </label>
    <label class="label" for="nbText">Lines of the batch</label>
    <textarea class="field area" id="nbText" name="text" rows="8" spellcheck="false" autocomplete="off" placeholder="Class 1: https://…&#10;Class 2: https://…"></textarea>
    <label class="label" for="nbName">Name</label>
    <input class="field" id="nbName" name="name" maxlength="120" autocomplete="off" placeholder="For lines without a [[batch name]] of their own">
    <div class="label" id="nbQ">Quality</div>
    <div class="qpick" role="radiogroup" aria-labelledby="nbQ">${QUALITIES.map(([q, label]) =>
      `<label><input type="radio" name="quality" value="${q}" ${q === picked ? 'checked' : ''}><span>${label}</span></label>`).join('')}</div>
    <label class="check"><input type="checkbox" name="force"> Download again even if a file is in the library</label>
    <div class="nbcheck" id="nbCheck" role="status" aria-live="polite"></div>
    <details class="help"><summary>Several batches in one file</summary>
      <p class="sub">A <code>[[Batch name]]</code> line puts the lines below it into that batch; written in front of a line, it is for that line only. Lines without one go to the batch named above. Every batch is numbered from 1. A link in two batches is downloaded once and added to both.</p>
      <pre class="code">Intro: https://example.com/intro.mp4
[[Polity]]
Class 1: https://example.com/p1.mp4
Class 2: https://example.com/p2.mp4
[[History]] Class 1: https://example.com/h1.mp4</pre>
      <p class="sub">JSON works too: a batch is an object of titles and links.</p>
      <pre class="code">{"Polity": {"Class 1": "https://example.com/p1.mp4"},
 "History": {"Class 1": "https://example.com/h1.mp4"},
 "Notes": "https://example.com/notes.pdf"}</pre>
    </details></div>`;
}

function newBatch(dlg) {
  const form = $('form', dlg), start = $('button[value=yes]', dlg);
  const drop = $('#nbDrop', dlg), input = $('#nbFile', dlg), fileName = $('#nbFileName', dlg);
  const area = $('#nbText', dlg), name = $('#nbName', dlg), panel = $('#nbCheck', dlg);
  let kind = '', auto = '', maxMb = 4, asked = 0, timer = 0, checked = null;
  start.disabled = true;
  setTimeout(() => area.focus());

  const say = html => { panel.innerHTML = html; panel.classList.remove('busy'); panel.removeAttribute('aria-busy'); };
  function schedule() {
    checked = null; start.disabled = true; asked++;
    clearTimeout(timer);
    // The last answer stays (dimmed) until the new one is in: the dialog must not jump while you type.
    if (panel.innerHTML.trim()) { panel.classList.add('busy'); panel.setAttribute('aria-busy', 'true'); }
    else if (area.value.trim()) say('<span class="spin"></span> Reading…');
    timer = setTimeout(check, 350);
  }
  async function check() {
    const mine = ++asked, text = area.value;
    try {
      const r = await api('/api/submit/check', {method: 'POST', body: {text, name: name.value, kind}});
      if (mine !== asked) return;  // the text changed meanwhile: a newer answer is coming
      maxMb = r.max_mb || maxMb;
      show(r, text);
      if (r.files > 0) { checked = {text, name: name.value, kind}; start.disabled = false; }
    } catch (e) {
      if (mine === asked) say(`<div class="bad">${esc(e.message)}</div>`);
    }
  }
  function show(r, text) {
    if (!text.trim()) {
      say(`<div class="sub">Choose a file or paste the lines. Lines without a [[batch name]] go to “${esc(r.default_name)}”.</div>`);
      return;
    }
    const out = [];
    if (!r.files) out.push('<b>No links found.</b> Write one per line: <code>Title: https://link</code>');
    else if (r.batch_count === 1) out.push(`<b>${plural(r.files, 'file')}</b> → <b>${esc(r.batches[0].name)}</b>`);
    else {
      out.push(`<b>${plural(r.files, 'file')}</b> in <b>${r.batch_count.toLocaleString()} batches</b>`);
      out.push(`<ul class="nbl">${r.batches.map(b => `<li><span class="clip">${esc(b.name)}</span><b>${b.files.toLocaleString()}</b></li>`).join('')}${
        r.batch_count > r.batches.length ? `<li class="sub">…and ${(r.batch_count - r.batches.length).toLocaleString()} more</li>` : ''}</ul>`);
    }
    if (r.shared) out.push(`<div class="sub">♻️ ${plural(r.shared, 'link is', 'links are')} in more than one batch: downloaded once, added to each (${plural(r.unique, 'file')} to fetch).</div>`);
    if (r.duplicates) out.push(`<div class="sub">${plural(r.duplicates, 'repeated link')} left out.</div>`);
    if (r.problem_count) {
      out.push(`<div class="warn">${plural(r.problem_count, 'line')} skipped:</div><ul class="nbl probs">${r.problems.slice(0, SHOWN_PROBLEMS).map(p =>
        `<li><span class="mono">${esc(p.where)}</span><span class="grow">${esc(p.reason)}${p.text ? ` <span class="sub">${esc(cut(p.text, 70))}</span>` : ''}</span></li>`).join('')}${
        r.problem_count > SHOWN_PROBLEMS ? `<li class="sub">…and ${(r.problem_count - SHOWN_PROBLEMS).toLocaleString()} more</li>` : ''}</ul>`);
    }
    say(out.join(''));
  }
  async function take(file) {
    if (!file) return;
    if (file.size > maxMb * 1024 * 1024) { toast(`That file is too big: at most ${maxMb} MB.`, 'bad'); return; }
    try { area.value = await file.text(); } catch (e) { toast('That file could not be read.', 'bad'); return; }
    kind = /\.json$/i.test(file.name) ? 'json' : '';
    fileName.textContent = file.name;
    const stem = file.name.replace(/\.(txt|json)$/i, '').replace(/\s+/g, ' ').trim().slice(0, 120);
    if (!name.value.trim() || name.value === auto) name.value = auto = stem;  // a typed name stays
    schedule();
  }

  input.onchange = () => { take(input.files[0]); input.value = ''; };
  drop.onkeydown = e => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); input.click(); } };
  // The whole dialog (its backdrop too) takes a dropped file: a miss would
  // open the file in this tab and leave the dashboard.
  const over = e => { e.preventDefault(); drop.classList.add('over'); };
  const leave = e => { if (!form.contains(e.relatedTarget)) drop.classList.remove('over'); };
  const dropped = e => { e.preventDefault(); drop.classList.remove('over'); take(e.dataTransfer && e.dataTransfer.files[0]); };
  dlg.addEventListener('dragover', over);
  dlg.addEventListener('dragleave', leave);
  dlg.addEventListener('drop', dropped);
  area.oninput = () => { if (kind && !/^\s*(\{|\[(?!\[))/.test(area.value)) kind = ''; schedule(); };
  name.oninput = schedule;
  form.onchange = e => {
    if (e.target.name === 'quality') { try { localStorage.setItem(QUALITY_KEY, e.target.value); } catch (err) { /* private window */ } }
  };
  form.onsubmit = async e => {
    e.preventDefault();  // the dialog stays open until the batch is accepted
    if (!checked || start.disabled || checked.text !== area.value || checked.name !== name.value) return;
    start.disabled = true;
    const quality = (form.elements.quality.value || '720');
    try {
      const r = await api('/api/submit', {method: 'POST', body: {...checked, quality, force: form.elements.force.checked}});
      toast(`Started: ${plural(r.total, 'file')}` + (r.ids.length > 1 ? ` in ${r.ids.length} batches` : ''), 'ok');
      dlg.close('yes');
    } catch (err) { toast(err.message, 'bad'); start.disabled = false; }
  };
  dlg.addEventListener('close', () => {
    clearTimeout(timer); asked++;  // an answer still on its way is dropped
    dlg.removeEventListener('dragover', over); dlg.removeEventListener('dragleave', leave); dlg.removeEventListener('drop', dropped);
  }, {once: true});
  check();  // the limits and the default name
}

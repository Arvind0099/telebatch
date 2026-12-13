import {$, TZ_LABEL, api, ask, clockTime, esc, icon, setNumber, size, span, syncList, toast, when} from './core.js';

const CIRCLE = 339.3;
const STATES = {downloading: ['a1', 'Downloading'], uploading: ['a2', 'Uploading'], ready: ['info', 'Ready'], queued: ['', 'Waiting']};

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
    <div class="tile w6 h1 strip rise"><div><span class="label">Uptime</span><b id="up">–</b></div><div><span class="label">Disk free</span><b id="disk">–</b></div>
      <div><span class="label">CPU</span><b id="cpu">–</b></div><div><span class="label">Processes</span><b id="procs">–</b></div><span class="grow"></span>
      <span class="sub"><span class="dot" id="live"></span> <span id="stamp">Connecting…</span></span></div>
  </section>
  <div class="head"><h2>Batches</h2><button class="btn pri" id="add">${icon('plus')} New batch</button></div>
  <div id="runs"></div>
  <div id="doneBox" hidden><div class="head"><h2>Just finished</h2></div><div class="tile list" id="done"></div></div>`;

  const memory = [];
  const runsBox = $('#runs', page);

  function slots(el, busy, limit) {
    if (el.children.length !== Math.min(limit, 12)) el.innerHTML = '<i></i>'.repeat(Math.min(limit, 12));
    [...el.children].forEach((d, i) => d.classList.toggle('on', i < busy));
  }
  function spark(values) {
    if (values.length < 2) return;
    const max = Math.max(...values) * 1.15 || 1, min = Math.min(...values) * .85;
    const d = values.map((v, i) => `${i ? 'L' : 'M'}${(i / (values.length - 1) * 100).toFixed(1)} ${(38 - (v - min) / (max - min || 1) * 34).toFixed(1)}`).join(' ');
    $('#spark .line', page).setAttribute('d', d);
    $('#spark .area', page).setAttribute('d', d + ' L100 40 L0 40 Z');
  }

  const newJob = () => {
    const el = document.createElement('div');
    el.className = 'jrow';
    el.innerHTML = `<span class="idx"></span><div class="grow"><div class="name clip"></div><div class="sub clip meta"></div><div class="bar"><i></i></div></div>
      <span class="chip st"><span class="dot"></span><span></span></span><button class="btn ico bad" data-cancel-job title="Cancel this file" aria-label="Cancel this file">${icon('x')}</button>`;
    return el;
  };
  const fillJob = (el, j) => {
    const [cls, label] = STATES[j.state] || ['', j.state];
    el.className = 'jrow ' + j.state;
    el.dataset.id = j.id;
    $('.idx', el).textContent = j.position;
    const name = $('.name', el); name.textContent = j.title; name.title = j.url;
    const active = j.state === 'downloading' || j.state === 'uploading';
    $('.meta', el).textContent = active ? [j.phase, j.percent ? j.percent + '%' : '', j.total ? `${size(j.done)} of ${size(j.total)}` : j.done ? size(j.done) : '',
      j.speed ? size(j.speed) + '/s' : '', j.eta ? span(j.eta) + ' left' : ''].filter(Boolean).join(' · ') : (j.lane === 'light' ? 'Document' : 'Media');
    $('.bar>i', el).style.width = (active ? j.percent : j.state === 'ready' ? 100 : 0) + '%';
    const st = $('.st', el); st.className = 'chip st ' + cls;
    st.lastElementChild.textContent = label;
    st.firstElementChild.classList.toggle('live', active);
  };
  const newRun = () => {
    const el = document.createElement('section');
    el.className = 'tile panel';
    el.innerHTML = `<div class="row wrap"><span class="ava"></span><div class="grow"><b class="what clip"></b><div class="sub who"></div></div>
      <div class="row wrap chips"></div><button class="btn sm bad" data-cancel-run>Cancel</button></div>
      <div class="bar seg"><i class="up"></i><i class="ex"></i><i class="fl"></i></div><div class="sub prog"></div><div class="jobs"></div><div class="sub more" hidden></div>`;
    return el;
  };
  const fillRun = (el, r) => {
    const c = r.counts, n = k => c[k] || 0, total = r.total || 1;
    el.dataset.id = r.id;
    $('.ava', el).textContent = (r.name.match(/[\p{L}\p{N}]/u) || ['#'])[0].toUpperCase();
    $('.what', el).textContent = r.name;
    $('.who', el).textContent = [r.user || `user ${r.user_id}`, 'started ' + when(r.started)].join(' · ');
    const working = r.jobs.filter(j => j.state === 'downloading' || j.state === 'uploading').length;
    $('.chips', el).innerHTML = (r.via === 'api' ? '<span class="chip a2" title="Sent by a program through the API">API</span>' : '') + `<span class="chip a1">${working} active</span><span class="chip">${r.waiting} waiting</span>` + (n('failed') ? `<span class="chip bad">${n('failed')} failed</span>` : '');
    $('.up', el).style.width = n('uploaded') / total * 100 + '%';
    $('.ex', el).style.width = n('existing') / total * 100 + '%';
    $('.fl', el).style.width = (n('failed') + n('cancelled')) / total * 100 + '%';
    $('.prog', el).textContent = `${r.settled.toLocaleString()} of ${r.total.toLocaleString()} done · ${n('uploaded')} uploaded, ${n('existing')} known` + (r.eta ? ` · about ${span(r.eta)} left` : '');
    syncList($('.jobs', el), r.jobs, j => j.id, newJob, fillJob);
    const more = $('.more', el); more.hidden = !r.hidden;
    more.textContent = `+ ${r.hidden.toLocaleString()} more waiting`;
  };

  function render(d) {
    const sum = k => d.runs.reduce((n, r) => n + (r.counts[k] || 0), 0);
    const total = d.runs.reduce((n, r) => n + r.total, 0), settled = d.runs.reduce((n, r) => n + r.settled, 0);
    const pct = total ? Math.round(settled / total * 100) : 0;
    setNumber($('#pct', page), pct);
    $('#ring', page).style.strokeDashoffset = CIRCLE * (1 - pct / 100);
    $('#pctSub', page).textContent = total ? `${settled.toLocaleString()} of ${total.toLocaleString()} files` : 'Nothing running';
    setNumber($('#nUp', page), sum('uploaded')); setNumber($('#nEx', page), sum('existing')); setNumber($('#nFl', page), sum('failed'));
    setNumber($('#waiting', page), d.runs.reduce((n, r) => n + r.waiting, 0));
    for (const [k, s] of Object.entries(d.slots)) {
      $(`#${k}B`, page).textContent = s.busy; $(`#${k}L`, page).textContent = s.limit; slots($(`#${k}S`, page), s.busy, s.limit);
    }
    const s = d.system;
    setNumber($('#mem', page), s.memory_mb);
    $('#memSub', page).textContent = s.memory_limit_mb ? `${Math.round(s.memory_mb / s.memory_limit_mb * 100)}% of ${s.memory_limit_mb} MB` : 'all processes together';
    memory.push(s.memory_mb); if (memory.length > 120) memory.shift();
    spark(memory);
    $('#up', page).textContent = span(s.uptime); $('#disk', page).textContent = s.disk_free_gb + ' GB';
    $('#cpu', page).textContent = Math.round(s.cpu) + '%'; $('#procs', page).textContent = s.processes;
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

  /* Live: the server sends a message whenever something changed. */
  let source = null, timer = 0;
  function connect() {
    source = new EventSource('/api/stream');
    source.onmessage = e => {
      render(JSON.parse(e.data));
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
    const b = e.target.closest('button');
    if (!b) return;
    try {
      if (b.id === 'add') return await add();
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
    const form = await ask({title: 'New batch', confirm: 'Start', html: `
      <label class="label" for="bn">Name</label><input class="field" id="bn" name="name" placeholder="Physics, unit 3" maxlength="120">
      <label class="label" for="bt">Links, one per line</label><textarea class="field area" id="bt" name="text" rows="8" placeholder="Title: https://example.com/file.pdf"></textarea>
      <label class="label" for="bq">Quality</label><select class="field" id="bq" name="quality">${['360', '480', '720', '1080', 'best', 'audio'].map(q => `<option value="${q}" ${q === '720' ? 'selected' : ''}>${q === 'best' ? 'Best' : q === 'audio' ? 'Audio only' : q + 'p'}</option>`).join('')}</select>
      <label class="check"><input type="checkbox" name="force"> Download again even if a file is in the library</label>`});
    if (!form) return;
    const r = await api('/api/submit', {method: 'POST', body: {name: form.elements.name.value, text: form.elements.text.value, quality: form.elements.quality.value, force: form.elements.force.checked}});
    toast(`${r.total} file(s) queued` + (r.problems.length ? `, ${r.problems.length} line(s) skipped` : ''), 'ok');
  }

  return () => { document.removeEventListener('visibilitychange', visible); clearTimeout(timer); if (source) source.close(); page.onclick = null; };
}

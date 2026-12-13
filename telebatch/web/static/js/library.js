/* Library page: batches and their files; search, rename, lock, export, send to Telegram. */
import {$, $$, SHARING, api, ask, copyText, debounce, esc, httpLink, icon, latest, setNumber, shareDialog, size, stat, toast} from './core.js';

const PAGE = 30, ITEMS = 50;
const hue = s => { let h = 0; for (const c of s) h = (h * 31 + c.codePointAt(0)) % 360; return h; };
const initial = s => (s.match(/[\p{L}\p{N}]/u) || ['#'])[0].toUpperCase();

export function mount(page, params) {
  page.innerHTML = `
  <section class="bento" aria-label="Library">
    <div class="tile w3 feat col between rise"><div><div class="top"><span class="label">Library</span><span class="gl">${icon('library')}</span></div>
      <div class="big grad"><span id="nB">–</span><small>batches</small></div><div class="sub" id="where">&nbsp;</div></div>
      <div class="row"><input class="field grow" id="q" type="search" placeholder="Search batches…" aria-label="Search batches" autocomplete="off">
      <select class="field fit" id="order" aria-label="Order"><option value="name">A–Z</option><option value="new">Newest</option><option value="size">Largest</option></select>
      ${SHARING ? `<button class="btn ico" id="share" title="Share this list" aria-label="Share this list">${icon('share')}</button>` : ''}</div></div>
    ${stat('Files', 'nI', 'video')}${stat('Locked', 'nL', 'lock')}${stat('Pages', 'nP', 'doc')}
    <div class="tile w3 h1 pager rise"><div class="grow"><div class="label">Showing</div><b id="range">–</b></div>
      <button class="btn sm" id="prev" disabled>← Prev</button><button class="btn sm" id="next" disabled>Next →</button></div>
  </section>
  <div class="cards" id="cards"></div>
  <div class="shade" id="shade"></div>
  <aside class="drawer" id="drawer" aria-label="Batch" aria-hidden="true">
    <div class="dhead"><div class="row top-align"><div class="grow"><div class="label">Batch</div><h2 id="dName"></h2></div><button class="btn ico" id="close" aria-label="Close">${icon('x')}</button></div>
      <div class="row wrap chips" id="dChips"></div></div>
    <div class="dtools"><div class="row wrap"><button class="btn sm" data-act="rename">Rename</button><button class="btn sm" data-act="note">Note</button><button class="btn sm" data-act="lock" id="lock">Lock</button>
      <a class="btn sm" id="export" download>Export</a>${SHARING ? `<button class="btn sm" data-act="share">${icon('share')} Share</button>` : ''}<span class="grow"></span><button class="btn sm bad" data-act="delete">Delete batch</button></div>
      <div class="row"><input type="checkbox" id="all" aria-label="Select this page"><input class="field grow slim" id="vq" type="search" placeholder="Search in this batch…" aria-label="Search in this batch" autocomplete="off">
      <button class="btn sm bad" id="removeSel" disabled>Remove</button></div></div>
    <div class="dlist" id="items"></div>
    <div class="dfoot"><span class="grow sub" id="vrange"></span><button class="btn sm" id="vprev">← Prev</button><button class="btn sm" id="vnext">Next →</button></div>
  </aside>`;
  const st = {q: '', order: 'name', offset: 0, total: 0};
  const open = {batch: null, q: '', offset: 0, total: 0, picked: new Set()};
  const el = id => $('#' + id, page);

  const load = latest(async signal => {
    const box = el('cards'), before = st.shown ?? 0;
    el('prev').disabled = el('next').disabled = true;
    el('range').innerHTML = '<span class="spin"></span>';
    if (!box.children.length) box.innerHTML = '<div class="skel"></div>'.repeat(8); else box.classList.add('busy');
    try {
      const d = await api(`/api/batches?q=${encodeURIComponent(st.q)}&order=${st.order}&offset=${st.offset}&limit=${PAGE}`, {signal});
      st.total = d.total; st.shown = st.offset;
      setNumber(el('nB'), d.totals.batches); setNumber(el('nI'), d.totals.items); setNumber(el('nL'), d.totals.locked);
      const pages = Math.max(1, Math.ceil(d.total / PAGE));
      setNumber(el('nP'), pages);
      el('where').textContent = `Page ${Math.floor(st.offset / PAGE) + 1} of ${pages.toLocaleString()}`;
      el('range').textContent = d.total ? `${st.offset + 1}–${st.offset + d.batches.length} of ${d.total.toLocaleString()}` : 'Nothing found';
      box.innerHTML = d.batches.map((b, i) => `<button class="tile card rise" style="--i:${Math.min(i, 12)};--h:${hue(b.name)}" data-batch="${esc(b.id)}">
        <span class="row top-align"><span class="mono-a" aria-hidden="true">${esc(initial(b.name))}</span><span class="nm grow" title="${esc(b.name)}">${esc(b.name)}</span></span>
        <span class="grow sub clip2">${esc(b.note)}</span>
        <span class="row between"><span class="cnt">${b.items.toLocaleString()}<small>file${b.items === 1 ? '' : 's'}</small></span>${b.locked ? '<span class="chip warn">Locked</span>' : ''}</span></button>`).join('')
        || `<div class="tile empty wide"><b>${st.q ? 'No batch matches' : 'The library is empty'}</b>${st.q ? 'Try a shorter search.' : 'Uploaded batches appear here.'}</div>`;
    } catch (e) {
      if (e.name !== 'AbortError') { st.offset = before; el('range').textContent = 'Could not load'; }
      throw e;
    } finally {
      if (!signal.aborted) {
        box.classList.remove('busy');
        el('prev').disabled = st.offset <= 0;
        el('next').disabled = st.offset + PAGE >= st.total;
      }
    }
  });

  function head() {
    const b = open.batch;
    el('dName').textContent = b.name;
    el('dChips').innerHTML = `<span class="chip a1">${b.items.toLocaleString()} files</span>${b.locked ? '<span class="chip warn">Locked</span>' : ''}${b.note ? `<span class="chip">${esc(b.note)}</span>` : ''}`;
    el('lock').textContent = b.locked ? 'Unlock' : 'Lock';
    el('export').href = `/api/batches/${b.id}/export`;
  }
  const picked = () => { const n = open.picked.size; el('removeSel').disabled = !n; el('removeSel').textContent = n ? `Remove ${n}` : 'Remove'; };
  const loadItems = latest(async signal => {
    el('vprev').disabled = el('vnext').disabled = true;
    const d = await api(`/api/batches/${open.id}/items?q=${encodeURIComponent(open.q)}&offset=${open.offset}&limit=${ITEMS}`, {signal});
    open.batch = d.batch; open.total = d.total; open.picked.clear(); el('all').checked = false; picked(); head();
    el('vrange').textContent = d.total ? `${open.offset + 1}–${open.offset + d.items.length} of ${d.total.toLocaleString()}` : '';
    el('vprev').disabled = open.offset <= 0;
    el('vnext').disabled = open.offset + ITEMS >= d.total;
    el('items').innerHTML = d.items.map(f => `<div class="vrow" data-id="${esc(f.file_id)}"><input type="checkbox" aria-label="Select ${esc(f.title)}"><span class="idx">${f.position}</span>
      <span class="grow nm clip" title="${esc(f.title)}">${esc(f.title)}</span><span class="sub res">${size(f.size)}</span>
      ${f.parts.map((p, i) => httpLink(p.link) ? `<a class="btn sm" href="${esc(p.link)}" target="_blank" rel="noopener">${f.parts.length > 1 ? 'Part ' + (i + 1) : 'Open'}</a>` : '').join('')}
      <button class="btn ico" data-copy="${esc(f.url)}" title="Copy the source link" aria-label="Copy the source link">${icon('copy')}</button>
      <button class="btn ico bad" data-remove title="Remove from this batch" aria-label="Remove from this batch">${icon('x')}</button></div>`).join('')
      || `<div class="empty"><b>${open.q ? 'No match' : 'Empty batch'}</b></div>`;
    el('items').scrollTop = 0;
  });
  function show(id) {
    Object.assign(open, {id, q: '', offset: 0});
    el('vq').value = ''; el('dName').textContent = '…'; el('dChips').innerHTML = ''; el('items').innerHTML = '<div class="empty">Loading…</div>';
    document.body.classList.add('open'); el('drawer').setAttribute('aria-hidden', 'false');
    loadItems();
  }
  function close() { document.body.classList.remove('open'); el('drawer').setAttribute('aria-hidden', 'true'); open.id = null; }

  const patch = async body => { const r = await api(`/api/batches/${open.id}`, {method: 'PATCH', body}); open.batch = r.batch; head(); load(); };
  const ACT = {
    async rename() { const v = await ask({title: 'Rename batch', input: true, value: open.batch.name, confirm: 'Rename'}); if (v !== null && v.trim() !== open.batch.name) { await patch({name: v}); toast('Renamed', 'ok'); } },
    async note() { const v = await ask({title: 'Note', text: 'Shown on the card, for you.', input: true, value: open.batch.note, confirm: 'Save'}); if (v !== null) { await patch({note: v}); toast('Saved', 'ok'); } },
    share() { shareDialog({kind: 'batch', params: {id: open.id}, what: `“${open.batch.name}”`, links: true}); },
    async lock() { await patch({locked: !open.batch.locked}); toast(open.batch.locked ? 'Locked: no new files go in' : 'Unlocked', 'ok'); },
    async delete() {
      if (!await ask({title: 'Delete this batch?', text: `“${open.batch.name}” and its ${open.batch.items} entries leave the library. Files already in Telegram stay there.`, confirm: 'Delete batch', danger: true})) return;
      await api(`/api/batches/${open.id}`, {method: 'DELETE'}); toast('Batch deleted', 'ok'); close(); load();
    },
  };
  async function remove(ids) {
    if (!await ask({title: `Remove ${ids.length} file${ids.length > 1 ? 's' : ''}?`, text: 'A file that is in no other batch is forgotten and would be downloaded again next time.', confirm: 'Remove', danger: true})) return;
    const r = await api(`/api/batches/${open.id}/items`, {method: 'DELETE', body: {ids}});
    toast(`${r.removed} removed`, 'ok');
    if (open.offset && open.offset >= open.total - r.removed) open.offset = Math.max(0, open.offset - ITEMS);
    loadItems(); load();
  }

  page.onclick = async e => {
    const t = e.target;
    try {
      const card = t.closest('[data-batch]'); if (card) return show(card.dataset.batch);
      if (t.closest('#close') || t.id === 'shade') return close();
      if (t.closest('#share')) return shareDialog({kind: 'library', what: st.q ? 'these batches' : 'the library', params: {q: st.q, order: st.order}});
      const act = t.closest('[data-act]'); if (act) return await ACT[act.dataset.act]();
      const cp = t.closest('[data-copy]'); if (cp) return copyText(cp.dataset.copy, cp);
      if (t.closest('[data-remove]')) return await remove([t.closest('.vrow').dataset.id]);
      if (t.closest('#removeSel')) return await remove([...open.picked]);
      if (t.closest('#prev')) { st.offset = Math.max(0, st.offset - PAGE); return load(); }
      if (t.closest('#next')) { st.offset += PAGE; return load(); }
      if (t.closest('#vprev')) { open.offset = Math.max(0, open.offset - ITEMS); return loadItems(); }
      if (t.closest('#vnext')) { open.offset += ITEMS; return loadItems(); }
    } catch (err) { toast(err.message, 'bad'); }
  };
  page.onchange = e => {
    const t = e.target;
    if (t.id === 'order') { st.order = t.value; st.offset = 0; return load(); }
    const mark = (row, on) => { $('input', row).checked = on; row.classList.toggle('sel', on); on ? open.picked.add(row.dataset.id) : open.picked.delete(row.dataset.id); };
    if (t.id === 'all') { $$('#items .vrow', page).forEach(r => mark(r, t.checked)); return picked(); }
    const row = t.closest('.vrow'); if (row && t.type === 'checkbox') { mark(row, t.checked); picked(); }
  };
  el('q').oninput = debounce(e => { st.q = e.target.value.trim(); st.offset = 0; load(); });
  el('vq').oninput = debounce(e => { open.q = e.target.value.trim(); open.offset = 0; loadItems(); });
  const key = e => { if (e.key === 'Escape' && open.id && !$('dialog[open]')) close(); };
  document.addEventListener('keydown', key);
  load();
  if (params.get('batch')) show(params.get('batch'));
  return () => { document.removeEventListener('keydown', key); document.body.classList.remove('open'); page.onclick = page.onchange = null; };
}

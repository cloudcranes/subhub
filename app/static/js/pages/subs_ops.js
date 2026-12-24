/* subs_ops.js — 订阅页列表操作：选择集、排序切换、实时进度、收藏/分类折叠、密度（依赖 subs.js 的状态与渲染） */

let _subSearchT = null;
function onSubSearch(v) {
  SUBQ = (v || '').trim();
  clearTimeout(_subSearchT);
  _subSearchT = setTimeout(() => { subPruneSel(); renderSubs(); }, 200);
}
/* 筛选 / 搜索变化后，把选择集裁到「当前可见」范围：隐藏项若仍留在 SUBSEL，
   批量停用/删除会作用到用户看不见的订阅。 */
function subPruneSel() {
  if (SUBSEL.size) {
    const vis = new Set(subVisibleList().map(x => int(x.id)));
    [...SUBSEL].forEach(id => { if (!vis.has(id)) SUBSEL.delete(id); });
  }
  _selBtnSync();
}
function setSubFilter(f, el) {
  SUBFILTER = f;
  $$('#subs .chips .chip').forEach(x => { const on = x === el; x.classList.toggle('on', on); x.setAttribute('aria-pressed', on ? 'true' : 'false'); });
  subPruneSel();
  renderSubs();
}

/* ==== 多选 / 排序 / 批量 / 实时进度（体验增强） ==== */
function toggleSubSel(id, on) { if (on) SUBSEL.add(int(id)); else SUBSEL.delete(int(id)); _selBtnSync(); }
function _selBtnSync() {
  const btn = document.getElementById('selModeBtn');
  if (btn) {
    btn.textContent = SELMODE ? ('退出选择' + (SUBSEL.size ? ' (' + SUBSEL.size + ')' : '')) : '选择';
    btn.classList.toggle('on', SELMODE);
  }
  const bar = document.getElementById('subBulkbar');
  if (bar) {
    const show = SELMODE || SUBSEL.size > 0;
    bar.classList.toggle('hidden', !show);
    const cntEl = document.getElementById('subBulkCount');
    if (cntEl) cntEl.textContent = SUBSEL.size ? ('已选 ' + SUBSEL.size + ' 项') : '未选择订阅';
  }
  // 「全选」勾选态跟随实际选择：批量操作 / 筛选裁剪后不会停在旧状态
  const all = document.getElementById('subSelAll');
  if (all) {
    const list = subVisibleList();
    all.checked = list.length > 0 && list.every(x => SUBSEL.has(int(x.id)));
  }
}
function setSelMode(on) {
  SELMODE = !!on;
  document.body.classList.toggle('subsel-mode', SELMODE);
  if (!SELMODE) SUBSEL.clear();
  _selBtnSync();
  try { renderSubs(); } catch (e) {}
}
function toggleSelMode() { setSelMode(!SELMODE); }

function selectAllSubs(on) {
  const list = subVisibleList();
  if (on) setSelMode(true);
  list.forEach(x => { if (on) SUBSEL.add(int(x.id)); else SUBSEL.delete(int(x.id)); });
  if (!on && SUBSEL.size === 0) setSelMode(false);
  _selBtnSync();
  renderSubs();
}
function subSortChange(v) { SUBSORT = v; renderSubs(); }

let SUBPROG_RUNNING = new Set();
function _applyProg(prog, allowRender) {
  SUBPROG = prog || {};
  const nowRun = new Set(Object.keys(SUBPROG).filter(k => SUBPROG[k] && SUBPROG[k].running));
  /* M-06：检测 running true→false 的订阅，回写 last_status 并触发一次订阅重载，避免卡片永久显示运行中 */
  const _prev = SUBPROG_RUNNING;
  const _ended = [];
  _prev.forEach(k => { if (!nowRun.has(k)) _ended.push(k); });
  let changed = nowRun.size !== SUBPROG_RUNNING.size;
  if (!changed) { for (const k of nowRun) { if (!SUBPROG_RUNNING.has(k)) { changed = true; break; } } }
  SUBPROG_RUNNING = nowRun;
  if (_ended.length) {
    _ended.forEach(k => { const x = SUBS.find(s => int(s.id) === int(k)); if (x && normStatus(x.last_status) === 'running') x.last_status = ''; });
    if (typeof _currentPage === 'undefined' || _currentPage === 'subs') {
      clearTimeout(window.__m06T);
      window.__m06T = setTimeout(function () { try { loadSubs(true); } catch (e) {} }, 500);
    }
  }
  // P3-52：非订阅页不再每 1.5s 遍历 268 张卡片（运行态仍在上方更新，回页后首次渲染即校正）
  if (typeof _currentPage !== 'undefined' && _currentPage !== 'subs') return;
  if (changed && allowRender) {
    renderSubs();
    return;
  }
  document.querySelectorAll('#subcards .subcard[data-id]').forEach(card => {
    const pg = SUBPROG[card.dataset.id];
    const el = card.querySelector('.mlive');
    if (el && pg && pg.running) el.innerHTML = '<span class="mlive-dot"></span>' + esc(pgLabel(pg));
  });
}
function loadSubProgress() {
  /* Phase B：优先读运行态中枢快照 window.__RUNTIME.progress；无快照按空处理，不再单独轮询 /api/pan/progress。 */
  const rt = (typeof window !== 'undefined') ? window.__RUNTIME : null;
  _applyProg((rt && rt.progress) || {}, true);
}
document.addEventListener('subhub:runtime', function (e) {
  const snap = (e && e.detail) || ((typeof window !== 'undefined') ? window.__RUNTIME : null) || {};
  _applyProg(snap.progress || {}, true);
});

/* ── v2.17.0 UX：收藏置顶 / 分类折叠 / 删除撤销 ── */
function saveFav() { try { localStorage.setItem('subhub.favs', JSON.stringify([...FAV])); } catch (e) {} }
function toggleFav(id) { id = int(id); if (FAV.has(id)) FAV.delete(id); else FAV.add(id); saveFav(); renderSubs(); }
function toggleCat(c) { if (COLLAPSE.has(c)) COLLAPSE.delete(c); else COLLAPSE.add(c); try { localStorage.setItem('subhub.collapseCats', JSON.stringify([...COLLAPSE])); } catch (e) {} renderSubs(); }
function toggleCatGroup(btn) {
  SUBCATGROUP = !SUBCATGROUP; try { localStorage.setItem('subhub.catgroup', SUBCATGROUP ? '1' : '0'); } catch (e) {}
  const b = btn || $('#subCatGroupBtn');
  if (b) { b.classList.toggle('on', SUBCATGROUP); b.setAttribute('aria-pressed', SUBCATGROUP ? 'true' : 'false'); }
  renderSubs();
}

/* v2.19.12 「更多」菜单：点外部/点菜单项后自动收起 */
document.addEventListener('click', function (e) {
  document.querySelectorAll('.sub-toolbar .more-wrap[open]').forEach(function (d) {
    if (!d.contains(e.target)) d.removeAttribute('open');
  });
  var b = e.target.closest && e.target.closest('.sub-toolbar .more-menu button');
  if (b) { var w = b.closest('.more-wrap'); if (w) w.removeAttribute('open'); }
});

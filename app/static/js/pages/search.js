/* search.js — 123 云盘资源搜索 */
let SEARCH = [];
let SEARCH_KW = '';
// v2.29.0：最近一次 /api/search 的源状态（用于 #searchSrcNote 渲染）
let SEARCH_SRC = { sources: [], errors: [], source_error: false, pansou: null };
let MAGNET = [], MAGNET_KW = '', MAGNET_REQ = 0;
let MAGNET_SRC = [];  // D-19：最近一次磁力搜索的源健康状态（教父 成功/超时）
let SRVIEW = 'card';
let SEARCH_REQ = 0, SEARCH_CTRL = null;
let SRCOLS = (function () { var v = parseInt(localStorage.getItem('subhub.srcols'), 10); return (v >= 5 && v <= 7) ? v : 6; })();
function applySrCols() {
  try { document.documentElement.style.setProperty('--sr-cols', String(SRCOLS)); } catch (e) {}
  const sel = $('#srCols'); if (sel) sel.value = String(SRCOLS);
}
function setSrCols(v) { v = parseInt(v, 10); if (!(v >= 5 && v <= 7)) v = 6; SRCOLS = v; try { localStorage.setItem('subhub.srcols', String(v)); } catch (e) {} applySrCols(); }
try { applySrCols(); } catch (e) {}

function sourceLabel(l) { return l.channel || 'PanSou'; }
function poster(l, t, extra) {
  const letter = esc((t || '?').slice(0, 1));
  return `<div class="poster ${extra || ''}">${l.image ? `<img src="${attr(l.image)}" alt="" loading="lazy" onerror="this.remove()">` : letter}</div>`;
}
function catOptions() { return '<option value="">选择分类</option>' + CATS.map(c => `<option>${esc(c)}</option>`).join(''); }
function searchCard(l, i) {
  const t = l.title || l.note || '未命名资源';
  return `<div class="srcard">
    <div class="srcard-top">${poster(l, t)}<div style="min-width:0;flex:1"><div class="sr-title">${hlTitle(t, SEARCH_KW)}${l._score != null ? '<span class="sr-score">匹配 ' + Math.round(l._score) + '</span>' : ''}</div><div class="sr-meta">${esc(sourceLabel(l))}${l.pwd ? ' · 提取码 ' + esc(l.pwd) : ''}</div></div></div>
    ${l.desc ? `<div class="small">${esc(clip(l.desc, 100))}</div>` : ''}
    <div class="sr-foot"><select id="srcat${i}" aria-label="分类" style="max-width:120px;padding:6px 8px;font-size:12px">${catOptions()}</select><button class="btn-mini" onclick="searchPreview(${i})">预览</button><button class="btn-mini" onclick="subFromResult(${i})">建订阅</button><button class="act" style="padding:6px 11px;font-size:12px" onclick="transShare(${i},this)">转存</button></div>
  </div>`;
}
function searchSrcNoteHtml() {
  // v2.29.0：根据 SEARCH_SRC 渲染源状态提示；无异常且无排除时返回空串（隐藏）
  const s = SEARCH_SRC || {};
  const p = s.pansou || {};
  const parts = [];
  if (s.source_error) {
    const e0 = (s.errors && s.errors[0]) || {};
    parts.push('源站异常' + (e0.source ? '：' + e0.source + (e0.error ? ' ' + clip(String(e0.error), 60) : '') : ''));
  } else if (s.errors && s.errors.length) {
    const e0 = s.errors[0] || {};
    parts.push('部分源异常' + (e0.source ? '：' + e0.source + (e0.error ? ' ' + clip(String(e0.error), 60) : '') : ''));
  }
  if (p.excluded && p.excluded.length) parts.push('已排除源：' + p.excluded.join(', '));
  if (p.plugin_failing && p.plugin_failing.length) {
    const names = p.plugin_failing.slice(0, 3).join(', ');
    parts.push('PanSou 异常插件 ' + p.plugin_failing.length + ' 个（' + names + (p.plugin_failing.length > 3 ? '…' : '') + '）');
  }
  if (!parts.length) return '';
  return '<div id="searchSrcNote" class="muted" style="margin:8px 0;padding:8px 10px;border:1px solid var(--line);border-radius:8px;font-size:12px;color:var(--mut2);line-height:1.6">'
    + esc(parts.join('　｜　')) + '</div>';
}
function renderSearch() {
  const box = $('#searchres'); if (!box) return;
  const note = searchSrcNoteHtml();
  if (!SEARCH.length) {
    const emptyText = SEARCH_SRC.source_error ? '未找到结果（源站异常）' : '还没有结果。输入关键词搜索 123 云盘分享。';
    stateView(box, {empty: emptyText});
    if (note) box.insertAdjacentHTML('afterbegin', note);
    return;
  }
  box.innerHTML = note + '<div class="srgrid">' + SEARCH.map(searchCard).join('') + '</div>';
  if (note) { const el = $('#searchSrcNote'); if (el) el.setAttribute('data-src-note', '1'); }
}
let TMCAND = [], TMPICK = -1, SEARCH_CTX = null;
function subTitleWithYear(title, year) {
  const t = String(title == null ? '' : title).trim();
  const y = String(year == null ? '' : year).trim();
  if (!t) return '';
  if (!/^(?:19|20)\d{2}$/.test(y)) return t;
  if (/[（(]\s*(?:19|20)\d{2}\s*[)）]\s*$/.test(t)) return t;
  return t + ' (' + y + ')';
}

function tmdbCard(c, i) {
  const t = c.title || c.original_title || '未知条目';
  const mt = c.media_type === 'movie' ? '电影' : '剧集';
  const yr = c.year ? ` <span class="small">(${esc(c.year)})</span>` : '';
  const vote = c.vote_average ? ` · ★${esc(String(c.vote_average))}` : '';
  const img = c.poster ? `<img src="${attr(c.poster)}" alt="" loading="lazy" onerror="this.remove()">` : esc(t.slice(0, 1));
  return `<div class="srcard" data-tmdb="${esc(String(c.id))}">
    <div class="srcard-top"><div class="poster poster-sm">${img}</div><div style="min-width:0;flex:1"><div class="sr-title">${esc(t)}${yr}</div><div class="sr-meta">${mt}${vote} · TMDB #${esc(String(c.id))}</div></div></div>
    ${c.overview ? `<div class="small" style="margin-top:4px">${esc(clip(c.overview, 90))}</div>` : ''}
    <div class="sr-foot"><button class="btn-mini" onclick="tmdbSearch123(${i},this)">搜索 123 资源</button><button class="act" style="padding:6px 11px;font-size:12px" onclick="tmdbSub(${i},this)">订阅此条目</button></div>
  </div>`;
}
function renderTmdb() {
  const box = $('#tmdbres'); if (!box) return;
  if (!TMCAND.length) { box.innerHTML = ''; return; }
  box.innerHTML = `<div class="small" style="margin:12px 0 6px">TMDB 匹配到 ${TMCAND.length} 个条目，先选一个再搜资源 / 建订阅：</div>`
    + '<div class="srgrid">' + TMCAND.map(tmdbCard).join('') + '</div>';
}
async function doSearch(btn) {
  const kw = ($('#q').value || '').trim();
  if (!kw) { toast('请输入名称', 'err'); return; }
  // P2-23：TMDB 查询加代次，快速连续搜索时旧响应不得覆盖新结果（原仅靠 setBusy 单按钮防重）
  const _gen = (window._TMDB_GEN = (window._TMDB_GEN || 0) + 1);
  TMCAND = []; TMPICK = -1; SEARCH_CTX = null; renderTmdb();
  const b = btn || $('#searchBtn');
  setBusy(b, true, '查询 TMDB…');
  try {
    const r = await api('/api/tmdb/search?q=' + encodeURIComponent(kw), {timeout: 20000});
    if (_gen !== window._TMDB_GEN) return;
    TMCAND = r.candidates || [];
    renderTmdb();
    if (!TMCAND.length) { toast('TMDB 无匹配，直接搜 123 分享', ''); await search123(kw); }
    else toast(`TMDB 匹配 ${TMCAND.length} 个，请选择`, 'ok');
  } catch (e) {
    if (_gen !== window._TMDB_GEN) return;
    toast('TMDB 查询失败，改为直接搜 123', 'err');
    await search123(kw);
  } finally { if (_gen === window._TMDB_GEN) setBusy(b, false); }
}
async function searchDirect(btn) {
  const kw = ($('#q').value || '').trim();
  if (!kw) { toast('请输入名称', 'err'); return; }
  TMCAND = []; TMPICK = -1; SEARCH_CTX = null; renderTmdb();
  if (btn) setBusy(btn, true, '搜索中…');
  try { await search123(kw); } finally { if (btn) setBusy(btn, false); }
}
async function tmdbSearch123(i, btn) {
  const c = TMCAND[i]; if (!c) return;
  TMPICK = i;
  SEARCH_CTX = c;
  const kw = c.title || c.original_title || ($('#q') ? $('#q').value : '') || '';
  const alt = (c.original_title && c.original_title !== kw) ? c.original_title : '';
  const qi = $('#q'); if (qi) qi.value = kw;
  if (btn) setBusy(btn, true, '搜索中…');
  try {
    const found = await search123(kw);
    // 中文名无结果时用原名/外文名再搜一次（资源常以原名命名）。
    if (found === false && alt) {
      if (qi) qi.value = alt;
      toast('中文名无结果，换用原名再搜', '');
      await search123(alt);
    }
  } finally { if (btn) setBusy(btn, false); }
}
function tmdbSub(i, btn) {
  const c = TMCAND[i]; if (!c) return;
  const t = c.title || c.original_title || '';
  const pnVal = subTitleWithYear(t, c.year);
  openAddSub();
  setTimeout(() => {
    const pn = $('#pn'); if (pn) pn.value = pnVal;
    const pk = $('#pk'); if (pk) pk.value = t;
    const mt = c.media_type === 'movie' ? 'movie' : 'tv';
    const pmt = $('#pmt'); if (pmt) pmt.value = mt;
    if (typeof syncSeasonField === 'function') syncSeasonField();
    if (typeof syncMtSeg === 'function') syncMtSeg();
    const pf = $('#ptmdb'); if (pf) pf.value = String(c.id);
    autoPickCat(t, mt, c.id);
    if (typeof syncSubPreview === 'function') syncSubPreview();
    if (pn) pn.focus();
  }, 60);
}
async function search123(kw) {
  kw = (kw || '').trim();
  if (!kw) return null;
  const my = ++SEARCH_REQ;
  if (SEARCH_CTRL) SEARCH_CTRL.abort();
  const ctrl = new AbortController(); SEARCH_CTRL = ctrl;
  // 发起即显示加载态并清掉旧结果：接口最长 30s，期间若仍是上一关键词的可点结果，
  // 用户很容易在错误资源上点转存 / 订阅。
  const box = $('#searchres');
  if (box) stateView(box, {loading: true, text: '正在搜索 123 分享…'});
  try {
    const r = await api('/api/search?kw=' + encodeURIComponent(kw), {signal: ctrl.signal, timeout: 30000});
    if (my !== SEARCH_REQ) return null;
    // 后端会去掉书名号/压缩空白，以其返回的 keyword 为准做排序与高亮。
    const ckw = (r && r.keyword) || kw;
    SEARCH_KW = ckw;
    // v2.29.0：保存源状态，供 renderSearch 渲染 #searchSrcNote
    SEARCH_SRC = {
      sources: (r && r.sources) || [],
      errors: (r && r.errors) || [],
      source_error: !!(r && r.source_error),
      pansou: (r && r.pansou) || null,
    };
    SEARCH = rankResults((r && r.links) || [], ckw);
    renderSearch();
    if (SEARCH_SRC.source_error) {
      const e0 = (SEARCH_SRC.errors && SEARCH_SRC.errors[0]) || {};
      const em = (e0.source ? e0.source + ': ' : '') + (e0.error || '');
      toast('源站异常：' + clip(em, 100), 'err');
      return null;   // 源站异常别触发别名重试，否则只是再失败一次
    }
    if (SEARCH_SRC.errors.length) {
      const e0 = SEARCH_SRC.errors[0] || {};
      const em = (e0.source ? e0.source + ': ' : '') + (e0.error || '');
      toast('部分源异常：' + clip(em, 100), 'warn');
    } else {
      toast(SEARCH.length ? `找到 ${SEARCH.length} 条 123 分享` : '没有找到相关分享', SEARCH.length ? 'ok' : '');
    }
    return SEARCH.length > 0;
  } catch (e) {
    if (e.name === 'AbortError') return null;
    if (my !== SEARCH_REQ) return null;
    if (box) stateView(box, {error: e.message, retry: () => search123(kw), text: '搜索失败：' + e.message});
    toast('搜索失败：' + e.message, 'err');
    return null;
  }
}
async function guessCat(name, mediaType, tmdbId) {
  name = (name || '').trim(); if (!name) return '';
  try {
    let u = '/api/pan/guess_category?name=' + encodeURIComponent(name);
    if (mediaType) u += '&media_type=' + encodeURIComponent(mediaType);
    if (tmdbId) u += '&tmdb_id=' + encodeURIComponent(tmdbId);
    const r = await api(u);
    return (r && r.category) || '';
  } catch (e) { return ''; }
}
async function searchPreview(i) {
  const l = SEARCH[i];
  if (!l) return;
  let cat = ($('#srcat' + i) && $('#srcat' + i).value) || '';
  if (!cat) { cat = await guessCat(l.title || l.note || ''); const s = $('#srcat' + i); if (s && cat) s.value = cat; }
  if (!cat) { toast('未能自动判断分类，请先选择分类', 'err'); return; }
  showPreview(l.shareCode, l.receiveCode, {
    title: '预览 · ' + (l.title || l.note || '分享'),
    actionLabel: '选择并转存',
    pickable: true,
    onAction: picks => doTransfer(Object.assign({}, l, {category: cat}), picks, null)
  });
}
async function transShare(i, btn) {
  const l = SEARCH[i]; if (!l) return;
  let cat = ($('#srcat' + i) && $('#srcat' + i).value) || '';
  if (!cat) { cat = await guessCat(l.title || l.note || ''); const s = $('#srcat' + i); if (s && cat) s.value = cat; }
  if (!cat) { toast('未能自动判断分类，请先选择分类', 'err'); return; }
  if (!(await confirmDialog('将转存「' + (l.title || l.note || '资源') + '」到「' + cat + '」分类。继续？', {confirmText:'转存', danger:true}))) return;
  setBusy(btn, true, '启动中…');
  try {
    const r = await api('/api/pan/transfer', {method: 'POST', body: JSON.stringify({shareCode: l.shareCode, receiveCode: l.receiveCode || '', category: cat, name: l.title || l.note || '', apply: true})});
    toast('转存任务已启动', 'ok');
    const jobId = (r && (r.job_id || r.id)) || 0;
    showTransferBar(jobId);   // T-02：转存成功留在资源页，不强制跳任务
  } catch (e) { toast('转存失败：' + e.message, 'err'); }
  finally { setBusy(btn, false); }
}
async function doTransfer(l, picks, btn) {
  const cat = (l && l.category) || '未分类';
  if (btn) setBusy(btn, true, '转存中…');
  try {
    const r = await api('/api/pan/transfer', {method: 'POST', body: JSON.stringify({shareCode: l.shareCode, receiveCode: l.receiveCode || '', category: cat, name: l.title || l.note || '', picks, apply: true})});
    toast('已提交选择性转存', 'ok');
    const jobId = (r && (r.job_id || r.id)) || 0;
    showTransferBar(jobId);   // T-02：转存成功留在资源页，不强制跳任务
  } catch (e) { toast('转存失败：' + e.message, 'err'); if (btn) setBusy(btn, false); }
}
function magnetCard(m, i) {
  const t = m.title || '未命名磁力资源';
  const ext = m.ext || '';
  // 教父逐集磁力的标题常是裸文件名（01.mkv）；补上所属剧名，避免同屏无法辨认。
  const show = (m.show && !String(t).includes(m.show)) ? m.show : '';
  const meta = [m.source || '磁力', show, m.size_text || '', (m.seeders != null ? String(m.seeders) + ' 做种' : ''), ext].filter(Boolean).join(' · ');
  const susp = !!m.suspicious;
  const warnTag = susp ? `<div class="small sr-warn">⚠ ${m.video === false ? '疑似非视频' : '文件过小'}${m.size_text ? '（' + esc(m.size_text) + '）' : ''}，谨慎提交</div>` : '';
  return `<div class="srcard${susp ? ' susp' : ''}">
    <div class="srcard-top"><div class="poster">🧲</div><div style="min-width:0;flex:1"><div class="sr-title">${hlTitle(t, MAGNET_KW)}</div><div class="sr-meta">${esc(meta)}</div></div></div>
    ${m.category ? `<div class="small">${esc(m.category)}</div>` : ''}
    ${warnTag}
    <div class="sr-foot"><button class="btn-mini" onclick="copyMagnet(${i})">复制链接</button><button class="act" style="padding:6px 11px;font-size:12px" onclick="magnetDownload(${i},this)">${susp ? '仍要下载' : '下载(qB)'}</button></div>
  </div>`;
}
function renderMagnet() {
  const box = $('#magnetres'); if (!box) return;
  if (!MAGNET.length) { stateView(box, {empty: '没有找到教父磁力结果。换个关键词，或直接在教父站内检索。'}); return; }
  const src = (MAGNET_SRC || []).map(s => {
    const nm = s.name || '源';
    if (s.ok) return nm + ' ✓' + (s.count != null ? s.count : '');
    return nm + ' ✗' + (String(s.error || '') === 'timeout' ? '超时' : '失败');
  }).join(' · ');
  const head = `<div class="small" style="margin-bottom:6px">源健康：${esc(src || '无')}　｜　磁力 → 本机 qBittorrent</div>`;
  box.innerHTML = head + '<div class="srgrid">' + MAGNET.map(magnetCard).join('') + '</div>';
}
async function searchMagnet(btn) {
  const kw = (($('#mq') && $('#mq').value) || ($('#q') && $('#q').value) || '').trim();
  if (!kw) { toast('请输入磁力关键词', 'err'); return; }
  const my = ++MAGNET_REQ;
  if (btn) setBusy(btn, true, '搜索磁力…');
  try {
    const r = await api('/api/magnet/search?q=' + encodeURIComponent(kw), {timeout: 30000});
    if (my !== MAGNET_REQ) return;
    if (!r || r.ok === false) throw new Error((r && r.error) || '搜索失败');
    MAGNET = r.items || []; MAGNET_SRC = r.sources || []; MAGNET_KW = kw; renderMagnet();
    toast(MAGNET.length ? `找到 ${MAGNET.length} 条磁力资源` : '没有找到磁力资源', MAGNET.length ? 'ok' : '');
  } catch (e) {
    if (my === MAGNET_REQ) toast('磁力搜索失败：' + e.message, 'err');
  } finally { if (btn) setBusy(btn, false); }
}
async function copyMagnet(i) {
  const m = MAGNET[i]; if (!m) return;
  const text = m.magnet || '';
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) await navigator.clipboard.writeText(text);
    else throw new Error('clipboard unavailable');
    toast('磁力链接已复制', 'ok');
  } catch (e) {
    const ta = document.createElement('textarea'); ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); toast('磁力链接已复制', 'ok'); }
    catch (x) { toast('复制失败，请手动选择链接', 'err'); }
    document.body.removeChild(ta);
  }
}
function magnetDownload(i, btn) {
  const m = MAGNET[i]; if (!m) return;
  const go = () => openMagnetDownload(m.magnet || '', m.title || '');
  // D-19：疑似非视频/过小结果二次确认
  if (m.suspicious) {
    confirmDialog('该结果疑似非视频或文件过小，仍要提交到本机 qBittorrent 下载？', {confirmText: '仍要下载', danger: true})
      .then(ok => { if (ok) go(); });
    return;
  }
  go();
}
function openMagnetDownload(prefill, title) {
  const opts = (typeof CATS !== 'undefined' ? CATS : ['动画电影']).map(c => `<option value="${attr(c)}"${c === '动画电影' ? ' selected' : ''}>${esc(c)}</option>`).join('');
  const head = '磁力下载（本机 qBittorrent）';
  const hint = 'magnet 交给 NAS 本机 qBittorrent 下载到临时目录，完成后停种并移入转移专用目录，由 CD2 监视并上传 123 云盘，随后自动规范化并触发 strm；失败直接报错，不回退其它下载链路。';
  const sub = '本机 qBittorrent → 转移专用目录 → CD2 上传 123';
  openDrawer(head, `
    <div class="form-grid">
      <label class="field span2"><span>链接</span><input id="mgurl" value="${attr(prefill || '')}" placeholder="magnet:?xt=..."></label>
      <label class="field"><span>名称（可选）</span><input id="mgname" value="${attr(title || '')}" placeholder="留空自动取文件名"></label>
      <label class="field"><span>分类</span><select id="mgcat">${opts}</select></label>
    </div>
    <p class="small">${hint}</p>`,
    {sub: sub, footer: `<button class="act" onclick="submitMagnet(this)">开始下载</button><button class="ghost" onclick="closeDrawer()">取消</button>`});
}
async function submitMagnet(btn) {
  const url = ($('#mgurl') && $('#mgurl').value || '').trim();
  if (!url) { toast('请填写链接', 'err'); return; }
  if (btn) setBusy(btn, true, '提交中…');
  try {
    const r = await api('/api/xunlei/magnet', {method: 'POST', body: JSON.stringify({url, name: ($('#mgname') && $('#mgname').value || '').trim(), category: ($('#mgcat') && $('#mgcat').value) || '动画电影'})});
    if (!r || !r.ok) throw new Error((r && r.error) || '提交失败');
    toast('已提交磁力下载 #' + (r.job_id || ''), 'ok');
    closeDrawer();
    if (window.gotoTask && r.job_id) setTimeout(() => gotoTask(r.job_id), 300);
  } catch (e) { toast('提交失败：' + e.message, 'err'); if (btn) setBusy(btn, false); }
}
/* ===== P2-5 转存状态条 + 停止 ===== */
function showTransferBar(jobId) {
  hideTransferBar();
  const bar = document.createElement('div');
  bar.id = 'transferBar';
  bar.className = 'transfer-bar';
  bar.innerHTML = '<span class="tb-txt">转存任务已提交' + (jobId ? ' · #' + jobId : '') + '，可前往任务页查看进度</span>'
    + '<button class="ghost" onclick="gotoTask(' + (Number(jobId) || 0) + ')">查看任务</button>'
    + '<button class="ghost danger" onclick="stopTransferJob(' + (Number(jobId) || 0) + ',this)">停止</button>'
    + '<button class="ghost" onclick="hideTransferBar()">关闭</button>';
  document.body.appendChild(bar);
  if (window.__transferBarTimer) clearTimeout(window.__transferBarTimer);
  window.__transferBarTimer = setTimeout(hideTransferBar, 12000);
}
function hideTransferBar() {
  if (window.__transferBarTimer) { clearTimeout(window.__transferBarTimer); window.__transferBarTimer = null; }
  const b = document.getElementById('transferBar');
  if (b && b.parentNode) b.parentNode.removeChild(b);
}
/* M-09：资源页「停止」只取消当前转存任务（按 job_id 精确取消）。
   依赖 impl-fix3 提供 /api/pan/transfer/stop 接受 job_id；若后端未就绪会退化为后端现状（可能全局），需后端配合。 */
async function stopTransferJob(jobId, btn) {
  jobId = Number(jobId) || 0;
  if (!jobId) { toast('无法定位当前任务，请到任务页停止', 'warn'); return; }
  if (btn) setBusy(btn, true, '停止中…');
  try {
    await api('/api/pan/transfer/stop', { method: 'POST', body: JSON.stringify({ job_id: jobId }) });
    toast('已请求停止当前转存任务 #' + jobId, 'ok');
    hideTransferBar();
  } catch (e) { toast('停止失败：' + e.message, 'err'); }
  finally { if (btn) setBusy(btn, false); }
}
async function manualShare(btn) {
  const raw = ($('#mshare') && $('#mshare').value || '').trim();
  if (!raw) { toast('请粘贴 123 分享链接，或 magnet/ed2k 链接', 'err'); return; }
  // D-18：磁力/ed2k → 本机 qBittorrent（仅 magnet 受支持；ed2k 由后端明确拒绝）
  if (/^(magnet:|ed2k:)/i.test(raw)) {
    const el = $('#mshare'); if (el) el.value = '';
    openMagnetDownload(raw, ''); return;
  }
  setBusy(btn, true, '解析中…');
  try {
    const q = await api('/api/pan/share/parse', {method: 'POST', body: JSON.stringify({url: raw}), timeout: 30000});
    let cat = ($('#mcat') && $('#mcat').value) || '';
    let shareName = '';
    try {
      const lst = await api('/api/pan/share/list?shareCode=' + encodeURIComponent(q.shareCode) + '&receiveCode=' + encodeURIComponent(q.receiveCode || '') + '&depth=2');
      const tree = (lst && lst.tree) || [];
      shareName = (lst && lst.share_name) || '';
      const first = tree.find(x => x.isDir) || tree[0];
      const nm = shareName || (first ? (first.name || '') : '');
      if (nm) {
        shareName = shareName || nm;
        if (!cat) { cat = await guessCat(nm); const s = $('#mcat'); if (s && cat) s.value = cat; }
      }
    } catch (e) {}
    if (!cat) { toast('未能自动判断分类，请先在「分类」选择后再解析', 'err'); return; }
    showPreview(q.shareCode, q.receiveCode, {
      title: '手动 123 分享 · ' + cat, sub: '勾选要转存的文件；同名已存在的会自动跳过', pickable: true, actionLabel: '转存所选',
      onAction: async picks => {
        const r = await api('/api/pan/transfer', {method: 'POST', body: JSON.stringify({shareCode: q.shareCode, receiveCode: q.receiveCode, category: cat, name: shareName, picks, apply: true})});
        toast(r.started ? '已开始转存' : '未启动', r.started ? 'ok' : 'warn');
        showTransferBar((r && (r.job_id || r.id)) || 0);
      }
    });
  } catch (e) {
    toast('解析失败：' + e.message, 'err');
  } finally {
    setBusy(btn, false);
  }
}
(function initManualShare() {
  const el = $('#mcat');
  if (el) el.innerHTML = '<option value="">选择分类（留空自动识别）</option>' + CATS.map(c => `<option value="${attr(c)}">${esc(c)}</option>`).join('');
})();

/* ── v2.14.0 搜索增强：排序 / 高亮 / 一键建订阅 ── */
function _kwTokens(kw) {
  return String(kw || '').toLowerCase().split(/[\s,，、+/|·:：;；\-—_()（）\[\]【】]+/).filter(Boolean);
}
function _kwScore(l, kw) {
  const k = String(kw || '').toLowerCase().trim();
  const t = String(l.title || l.note || '').toLowerCase();
  const n = String(l.note || '').toLowerCase();
  const d = String(l.desc || '').toLowerCase();
  let sc = 0;
  // 标题全等优先于包含；多词查询再按分词覆盖率加分（「片名 4K」这类）。
  if (k && t === k) sc += 40;
  else if (k && t.includes(k)) sc += 20;
  if (k && n && n !== t && n.includes(k)) sc += 8;
  if (k && d.includes(k)) sc += 4;
  const toks = _kwTokens(kw);
  if (toks.length > 1) {
    for (let i = 0; i < toks.length; i++) {
      const tok = toks[i];
      if (t.includes(tok)) sc += 6;
      else if (n.includes(tok)) sc += 3;
      else if (d.includes(tok)) sc += 1;
    }
  }
  if (l.shareCode) sc += 1;
  if (l.image) sc += 1;
  sc += Math.min(5, String(l.desc || '').length / 40);
  return sc;
}
function rankResults(links, kw) {
  const arr = (links || []).map(l => Object.assign({}, l));
  arr.forEach(l => { l._score = _kwScore(l, kw); });
  arr.sort((a, b) => b._score - a._score);
  return arr;
}
function hlTitle(t, kw) {
  const raw = String(t == null ? '' : t);
  if (!kw) return esc(raw);
  try {
    // P2-23：必须先对原始文本做高亮切分，再逐段 esc，否则在已转义实体内（如 &amp;）匹配会错位。
    const re = new RegExp('(' + String(kw).replace(/[.*+?^${}()|[\]\\]/g, '\\$&') + ')', 'ig');
    const segs = raw.split(re);   // 奇数下标为匹配段
    return segs.map((seg, i) => i % 2 ? '<mark class="hl">' + esc(seg) + '</mark>' : esc(seg)).join('');
  } catch (x) { return esc(raw); }
}
async function subFromResult(i) {
  const l = SEARCH[i]; if (!l) return;
  const c = SEARCH_CTX || ((TMPICK >= 0 && TMCAND[TMPICK]) ? TMCAND[TMPICK] : null);
  const base = (c && (c.title || c.original_title)) || l.title || l.note || '';
  const year = c ? (c.year || '') : '';
  const title = subTitleWithYear(base, year);
  const mt = c ? (c.media_type === 'movie' ? 'movie' : 'tv') : '';
  const tid = c ? (c.id || 0) : 0;
  let cat = ($('#srcat' + i) && $('#srcat' + i).value) || '';
  if (!cat) { cat = await guessCat(base, mt, tid); const s = $('#srcat' + i); if (s && cat) s.value = cat; }
  openAddSub();
  setTimeout(() => {
    const pn = $('#pn'); if (pn) pn.value = title;
    const pk = $('#pk'); if (pk) pk.value = base;
    const pc = $('#pc'); if (pc && cat) pc.value = cat;
    if (mt) {
      const pmt = $('#pmt'); if (pmt) pmt.value = mt;
      if (typeof syncSeasonField === 'function') syncSeasonField();
      if (typeof syncMtSeg === 'function') syncMtSeg();
    }
    if (tid) { const pf = $('#ptmdb'); if (pf) pf.value = String(tid); }
    if (typeof syncSubPreview === 'function') syncSubPreview();
    if (pn) pn.focus();
  }, 60);
}

/* ── v2.14.0 发现榜单（TMDB 热门/正在播出/最多人看） ── */
let DISC_KIND = 'trending', DISC_MEDIA = 'all', DISC_PAGE = 0, DISC_ITEMS = [], DISC_TP = 0, DISC_LOADING = false, DISC_GEN = 0;
function setDiscoverMedia(m, btn) {
  DISC_MEDIA = m;
  pressSync($$('#discTypes .chip'), btn);
  DISC_PAGE = 0; DISC_ITEMS = []; DISC_TP = 0;
  const g = $('#discoverGrid'); if (g) g.innerHTML = '';
  loadDiscover();
}
function setDiscoverKind(k, btn) {
  DISC_KIND = k;
  pressSync($$('#discTabs .chip'), btn);
  DISC_PAGE = 0; DISC_ITEMS = []; DISC_TP = 0;
  const g = $('#discoverGrid'); if (g) g.innerHTML = '';
  loadDiscover();
}
async function loadDiscover(more) {
  const g = $('#discoverGrid'); if (!g) return;
  // P2-22：切 kind/media 会先清空网格再 loadDiscover。若仅用 DISC_LOADING 布尔互斥，
  // 上一次请求仍在飞时这里直接 return → 网格被清空且不再发请求（空白需再点一次），
  // 且旧响应返回后会把旧 kind 条目写进新 kind 的 DISC_ITEMS。改用请求代次。
  if (more && DISC_LOADING) return;   // 追加页仍简单互斥（同一 tab 内）
  if (more && DISC_PAGE >= DISC_TP) { toast('没有更多了', ''); return; }
  const _gen = more ? DISC_GEN : ++DISC_GEN;
  const _ck = 'disc:' + DISC_KIND + ':' + DISC_MEDIA;
  if (!more) {
    try {
      const _c = Cache.get(_ck, 1800000);
      if (_c && Array.isArray(_c.items) && _c.items.length) {
        DISC_ITEMS = _c.items.slice(); DISC_PAGE = _c.page || 1; DISC_TP = _c.tp || 1;
        renderDiscover();
        const _m = $('#discoverMore'); if (_m) _m.classList.toggle('hidden', DISC_PAGE >= DISC_TP);
      }
    } catch (e) {}
  }
  DISC_LOADING = true;
  try {
    const next = more ? DISC_PAGE + 1 : 1;
    const r = await api('/api/discover?kind=' + encodeURIComponent(DISC_KIND) + '&media=' + encodeURIComponent(DISC_MEDIA) + '&page=' + next, {timeout: 20000});
    if (_gen !== DISC_GEN) return;   // 期间已切换 kind/media，丢弃过期响应
    const items = r.results || [];
    if (!more) DISC_ITEMS = [];
    DISC_ITEMS = DISC_ITEMS.concat(items);
    DISC_PAGE = int(r.page) || next; DISC_TP = int(r.total_pages) || next;
    if (!more) { try { Cache.set(_ck, {items: DISC_ITEMS, page: DISC_PAGE, tp: DISC_TP}); } catch (e) {} }
    renderDiscover();
    const m = $('#discoverMore'); if (m) m.classList.toggle('hidden', DISC_PAGE >= DISC_TP || !DISC_ITEMS.length);
    if (!DISC_ITEMS.length) stateView(g, {empty: '暂无榜单数据（检查 TMDB_API_KEY）'});
  } catch (e) {
    if (_gen !== DISC_GEN) return;
    if (g && !DISC_ITEMS.length) stateView(g, {error: e, retry: () => loadDiscover(), text: '榜单加载失败：' + e.message});
  } finally { if (_gen === DISC_GEN) DISC_LOADING = false; }
}
const DICON_SUB = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><path d="M12 5v14M5 12h14"/></svg>';
const DICON_SEARCH = '<svg viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2" stroke-linecap="round"><circle cx="11" cy="11" r="6"/><path d="M20 20l-4.2-4.2"/></svg>';
function discoverCard(c, i) {
  const t = c.title || c.original_title || '未知';
  const img = c.poster ? `<img src="${attr(c.poster)}" alt="" loading="lazy" onerror="this.remove()">` : esc(t.slice(0, 1));
  const vote = c.vote_average ? (' · ★' + c.vote_average) : '';
  return `<div class="discard" tabindex="0" role="button" aria-label="查看 ${attr(t)} 详情" onclick="openDiscDetail(${i})" onkeydown="if(event.target===event.currentTarget&&(event.key==='Enter'||event.key===' ')){event.preventDefault();openDiscDetail(${i})}"><div class="dposter">${img}<span class="drank">#${i + 1}</span>
      <button class="dact dact-l" onclick="event.stopPropagation();discSub(${i})" title="订阅" aria-label="订阅">${DICON_SUB}</button>
      <button class="dact dact-r" onclick="event.stopPropagation();discSearch(${i})" title="搜资源" aria-label="搜资源">${DICON_SEARCH}</button></div>
    <div class="dbody"><div class="dtitle" title="${attr(t)}">${esc(t)}</div>
    <div class="dmeta">${c.media_type === 'movie' ? '电影' : '剧集'}${c.year ? ' · ' + esc(c.year) : ''}${vote}</div></div></div>`;
}
async function openDiscDetail(i) {
  const c = DISC_ITEMS[i]; if (!c) return;
  const t = c.title || '详情';
  openDrawer(t, '<div id="ddWrap"><div class="sv-loading" role="status" aria-busy="true"><span class="sv-spin"></span>加载详情…</div></div>', {});
  try {
    const r = await api('/api/tmdb/detail?tmdb_id=' + encodeURIComponent(c.id || 0) + '&media_type=' + encodeURIComponent(c.media_type || 'movie') + '&title=' + encodeURIComponent(t), {timeout: 20000});
    const d = (r && r.detail) || {};
    const w = $('#ddWrap'); if (!w) return;
    w.innerHTML = discDetailHTML(d, c, i);
  } catch (e) {
    const w = $('#ddWrap');
    if (w) w.innerHTML = '<div class="empty err stateview">⚠ ' + esc('详情加载失败：' + e.message) + '</div>';
  }
}
function discDetailHTML(d, c, i) {
  const title = d.title || c.title || '未知';
  const bg = d.backdrop || c.poster || '';
  const poster = d.poster || c.poster || '';
  const meta = [];
  if (d.year) meta.push(esc(d.year));
  meta.push((d.media_type || c.media_type) === 'movie' ? '电影' : '剧集');
  if (d.vote_average) meta.push('★' + d.vote_average + (d.vote_count ? '（' + d.vote_count + ' 人评）' : ''));
  if (d.status_cn) meta.push(esc(d.status_cn));
  if (d.number_of_seasons) meta.push(d.number_of_seasons + ' 季');
  if (d.number_of_episodes) meta.push(d.number_of_episodes + ' 集');
  const genres = (d.genres || []).map(g => '<span class="chip sm">' + esc(g) + '</span>').join('');
  const seasons = (d.seasons || []).filter(s => (s.season_number || 0) > 0)
    .map(s => '<div class="dd-season"><span>第 ' + s.season_number + ' 季</span><span class="small">' + (s.episode_count || 0) + ' 集</span></div>').join('');
  return '<div class="dd-hero" style="background-image:linear-gradient(180deg,rgba(8,10,16,.2),rgba(8,10,16,.94)),url(\'' + attr(bg) + '\')">'
    + '<div class="dd-heroin"><img class="dd-poster" src="' + attr(poster) + '" alt="" onerror="this.remove()">'
    + '<div class="dd-hinfo"><div class="dd-title">' + esc(title) + '</div>'
    + '<div class="dd-meta">' + meta.join(' · ') + '</div>'
    + '<div class="dd-genres">' + genres + '</div></div></div></div>'
    + '<div class="dd-body"><p class="dd-ov">' + (d.overview ? esc(d.overview) : '暂无简介') + '</p>'
    + ((d.original_title && d.original_title !== title) ? '<div class="small">原名：' + esc(d.original_title) + '</div>' : '')
    + (seasons ? '<div class="dd-seasons"><h4>季集</h4>' + seasons + '</div>' : '')
    + '<div class="form-actions" style="margin-top:14px"><button class="ghost" onclick="closeDrawer()">关闭</button>'
    + '<button class="ghost" onclick="closeDrawer();discSearch(' + i + ')">搜资源</button>'
    + '<button class="act" onclick="closeDrawer();discSub(' + i + ',\'' + esc(String(d.year || '')) + '\')">订阅</button></div></div>';
}
function renderDiscover() { const g = $('#discoverGrid'); if (g) g.innerHTML = DISC_ITEMS.map(discoverCard).join(''); }
function discSub(i, year) {
  const c = DISC_ITEMS[i]; if (!c) return;
  const t = c.title || c.original_title || '';
  const pnVal = subTitleWithYear(t, year || c.year);
  openAddSub();
  setTimeout(() => {
    const pn = $('#pn'); if (pn) pn.value = pnVal;
    const pk = $('#pk'); if (pk) pk.value = t;
    const mt = c.media_type === 'movie' ? 'movie' : 'tv';
    const pmt = $('#pmt'); if (pmt) pmt.value = mt;
    if (typeof syncSeasonField === 'function') syncSeasonField();
    if (typeof syncMtSeg === 'function') syncMtSeg();
    const pf = $('#ptmdb'); if (pf) pf.value = String(c.id || '');
    autoPickCat(t, mt, c.id || 0);
    if (typeof syncSubPreview === 'function') syncSubPreview();
    if (pn) pn.focus();
  }, 60);
}
function discSearch(i) {
  const c = DISC_ITEMS[i]; if (!c) return;
  TMPICK = -1;
  SEARCH_CTX = c;
  goPage('search');
  const qi = $('#q'); if (qi) qi.value = c.title || '';
  search123(c.title || '');
}

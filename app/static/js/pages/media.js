/* media.js — 飞牛影视媒体库 + 123 云盘文件浏览（只读展示优先） */
let MEDIA_MODE = 'feiniu';
let FEINIU_LIBS = [];
let FEINIU_LIB = null;
let FEINIU_ITEMS = [];
let FEINIU_TOTAL = 0;
let FEINIU_OFF = 0;
const FEINIU_PAGE = 80;
let LIB_REQ = 0, LIB_CTRL = null, ITEM_REQ = 0, ITEM_CTRL = null;
let CLOUD_REQ = 0, CLOUD_CTRL = null;

function setMediaMode(mode, el) {
  MEDIA_MODE = mode === 'cloud' ? 'cloud' : 'feiniu';
  const _mm = $$('#mediaModes .chip');
  pressSync(_mm, _mm.find(x => x.dataset.mode === MEDIA_MODE));
  const fv = $('#feiniuView'), cv = $('#cloudView');
  if (fv) fv.classList.toggle('hidden', MEDIA_MODE !== 'feiniu');
  if (cv) cv.classList.toggle('hidden', MEDIA_MODE !== 'cloud');
  const tools = $('#feiniuTools');
  if (tools) tools.classList.toggle('hidden', MEDIA_MODE !== 'feiniu');
  const sub = $('#mediaSub');
  if (sub) sub.textContent = MEDIA_MODE === 'feiniu'
    ? '飞牛影视媒体库 · 只读展示，数据来自本机飞牛影视'
    : '通过 CloudDrive2 加速浏览 123 云盘 EMBY 目录，支持重命名与 strm 触发';
  if (MEDIA_MODE === 'feiniu') loadFeiniuLibs(); else loadCloud();
}

function loadMedia() {
  if (MEDIA_MODE === 'cloud') return loadCloud();
  return loadFeiniuLibs();
}

async function loadFeiniuLibs() {
  const box = $('#flibchips');
  if (!box) return;
  const my = ++LIB_REQ;
  if (LIB_CTRL) LIB_CTRL.abort();
  if (ITEM_CTRL) ITEM_CTRL.abort();
  ITEM_REQ++;
  LIB_CTRL = new AbortController();
  box.innerHTML = '<span class="small">正在读取飞牛影视媒体库…</span>';
  if ($('#fitemgrid')) $('#fitemgrid').innerHTML = '';
  if ($('#fmore')) $('#fmore').classList.add('hidden');
  FEINIU_LIB = null; FEINIU_ITEMS = []; FEINIU_TOTAL = 0; FEINIU_OFF = 0;
  try {
    const r = await api('/api/feiniu/libraries', {signal: LIB_CTRL.signal, timeout: 20000});
    if (my !== LIB_REQ) return;
    const sub = $('#mediaSub');
    if (sub) {
      if (r.source === 'remote') sub.textContent = '飞牛影视 · 已连接 ' + (r.server || '') + ' · 只读展示';
      else if (r.warning) sub.textContent = '飞牛影视 · 本机数据库（API 连接失败，已回退）';
    }
    if (r.warning) toast('飞牛影视 API 连接失败，已回退本机数据库：' + r.warning, 'warn');
    FEINIU_LIBS = r.libraries || [];
    if (!FEINIU_LIBS.length) { stateView(box, {empty: '飞牛影视暂无媒体库'}); return; }
    const total = FEINIU_LIBS.reduce((n, x) => n + (x.count || (x.tv_count || 0) + (x.movie_count || 0)), 0);
    box.innerHTML = `<button class="chip on" aria-pressed="true" data-guid="all" onclick="openFeiniuLib('all','全部',this)">全部 <b>${total}</b></button>` +
      FEINIU_LIBS.map(x => `<button class="chip" aria-pressed="false" data-guid="${esc(x.guid)}" data-title="${esc(x.title)}" onclick="openFeiniuLib(this.dataset.guid,this.dataset.title,this)">${esc(x.title)} <b>${x.count || (x.tv_count || 0) + (x.movie_count || 0)}</b></button>`).join('');
    openFeiniuLib('all', '全部', box.querySelector('.chip'));
  } catch (e) {
    if (e.name === 'AbortError') return;
    if (my !== LIB_REQ) return;
    stateView(box, {error: e.message, retry: () => loadFeiniuLibs()});
    toast('飞牛媒体库加载失败：' + e.message, 'err');
  }
}

function openFeiniuLib(guid, title, el) {
  FEINIU_LIB = { guid: guid || 'all', title: title || '全部' };
  FEINIU_ITEMS = []; FEINIU_TOTAL = 0; FEINIU_OFF = 0;
  if (ITEM_CTRL) { ITEM_CTRL.abort(); ITEM_CTRL = null; }
  ITEM_REQ++;
  const _fc = $$('#flibchips .chip');
  pressSync(_fc, _fc.find(x => x.dataset.guid === FEINIU_LIB.guid) || el);
  if ($('#fitemgrid')) $('#fitemgrid').innerHTML = '';
  if ($('#fitemhead')) $('#fitemhead').classList.remove('hidden');
  loadFeiniuItems(false);
}

function backToLibs() { openFeiniuLib('all', '全部'); }

async function loadFeiniuItems(more) {
  if (!FEINIU_LIB) FEINIU_LIB = { guid: 'all', title: '全部' };
  const box = $('#fitemgrid');
  if (!box) return;
  const lib = FEINIU_LIB;
  // P2-24：缓存键必须区分媒体库 guid 与搜索词 q，否则切换库/搜索会命中上一个库的缓存。
  const q = ($('#fq') && $('#fq').value.trim()) || '';
  // 「全部」按库分组横向展示；搜索或选中单个库时仍用平铺网格。
  if (!more && lib.guid === 'all' && !q) { loadFeiniuGroups(); return; }
  box.classList.remove('grouped');
  const my = ++ITEM_REQ;
  if (ITEM_CTRL) ITEM_CTRL.abort();
  ITEM_CTRL = new AbortController();
  const offset = more ? FEINIU_OFF : 0;
  const _ck = 'media:' + lib.guid + ':' + q;
  let _cacheHit = false;
  if (!more && !FEINIU_ITEMS.length) {
    try {
      const _c = Cache.get(_ck, 3600000);
      if (_c && Array.isArray(_c.items) && _c.items.length) {
        FEINIU_ITEMS = _c.items; FEINIU_TOTAL = _c.total || _c.items.length; FEINIU_OFF = FEINIU_ITEMS.length;
        box.innerHTML = FEINIU_ITEMS.map(feiniuCard).join('');
        if ($('#fmore')) $('#fmore').classList.toggle('hidden', FEINIU_OFF >= FEINIU_TOTAL);
        if ($('#fitemtitle')) $('#fitemtitle').textContent = (lib.title || '') + ' · ' + FEINIU_TOTAL + ' 条';
        _cacheHit = true;
      }
    } catch (e) {}
  }
  if (!more && !_cacheHit) { FEINIU_OFF = 0; box.innerHTML = '<div class="loading-block">正在读取媒体条目…</div>'; }
  try {
    const r = await api('/api/feiniu/items?library=' + encodeURIComponent(lib.guid) +
      '&offset=' + offset + '&limit=' + FEINIU_PAGE + '&q=' + encodeURIComponent(q), {signal: ITEM_CTRL.signal, timeout: 30000});
    if (my !== ITEM_REQ || lib !== FEINIU_LIB) return;
    FEINIU_TOTAL = r.total || 0;
    const rows = r.items || [];
    const prevLen = FEINIU_ITEMS.length;
    if (!more) FEINIU_ITEMS = rows; else FEINIU_ITEMS = FEINIU_ITEMS.concat(rows);
    FEINIU_OFF = FEINIU_ITEMS.length;
    if (!more) { try { Cache.set(_ck, {items: FEINIU_ITEMS, total: FEINIU_TOTAL}); } catch (e) {} }
    if (!FEINIU_ITEMS.length) {
      stateView(box, {empty: q ? ('没有匹配「' + q + '」的媒体条目') : '没有匹配的媒体条目'});
    } else if (more && prevLen > 0) {
      box.insertAdjacentHTML('beforeend', FEINIU_ITEMS.slice(prevLen).map((x, i) => feiniuCard(x, prevLen + i)).join(''));
    } else {
      box.innerHTML = FEINIU_ITEMS.map(feiniuCard).join('');
    }
    if ($('#fmore')) $('#fmore').classList.toggle('hidden', FEINIU_OFF >= FEINIU_TOTAL);
    if ($('#fitemtitle')) $('#fitemtitle').textContent = (lib.title || '') + ' · ' + FEINIU_TOTAL + ' 条';
  } catch (e) {
    if (e.name === 'AbortError') return;
    if (my !== ITEM_REQ || lib !== FEINIU_LIB) return;
    if (!more) stateView(box, {error: e.message, retry: () => loadFeiniuItems(more)});
    toast('媒体条目加载失败：' + e.message, 'err');
  }
}

/* 「全部」视图：每个媒体库一行，横向排列；标题可点进该库的平铺网格。 */
async function loadFeiniuGroups() {
  const box = $('#fitemgrid');
  if (!box) return;
  box.classList.add('grouped');
  const my = ++ITEM_REQ;
  if (ITEM_CTRL) ITEM_CTRL.abort();
  ITEM_CTRL = new AbortController();
  FEINIU_ITEMS = []; FEINIU_OFF = 0;
  if ($('#fmore')) $('#fmore').classList.add('hidden');
  const total = FEINIU_LIBS.reduce((n, x) => n + (x.count || (x.tv_count || 0) + (x.movie_count || 0)), 0);
  FEINIU_TOTAL = total;
  if ($('#fitemtitle')) $('#fitemtitle').textContent = '全部 · ' + total + ' 条';
  box.innerHTML = '<div class="loading-block">正在读取媒体库…</div>';
  const GROUP_N = 12;
  try {
    const rows = await Promise.all(FEINIU_LIBS.map(async lib => {
      try {
        const r = await api('/api/feiniu/items?library=' + encodeURIComponent(lib.guid) +
          '&offset=0&limit=' + GROUP_N + '&q=', {signal: ITEM_CTRL.signal, timeout: 30000});
        return {lib, items: r.items || [], total: r.total || 0};
      } catch (e) {
        if (e.name === 'AbortError') throw e;
        return {lib, items: [], total: 0, error: e.message};
      }
    }));
    if (my !== ITEM_REQ) return;
    box.innerHTML = rows.map(feiniuGroup).join('');
  } catch (e) {
    if (e.name === 'AbortError' || my !== ITEM_REQ) return;
    stateView(box, {error: e.message, retry: () => loadFeiniuGroups()});
    toast('媒体库加载失败：' + e.message, 'err');
  }
}

function feiniuGroup(g) {
  const title = g.lib.title || '';
  const cards = g.items.length
    ? g.items.map(feiniuCard).join('')
    : `<div class="small">${g.error ? esc(g.error) : '暂无条目'}</div>`;
  return `<div class="fgroup">
    <div class="fgrouphead">
      <button type="button" class="fgroup-title" onclick="openFeiniuLib('${attrJS(g.lib.guid || '')}','${attrJS(title)}')">${esc(title)}<span>›</span></button>
      <span class="fgroup-count">${g.total || g.items.length} 条</span>
    </div>
    <div class="frow">${cards}</div>
  </div>`;
}

function feiniuName(x) {
  const t = (x.title || '').trim(), o = (x.original_title || '').trim();
  return (o && /[\u4e00-\u9fa5]/.test(o) && !/[\u4e00-\u9fa5]/.test(t)) ? o : (t || o || '未命名');
}

function feiniuSize(n) {
  return n && n > 1024 * 1024 ? fmtSize(n) : '';
}

/* 后端返回的海报地址以 /api/ 开头；页面挂在 /app/subhub/ 下时要补 BASE，
   否则会命中飞牛网关根路径的 /api 而 401。 */
function mediaSrc(u) {
  u = u || '';
  return u.startsWith('/api/') ? BASE + u : u;
}

function feiniuRating(x) {
  const n = Number(x.vote_average);
  return n > 0 ? `<span class="frate">${n.toFixed(1)}</span>` : '';
}

function feiniuMeta(x) {
  const parts = [];
  if (x.type === 'TV') {
    const s = int(x.number_of_seasons), e = int(x.number_of_episodes);
    if (s > 1) parts.push('共 ' + s + ' 季');
    else if (e) parts.push('共 ' + e + ' 集');
    else if (s) parts.push('共 ' + s + ' 季');
  }
  if (x.year) parts.push(x.year);
  return parts.join(' · ');
}

function feiniuCard(x, i) {
  const name = feiniuName(x);
  const initial = esc(name.slice(0, 1));
  const img = x.poster ? `<img src="${esc(mediaSrc(x.poster))}" alt="${esc(name)}" loading="lazy" onerror="this.remove()">` : '';
  return `<button class="fitem" onclick="openFeiniuItem('${attrJS(x.guid)}','${attrJS(name)}')">
    <div class="fposter"><span class="fph">${initial}</span>${feiniuRating(x)}${img}</div>
    <div class="fname">${esc(name)}</div>
    <div class="fmeta">${esc(feiniuMeta(x))}</div>
  </button>`;
}

let FEINIU_DETAIL_REQ = 0, FEINIU_DETAIL_CTRL = null;
async function openFeiniuItem(guid, name) {
  /* 点击即开抽屉显示加载态（接口最长 30s），失败在抽屉内给重试；
     重复点击会中止上一个在途请求，避免叠加多个 30s 请求。 */
  const my = ++FEINIU_DETAIL_REQ;
  if (FEINIU_DETAIL_CTRL) { try { FEINIU_DETAIL_CTRL.abort(); } catch (e) {} }
  FEINIU_DETAIL_CTRL = new AbortController();
  openDrawer('飞牛影视 · ' + (name || '加载中…'),
    '<div class="stateview sv-loading" role="status" aria-busy="true"><span class="sv-spin"></span>加载条目详情…</div>',
    {sub: '只读媒体信息'});
  const _myBody = $('#drawerMask .drawer-body');
  const _alive = () => (_myBody && document.body.contains(_myBody) && _myBody === $('#drawerMask .drawer-body'));
  try {
    const d = await api('/api/feiniu/item?guid=' + encodeURIComponent(guid), {signal: FEINIU_DETAIL_CTRL.signal, timeout: 30000});
    if (my !== FEINIU_DETAIL_REQ || !_alive()) return;
    const epNow = int(d.number_of_episodes) || 0;
    const epText = (d.type === 'TV' && d.number_of_seasons)
      ? (' · ' + esc(d.number_of_seasons) + ' 季 ' + esc(epNow) + ' 集')
      : '';
    let html = `<div class="fdhead">${d.poster ? `<img class="fdposter" src="${esc(mediaSrc(d.poster))}" alt="">` : ''}
      <div><h3>${esc(feiniuName(d))}</h3><div class="small">${esc(d.kind || '')}${d.year ? ' · ' + esc(d.year) : ''}${epText}</div>
      ${d.overview ? `<p class="small fdov">${esc(d.overview)}</p>` : ''}</div></div>`;
    if (d.seasons && d.seasons.length) {
      html += '<div class="ep-list">' + d.seasons.map(s => `<details class="season" ${s.season === 1 ? 'open' : ''}><summary>${esc(s.title)} · ${esc(s.episode_count)} 集</summary>` +
        s.episodes.map(e => `<div class="ep-row"><span class="epno">S${String(e.season || s.season || 0).padStart(2,'0')}E${String(e.episode || 0).padStart(2,'0')}</span><span class="ept">${esc(e.title || '')}</span><span class="eps">${feiniuSize(e.size)}</span></div>`).join('') + '</details>').join('') + '</div>';
    } else if (d.files && d.files.length) {
      html += '<div class="ep-list">' + d.files.map(f => `<div class="ep-row"><span class="ept mono">${esc(f.path || '')}</span><span class="eps">${feiniuSize(f.size)}</span></div>`).join('') + '</div>';
    } else {
      html += '<div class="small">没有可显示的文件</div>';
    }
    _myBody.innerHTML = html;
    const T = $('#drawerTitle'); if (T) T.textContent = '飞牛影视 · ' + feiniuName(d);
  } catch (e) {
    if (e.name === 'AbortError' || my !== FEINIU_DETAIL_REQ || !_alive()) return;
    _myBody.innerHTML = `<div class="notice warn">条目详情加载失败：${esc(e.message)} <button type="button" class="ghost btn-mini" id="fdRetry">重试</button></div>`;
    const rb = $('#fdRetry');
    if (rb) rb.onclick = () => { closeDrawer(); openFeiniuItem(guid, name); };
  }
}

/* ---- 123 云盘文件浏览（保留原功能） ---- */
let CLOUD_ITEMS = [];
let CLOUD_PATH = '/123云盘/EMBY';

function cloudIcon(isDir) { return isDir ? '📁' : '🎬'; }
function cloudRow(x, i) {
  return `<tr><td data-label="类型">${cloudIcon(x.isDir)} ${x.isDir ? '文件夹' : '文件'}</td><td data-label="名称" class="mono" style="max-width:520px;word-break:break-all">${esc(x.name)}</td><td data-label="大小">${x.isDir ? '—' : fmtSize(x.size)}</td><td data-label="操作"><div class="table-actions">${x.isDir ? `<button class="btn-mini" onclick="openDirAt(${i})">打开</button>` : ''}<button class="btn-mini" onclick="cloudRename(${i})">重命名</button><button class="btn-mini" onclick="cloudDel(${i})">删除</button></div></td></tr>`;
}
async function loadCloud() {
  const p = ($('#cpath') && $('#cpath').value.trim()) || '/123云盘/EMBY';
  CLOUD_PATH = p;
  const my = ++CLOUD_REQ;
  if (CLOUD_CTRL) CLOUD_CTRL.abort();
  CLOUD_CTRL = new AbortController();
  if ($('#cpath')) $('#cpath').value = p;
  if ($('#cloudlist')) $('#cloudlist').innerHTML = Array.from({ length: 5 }).map(() => '<tr class="skeleton"><td colspan="4"><span class="sk-line"></span></td></tr>').join('');
  try {
    const r = await api('/api/cloud/list?path=' + encodeURIComponent(p), {signal: CLOUD_CTRL.signal, timeout: 30000});
    if (my !== CLOUD_REQ) return;
    if (!r.success) throw new Error(r.error || '列目录失败');
    CLOUD_ITEMS = r.items || [];
    if ($('#cloudlist')) $('#cloudlist').innerHTML = CLOUD_ITEMS.length ? CLOUD_ITEMS.map(cloudRow).join('') : '<tr><td colspan="4" class="small">目录为空</td></tr>';
    if ($('#cpath')) $('#cpath').value = r.path || p;
  } catch (e) {
    if (e.name === 'AbortError') return;
    if (my !== CLOUD_REQ) return;
    if ($('#cloudlist')) $('#cloudlist').innerHTML = `<tr><td colspan="4" class="small">${esc(e.message)} <button class="btn-mini" onclick="loadCloud()">重试</button></td></tr>`;
    toast('媒体库加载失败：' + e.message, 'err');
  }
}
function openDirAt(i) { const x = CLOUD_ITEMS[i]; if (!x || !x.isDir) return; $('#cpath').value = x.path; loadCloud(); }
function cloudUp() {
  const p = (($('#cpath') && $('#cpath').value) || CLOUD_PATH).replace(/\/+$/, '');
  const a = p.split('/'); a.pop();
  $('#cpath').value = a.join('/') || '/123云盘/EMBY'; loadCloud();
}
async function cloudMkdir() {
  const name = ($('#cnm').value || '').trim(); if (!name) { toast('请输入文件夹名', 'err'); return; }
  // P2-24：in-flight 守卫，连点会建两个同名文件夹
  if (window._CLOUD_WRITE) { toast('操作进行中，请稍候', 'warn'); return; }
  window._CLOUD_WRITE = true;
  try {
    const r = await api('/api/cloud/mkdir', {method: 'POST', body: JSON.stringify({parent: CLOUD_PATH, name}), timeout: 30000});
    if (!r.success) throw new Error(r.error || '新建失败');
    $('#cnm').value = ''; toast('已新建文件夹', 'ok'); loadCloud();
  } catch (e) { toast('新建失败：' + e.message, 'err'); }
  finally { window._CLOUD_WRITE = false; }
}
async function cloudRename(i) {
  const x = CLOUD_ITEMS[i]; if (!x) return;
  const nn = await promptDialog('新名称', x.name, {title:'重命名'});
  if (nn == null || !nn.trim() || nn === x.name) return;
  // P2-24：in-flight 守卫，防重复提交重命名
  if (window._CLOUD_WRITE) { toast('操作进行中，请稍候', 'warn'); return; }
  window._CLOUD_WRITE = true;
  try {
    const r = await api('/api/cloud/rename', {method: 'POST', body: JSON.stringify({path: x.path, new_name: nn.trim()}), timeout: 30000});
    if (!r.success) throw new Error(r.error || '重命名失败');
    const _strmFail = (r && r.strm === 'failed');
    toast('已重命名' + (_strmFail ? '（strm 刷新失败，稍后会自动重试）' : ''), _strmFail ? 'warn' : 'ok');
    loadCloud();
  } catch (e) { toast('重命名失败：' + e.message, 'err'); }
  finally { window._CLOUD_WRITE = false; }
}
async function cloudDel(i) {
  const x = CLOUD_ITEMS[i]; if (!x) return;
  // Phase5：in-flight 守卫——避免同一 123 路径被并发删除两次。
  const _key = 'clouddel:' + (x.path || '');
  window._cloudDelSet = window._cloudDelSet || new Set();
  if (window._cloudDelSet.has(_key)) { toast('该目录正在删除中，请稍候', 'warn'); return; }
  if (!(await confirmDialog('将「' + x.name + '」移入 123 云盘回收站？\n可在 123 云盘恢复，但请确认不是正在播放的目录。', {confirmText:'删除', danger:true}))) return;
  if (window._cloudDelSet.has(_key)) { toast('该目录正在删除中，请稍候', 'warn'); return; }
  window._cloudDelSet.add(_key);
  try {
    const r = await api('/api/cloud/delete', {method: 'POST', body: JSON.stringify({path: x.path}), timeout: 30000});
    if (!r.success) throw new Error(r.error || '删除失败');
    toast('已移入回收站', 'ok'); loadCloud();
  } catch (e) { toast('删除失败：' + e.message, 'err'); }
  finally { window._cloudDelSet.delete(_key); }
}
async function strmRun(btn) {
  if (!btn && typeof event !== 'undefined' && event) btn = event.currentTarget || event.target;
  if (btn && btn.tagName === 'BUTTON') setBusy(btn, true, '触发中…');
  try {
    const r = await api('/api/strm/run', {method: 'POST', body: '{}'});
    if (!r.ok) throw new Error(r.error || '触发失败');
    toast('已触发 SmartStrm 任务', 'ok');
  } catch (e) { toast('触发失败：' + e.message, 'err'); }
  finally { if (btn && btn.tagName === 'BUTTON') setBusy(btn, false); }
}

/* boot.js — hash 路由 + 导航 + 移动端侧栏 + 页面轮询 */
const PAGE_IDS = ['dash','subs','search','discover','media','organize','tasks','reap','diagnosis','corrections','heal','sources','calendar','inspect','set'];
// 常见手输/旧链接别名 → 规范页 id，避免落到 dash 让人以为"页面消失"。
const PAGE_ALIASES = {
  downloads: 'search', down: 'search', dl: 'search',
  settings: 'set', setting: 'set', sys: 'set', config: 'set', account: 'set',
  home: 'dash', index: 'dash', dashboard: 'dash', overview: 'dash',
  task: 'tasks', job: 'tasks', jobs: 'tasks',
  library: 'media', lib: 'media', medias: 'media',
  sub: 'subs', subscription: 'subs', subscriptions: 'subs',
  clean: 'reap', trash: 'reap', recycle: 'reap',
  org: 'organize', discover2: 'discover',
  diagnose: 'diagnosis', diagnostics: 'diagnosis', structure: 'diagnosis',
  correction: 'corrections', corrections: 'corrections', ec: 'corrections',
  selfheal: 'heal', 'self-heal': 'heal', repair: 'heal', heal: 'heal',
  source: 'sources', sources: 'sources', sourcepick: 'sources', 'source-pick': 'sources',
  cal: 'calendar', calendar: 'calendar', airing: 'calendar', release: 'calendar',
  releasecalendar: 'calendar', 'release-calendar': 'calendar', schedule: 'calendar',
  inspect: 'inspect', inspection: 'inspect', patrol: 'inspect', report: 'inspect',
  reports: 'inspect', healthcheck: 'inspect', audit: 'inspect',
};
/* ===== 页面脚本懒加载：首屏只加载核心 + 仪表盘，其余页面首次进入时按需加载 =====
   PAGE_SCRIPTS 为各页脚本清单（同页多文件按顺序加载）；subs 页拆分见 subs.js 头注释。 */
const PAGE_SCRIPTS = {
  dash: [],
  subs: ['js/pages/subs.js', 'js/pages/subs_ops.js', 'js/pages/subs_plan.js', 'js/pages/subs_form.js'],
  search: ['js/pages/search.js'],
  discover: ['js/pages/search.js'],
  media: ['js/pages/media.js'],
  organize: ['js/pages/organize.js'],
  tasks: ['js/pages/tasks.js'],
  reap: ['js/pages/reap.js'],
  diagnosis: ['js/pages/diagnosis.js'],
  corrections: ['js/pages/corrections.js'],
  heal: ['js/pages/heal.js'],
  sources: ['js/pages/sources.js'],
  calendar: ['js/pages/calendar.js'],
  inspect: ['js/pages/inspect.js'],
  set: ['js/pages/settings.js'],
};
const _PAGE_STATE = {};   // 页 -> 'ready' | 'loading'（加载失败时清空以便下次重试）
const _PAGE_WAITERS = {};
function _pageScriptUrl(s) {
  const p = (window.__P || '');
  const v = (window.V || '');
  return p + '/static/' + s + (v ? ('?v=' + v) : '');
}
function _loadPageScripts(t, cb) {
  const list = PAGE_SCRIPTS[t];
  if (!list || !list.length || _PAGE_STATE[t] === 'ready') { cb(); return; }
  if (_PAGE_STATE[t] === 'loading') { (_PAGE_WAITERS[t] = _PAGE_WAITERS[t] || []).push(cb); return; }
  _PAGE_STATE[t] = 'loading';
  _PAGE_WAITERS[t] = [cb];
  let i = 0, ok = true;
  const next = () => {
    if (i >= list.length) {
      _PAGE_STATE[t] = ok ? 'ready' : '';
      const ws = _PAGE_WAITERS[t] || []; _PAGE_WAITERS[t] = [];
      ws.forEach(fn => { try { fn(); } catch (e) { console.error(e); } });
      return;
    }
    const e = document.createElement('script');
    e.src = _pageScriptUrl(list[i++]);
    e.async = false;
    e.onload = next;
    e.onerror = () => { ok = false; console.error('页面脚本加载失败：' + e.src); next(); };
    document.body.appendChild(e);
  };
  next();
}
/* 跨页调用懒加载页面的函数时使用：脚本就绪后执行 fn（已就绪则同步执行） */
function whenPageReady(t, fn) { _loadPageScripts(t, fn); }
/* 任务详情入口的懒加载占位：tasks.js 载入后会被其中的 async function openJobDetail 覆盖 */
function openJobDetail(id) {
  window.__openJob = Number(id) || 0;
  goPage('tasks');
}
/* 任务跳转入口的懒加载占位：tasks.js 载入后会被其中的 async function gotoTask 覆盖 */
function gotoTask(id) {
  if (!Number(id)) { goPage('tasks'); return; }
  window.__gotoTask = Number(id);
  goPage('tasks');
}

let _currentPage = 'dash';
let _navFocus = false, _routed = false;   // P3-51：仅用户导航（非首屏）移动焦点到页面标题

function showPage(t) {
  if (PAGE_ALIASES[t]) t = PAGE_ALIASES[t];
  if (!PAGE_IDS.includes(t)) t = 'dash';
  const prev = _currentPage;
  _currentPage = t;
  // P3-51：桌面导航同样暴露当前页（读屏与辅助技术可判断所在页面）
  $$('nav button').forEach(x => {
    const on = x.dataset.t === t;
    x.classList.toggle('active', on);
    x.setAttribute('aria-current', on ? 'page' : 'false');
  });
  $$('#mobileNav button').forEach(x => { const on = x.dataset.t === t; x.classList.toggle('active', on); x.setAttribute('aria-current', on ? 'page' : 'false'); });
  $$('main section').forEach(s => s.classList.toggle('show', s.id === t));
  const title = $('#pagetitle'), sub = $('#pagesub');
  if (title) title.textContent = PAGETITLE[t] || '';
  if (sub) sub.textContent = PAGESUB[t] || '';
  document.title = (PAGETITLE[t] || 'SubHub') + ' · SubHub';
  const fn = LOADERS[t];
  _loadPageScripts(t, () => {
    if (_currentPage !== t) return;   // 脚本加载期间用户已切到别页，放弃旧页初始化
    let _handled = false;
    if (t === 'tasks') {
      // 懒加载意图：任务页脚本就绪后应用「待复核」筛选 / 打开指定任务详情抽屉
      if (window.__reviewIntent) {
        window.__reviewIntent = false;
        try {
          TASKFILTER = 'review';
          pressSync($$('#taskfilters .chip'), $$('#taskfilters .chip').find(x => x.dataset.s === 'review'));
        } catch (e) { console.error(e); }
      }
      if (window.__openJob) {
        const _jid = window.__openJob; window.__openJob = 0;
        if (typeof openJobDetail === 'function') { try { openJobDetail(_jid); _handled = true; } catch (e) { console.error(e); } }
      }
      if (window.__gotoTask) {
        const _gid = window.__gotoTask; window.__gotoTask = 0;
        if (typeof gotoTask === 'function') { try { gotoTask(_gid); _handled = true; } catch (e) { console.error(e); } }
      }
    }
    if (fn && !_handled) { try { fn(); } catch (e) { console.error(e); } }
  });
  // 离开订阅页：中止在途 meta / 海报 / 归档请求并停掉详情轮询，免得后台继续同步和重绘
  if (prev === 'subs' && t !== 'subs' && typeof subLeave === 'function') { try { subLeave(); } catch (e) {} }
  const sb = $('#sidebar'); if (sb) sb.classList.remove('open');
  syncSideToggle();
  // P3-51：用户导航（hash 变化）后把焦点移到页面标题，读屏会播报新页面名
  if (_navFocus) {
    _navFocus = false;
    if (title) { try { title.focus({preventScroll: true}); } catch (e) { try { title.focus(); } catch (e2) {} } }
  }
  window.scrollTo({top: 0, behavior: 'smooth'});
}

function moreMenu() {
  const items = [['discover', '发现'], ['media', '媒体库'], ['organize', '库整理'], ['diagnosis', '季结构诊断'], ['corrections', '纠偏记忆'], ['heal', '订阅自愈'], ['sources', '片源优选'], ['calendar', '追更日历'], ['inspect', '智能巡检'], ['reap', '回收站'], ['set', '设置']];
  openDrawer('更多功能', '<div class="more-list">' + items.map(([k, n]) =>
    `<button class="btn-mini" style="display:block;width:100%;margin:8px 0;text-align:left;padding:10px 12px" onclick="closeDrawer();goPage('${k}')">${esc(n)}</button>`
  ).join('') + '</div>');
}

function routeFromHash() {
  const t = (location.hash || '').replace(/^#\/?/, '') || 'dash';
  // P3-50：浏览器后退/前进切页时关掉详情抽屉，否则遮罩与 inert 仍覆盖已切换的页面
  if (typeof closeDrawer === 'function' && $('#drawerMask')) { try { closeDrawer(true); } catch (e) {} }
  _navFocus = _routed;
  _routed = true;
  showPage(t);
}

document.querySelectorAll('nav button').forEach(b => {
  b.onclick = () => { if (b.dataset.t === 'more') { if (window.moreMenu) moreMenu(); } else { goPage(b.dataset.t); } };
});
document.addEventListener('click', e => {
  const sb = $('#sidebar');
  if (sb && sb.classList.contains('open') && !e.target.closest('#sidebar') && !e.target.closest('#menuToggle')) { sb.classList.remove('open'); syncSideToggle(); }
});
window.addEventListener('hashchange', routeFromHash);

/* 左侧栏：桌面折叠为图标轨道，移动端保持抽屉；状态记在本地 */
const SIDE_KEY = 'subhub.sidebar.collapsed';
const appShell = document.querySelector('.app');
function isMobileNav() { return window.matchMedia('(max-width: 760px)').matches; }
function syncSideToggle() {
  const mt = $('#menuToggle');
  if (!mt || !appShell) return;
  // P3-47：移动端菜单的开合由 .sidebar.open 决定，不能沿用桌面折叠态（否则状态与实际相反）
  if (isMobileNav()) {
    const sb = $('#sidebar');
    const open = !!(sb && sb.classList.contains('open'));
    mt.setAttribute('aria-expanded', open ? 'true' : 'false');
    mt.setAttribute('aria-label', open ? '关闭菜单' : '打开菜单');
    mt.title = open ? '关闭菜单' : '打开菜单';
    mt.textContent = '☰';
    return;
  }
  const collapsed = appShell.classList.contains('side-collapsed');
  mt.setAttribute('aria-expanded', collapsed ? 'false' : 'true');
  mt.setAttribute('aria-label', collapsed ? '展开侧边栏' : '收起侧边栏');
  mt.title = collapsed ? '展开侧边栏' : '收起侧边栏';
  mt.textContent = collapsed ? '»' : '☰';
}
function setSideCollapsed(v) {
  if (!appShell) return;
  appShell.classList.toggle('side-collapsed', !!v);
  try { localStorage.setItem(SIDE_KEY, v ? '1' : '0'); } catch (e) {}
  syncSideToggle();
}
try { if (localStorage.getItem(SIDE_KEY) === '1' && appShell) appShell.classList.add('side-collapsed'); } catch (e) {}
syncSideToggle();
// 跨桌面/移动断点时菜单语义随之切换（P3-47）
window.addEventListener('resize', syncSideToggle);
document.querySelectorAll('nav button').forEach(b => {
  const label = (b.textContent || '').trim();
  if (label) { b.title = label; b.setAttribute('aria-label', label); }
});
const mt = $('#menuToggle');
if (mt) mt.onclick = () => {
  const sb = $('#sidebar');
  if (!sb) return;
  if (isMobileNav()) { sb.classList.toggle('open'); syncSideToggle(); }
  else setSideCollapsed(!(appShell && appShell.classList.contains('side-collapsed')));
};

/* 仪表盘 15s 轮询；页面不可见时不请求。（Phase B：tasks 刷新改由运行态中枢 subhub:runtime 事件驱动，不再单独 3s 轮询） */
setInterval(() => {
  if (document.hidden) return;
  if (_currentPage === 'dash') loadDash();
}, 1000 * 15);

/* 通知中心 + 桌面通知/声音 + 订阅进度轮询 */
let NOTIF_OPEN = false, NOTIFS = [], _NOTIF_SEEN = null;
function _notifOn() { try { return localStorage.getItem('subhub.notify') === '1'; } catch (e) { return false; } }
function toggleDesktopNotify() {
  if (_notifOn()) { try { localStorage.setItem('subhub.notify', '0'); } catch (e) {} toast('已关闭桌面通知'); if (NOTIF_OPEN) renderNotif(); return; }
  if (!('Notification' in window)) { toast('此浏览器不支持桌面通知', 'err'); return; }
  Notification.requestPermission().then(p => {
    if (p === 'granted') { try { localStorage.setItem('subhub.notify', '1'); } catch (e) {} toast('已开启桌面通知', 'ok'); }
    else toast('未授权桌面通知', 'err');
    if (NOTIF_OPEN) renderNotif();
  }).catch(() => toast('开启失败', 'err'));
}
function _beep() { try { const C = window.AudioContext || window.webkitAudioContext; if (!C) return; const ctx = new C(); const o = ctx.createOscillator(), g = ctx.createGain(); o.connect(g); g.connect(ctx.destination); o.type = 'sine'; o.frequency.value = 880; g.gain.value = 0.05; o.start(); o.stop(ctx.currentTime + 0.13); } catch (e) {} }
function _deskNotify(n) { try { if (!('Notification' in window) || Notification.permission !== 'granted') return; new Notification('SubHub · ' + ((n && n.level) || '通知'), { body: ((n && n.text) || '').slice(0, 120), tag: 'subhub' }); } catch (e) {} }
/* 通知 id 有两种形态：自增数字字符串，以及派生通知的 "j<job_id>"（见 api/subs_notify.py）。
   不能用 int() 归一：int("j1234")=0 会把派生通知和真实 id 0 混为一谈。统一按字符串比较。 */
function _notifIdStr(n) { return String((n && n.id != null) ? n.id : ''); }
async function loadNotif(silent) {
  try {
    const r = await api('/api/notifications', { timeout: 10000 });
    NOTIFS = (r && r.items) || [];
    const unread = (r && typeof r.unread === 'number') ? r.unread : NOTIFS.filter(x => !x.read).length;
    _syncNotifDot(unread);
    const ids = NOTIFS.map(_notifIdStr);
    if (_NOTIF_SEEN === null) { _NOTIF_SEEN = new Set(ids); }
    else {
      const fresh = NOTIFS.filter(x => !_NOTIF_SEEN.has(_notifIdStr(x)));
      ids.forEach(i => { if (i) _NOTIF_SEEN.add(i); });
      if (_NOTIF_SEEN.size > 2000) { _NOTIF_SEEN = new Set(ids); }
      if (fresh.length && _notifOn()) { _deskNotify(fresh[0]); _beep(); }
    }
    if (NOTIF_OPEN) renderNotif();
  } catch (e) {}
}
/* M-10：单条已读 + 按类型过滤 + 红点未读数 */
let _NOTIF_KIND = 'all';
function notifUnreadCount() { return NOTIFS.filter(x => !x.read).length; }
function _syncNotifDot(n) {
  const dot = $('#notifDot'); if (!dot) return;
  const u = (typeof n === 'number') ? n : notifUnreadCount();
  dot.classList.toggle('hidden', u === 0);
  dot.setAttribute('data-count', String(u));
  dot.title = u > 0 ? ('未读 ' + u + ' 条') : '';
  const bell = $('#notifBell');
  if (bell) bell.setAttribute('aria-label', u > 0 ? ('通知中心（未读 ' + u + ' 条）') : '通知中心');
}
async function notifReadOne(id) {
  // 必须透传原始 id：后端 subs_notify.py 识别 "j<job>" 派生通知；传 0 会被当成
  // mark_notifs_read() 全量已读且不可恢复。
  const key = String(id == null ? '' : id);
  if (!key) return;
  NOTIFS = NOTIFS.map(x => _notifIdStr(x) === key ? Object.assign({}, x, {read: 1}) : x);
  _syncNotifDot();
  renderNotif();
  try { await api('/api/notifications/read', {method: 'POST', body: JSON.stringify({id: key})}); } catch (e) {}
}
function notifSetKind(k) { _NOTIF_KIND = k || 'all'; renderNotif(); }
/* 把焦点放回面板内：优先指定元素，其次第一条未读，最后面板里第一个按钮 */
function _notifFocus(t) {
  const p = $('#notifPanel'); if (!p || p.classList.contains('hidden')) return;
  const el = t || p.querySelector('.notif-item.unread') || p.querySelector('button');
  if (el) { try { el.focus({preventScroll: true}); } catch (e) {} }
}
function renderNotif() {
  const p = $('#notifPanel'); if (!p) return;
  const on = _notifOn();
  const kinds = [];
  NOTIFS.forEach(n => { const k = n.kind || '其他'; if (kinds.indexOf(k) < 0) kinds.push(k); });
  const unread = notifUnreadCount();
  // 重绘会换掉全部节点：先记住焦点是否在面板内、是否停在筛选 chip 上，重绘后放回去，
  // 否则每 20s 自动刷新一次就把键盘焦点丢到 body。
  const act = document.activeElement;
  const hadFocus = !!(act && p.contains(act));
  const prevKind = (hadFocus && act.dataset) ? (act.dataset.kind || '') : '';
  let filterBar = '';
  if (kinds.length > 1) {
    const chip = (k, label) => '<button type="button" class="chip' + (_NOTIF_KIND === k ? ' on' : '') + '" data-kind="' + esc(k) + '" aria-pressed="' + (_NOTIF_KIND === k ? 'true' : 'false') + '" onclick="notifSetKind(this.dataset.kind)">' + esc(label) + '</button>';
    filterBar = '<div class="notif-filter chips" style="padding:6px 14px 0">' + chip('all', '全部') + kinds.map(k => chip(k, k)).join('') + '</div>';
  }
  const head = '<div class="notif-head">通知中心 <span class="small">' + NOTIFS.length + (unread ? ' · 未读 ' + unread : '') + '</span>' +
    '<button class="btn-mini" style="margin-left:auto" onclick="toggleDesktopNotify()" title="完成/失败时桌面通知+提示音">' + (on ? '🔔 桌面通知已开' : '🔕 开启桌面通知') + '</button></div>';
  const list = (_NOTIF_KIND === 'all') ? NOTIFS : NOTIFS.filter(n => (n.kind || '其他') === _NOTIF_KIND);
  if (!list.length) { p.innerHTML = head + filterBar + '<div class="empty">暂无通知</div>'; }
  else {
    p.innerHTML = head + filterBar + list.map(n => {
      const cls = 'notif-item ' + esc(n.level || '') + (n.read ? '' : ' unread');
      const inner = '<span class="ni-dot"></span><div class="ni-body"><div class="ni-t">' + esc(n.text) + '</div><div class="ni-time small">' + esc(ago(n.ts)) + (n.read ? '' : ' · 未读') + '</div></div>';
      // 未读项用 button：键盘可聚焦、回车可标记已读；已读项只是静态文本
      return n.read ? '<div class="' + cls + '">' + inner + '</div>'
        : '<button type="button" class="' + cls + '" data-ni="' + esc(_notifIdStr(n)) + '" aria-label="标记已读：' + attr(n.text) + '" onclick="notifReadOne(this.dataset.ni)" title="点击标记已读">' + inner + '</button>';
    }).join('');
  }
  if (hadFocus) _notifFocus(prevKind ? p.querySelector('.notif-filter [data-kind="' + CSS.escape(prevKind) + '"]') : null);
}
function closeNotif(restore) {
  const p = $('#notifPanel'), b = $('#notifBell'); if (!p || p.classList.contains('hidden')) return;
  const hadFocus = p.contains(document.activeElement);
  p.classList.add('hidden'); NOTIF_OPEN = false; _NOTIF_KIND = 'all';
  if (b) { b.setAttribute('aria-expanded', 'false'); if (restore && hadFocus) { try { b.focus(); } catch (e) {} } }
}
function toggleNotif() {
  const p = $('#notifPanel'), b = $('#notifBell'); if (!p) return;
  if (NOTIF_OPEN) { closeNotif(true); return; }
  NOTIF_OPEN = true;
  p.classList.remove('hidden');
  if (b) b.setAttribute('aria-expanded', 'true');
  renderNotif();
  // M-10：打开不再全量已读，逐条点击标记单条已读；红点反映真实未读数
  loadNotif();
  _notifFocus(null);
}
document.addEventListener('click', e => {
  const p = $('#notifPanel');
  if (p && !p.classList.contains('hidden') && !e.target.closest('#notifPanel') && !e.target.closest('#notifBell')) closeNotif(false);
});
document.addEventListener('keydown', e => {
  const p = $('#notifPanel');
  if (!p || p.classList.contains('hidden')) return;
  const ck = $('#cmdk');
  if (ck && !ck.classList.contains('hidden')) return;   // 命令面板在上，先让它处理
  if (e.key === 'Escape') { e.preventDefault(); closeNotif(true); }
  else if (e.key === 'Tab') {
    // 焦点还在铃铛上时按 Tab：直接进面板；已在面板内则循环
    if (!p.contains(document.activeElement)) { const f = focusables(p)[0]; if (f) { e.preventDefault(); f.focus(); } return; }
    trapFocus(p, e);
  }
});
setInterval(() => { if (!document.hidden) loadNotif(true); }, 20000);
loadNotif(true);


/* 主题：浅 / 深 / 自动（跟随系统） */
const THEME_KEY = 'subhub.theme';
function _sysLight() { try { return window.matchMedia('(prefers-color-scheme: light)').matches; } catch (e) { return false; } }
function themeMode() { try { var m = localStorage.getItem(THEME_KEY); return (m === 'light' || m === 'auto') ? m : 'dark'; } catch (e) { return 'dark'; } }
function _effectiveLight(mode) { return mode === 'light' || (mode === 'auto' && _sysLight()); }
function applyTheme(mode) {
  if (mode !== 'light' && mode !== 'auto') mode = 'dark';
  const light = _effectiveLight(mode);
  document.documentElement.classList.toggle('light', light);
  const b = $('#themeBtn');
  const label = mode === 'auto' ? '主题：自动（跟随系统）' : (light ? '主题：浅色' : '主题：深色');
  /* 图标由 CSS 按 data-icon 渲染 SVG（emoji 在无字体环境下会显示成豆腐块） */
  if (b) { b.dataset.icon = mode; b.setAttribute('aria-pressed', light ? 'true' : 'false'); b.title = label + '（点击切换）'; b.setAttribute('aria-label', label); }
}
function toggleTheme() {
  const order = ['dark', 'light', 'auto'];
  const cur = themeMode();
  const nxt = order[(order.indexOf(cur) + 1) % 3] || 'dark';
  try { localStorage.setItem(THEME_KEY, nxt); } catch (e) {}
  applyTheme(nxt);
  try { toast('主题：' + ({ dark: '深色', light: '浅色', auto: '自动（跟随系统）' }[nxt])); } catch (e) {}
}
try { applyTheme(themeMode()); } catch (e) { applyTheme('dark'); }
try { window.matchMedia('(prefers-color-scheme: light)').addEventListener('change', function () { if (themeMode() === 'auto') applyTheme('auto'); }); } catch (e) {}

/* 全局命令面板 ⌘K / Ctrl+K */
let CMDK_ITEMS = [], CMDK_IDX = 0, CMDK_PREV = null;
function _cmdkBuild(q) {
  q = (q || '').trim().toLowerCase();
  const items = [];
  const pages = (typeof PAGETITLE !== 'undefined') ? PAGETITLE : {};
  Object.keys(pages).forEach(t => items.push({ label: pages[t] + ' · 页面', hint: '跳转', ic: '→', run: () => goPage(t) }));
  const subs = (typeof SUBS !== 'undefined' && SUBS) ? SUBS : [];
  subs.forEach(x => {
    const nm = x.name || ('#' + x.id);
    const kw = String(x.keyword || '').toLowerCase();
    if (q && nm.toLowerCase().indexOf(q) < 0 && kw.indexOf(q) < 0) return;
    items.push({ label: nm, hint: '订阅 · ' + (x.category || '未分类'), ic: '📺', run: () => { closeCmdk(); goPage('subs'); whenPageReady('subs', () => detailSub(int(x.id))); } });
    items.push({ label: '预演 · ' + nm, hint: '聚合候选（不转存）', ic: '🔍', run: () => { closeCmdk(); goPage('subs'); whenPageReady('subs', () => panPlan(int(x.id))); } });
    items.push({ label: '执行 · ' + nm, hint: '补缺转存', ic: '▶', run: () => { closeCmdk(); goPage('subs'); whenPageReady('subs', () => runSub(int(x.id))); } });
    if (int(x.enabled) === 1) items.push({ label: '停止 · ' + nm, hint: '中断运行', ic: '⏹', run: () => { closeCmdk(); goPage('subs'); whenPageReady('subs', () => stopSub(int(x.id))); } });
  });
  if (q) return items.filter(it => it.label.toLowerCase().indexOf(q) >= 0 || it.hint.toLowerCase().indexOf(q) >= 0);
  return items;
}
function renderCmdk() {
  const box = $('#cmdkList'), inp = $('#cmdkInput'); if (!box) return;
  if (!CMDK_ITEMS.length) {
    box.innerHTML = '<div class="empty small" role="option" aria-selected="false" aria-disabled="true">无匹配项</div>';
    if (inp) inp.removeAttribute('aria-activedescendant');
    return;
  }
  // 列表是 listbox：焦点始终留在输入框，用 aria-activedescendant 指出当前项
  box.innerHTML = CMDK_ITEMS.slice(0, 40).map((it, i) =>
    '<div class="cmdk-item' + (i === CMDK_IDX ? ' on' : '') + '" role="option" id="cmdkOpt' + i + '" aria-selected="' + (i === CMDK_IDX ? 'true' : 'false') + '" onclick="cmdkRun(' + i + ')" onmouseenter="if(CMDK_IDX!==' + i + '){CMDK_IDX=' + i + ';renderCmdk()}"><span class="ci-ic">' + it.ic + '</span><span class="ci-l">' + esc(it.label) + '</span><span class="ci-h small">' + esc(it.hint) + '</span></div>'
  ).join('');
  if (inp) inp.setAttribute('aria-activedescendant', 'cmdkOpt' + CMDK_IDX);
  const on = box.querySelector('.cmdk-item.on');
  if (on && on.scrollIntoView) on.scrollIntoView({block: 'nearest'});
}
function cmdkFilter(v) { CMDK_ITEMS = _cmdkBuild(v); CMDK_IDX = 0; renderCmdk(); }
function cmdkKey(e) {
  if (e.key === 'ArrowDown') { e.preventDefault(); CMDK_IDX = Math.min(CMDK_IDX + 1, Math.min(CMDK_ITEMS.length, 40) - 1); renderCmdk(); }
  else if (e.key === 'ArrowUp') { e.preventDefault(); CMDK_IDX = Math.max(CMDK_IDX - 1, 0); renderCmdk(); }
  else if (e.key === 'Enter') { e.preventDefault(); cmdkRun(CMDK_IDX); }
  // stopPropagation：只关面板，不让同一次 Esc 再把下层的抽屉 / 对话框一并关掉
  else if (e.key === 'Escape') { e.preventDefault(); e.stopPropagation(); closeCmdk(); }
}
function cmdkRun(i) { const it = CMDK_ITEMS[i]; if (it && it.run) it.run(); }
function openCmdk() {
  const el = $('#cmdk'); if (!el) return;
  closeNotif(false);
  if (el.classList.contains('hidden')) CMDK_PREV = document.activeElement;
  el.classList.remove('hidden');
  setAppInert(true);   // 模态：面板打开期间应用不可聚焦，Tab 由下面的陷阱限制在面板内
  const inp = $('#cmdkInput'); if (inp) { inp.value = ''; try { inp.focus(); } catch (e) {} }
  CMDK_ITEMS = _cmdkBuild(''); CMDK_IDX = 0; renderCmdk();
}
function closeCmdk() {
  const el = $('#cmdk'); if (!el || el.classList.contains('hidden')) return;
  el.classList.add('hidden');
  // 抽屉 / 对话框仍开着时应用必须保持 inert，否则焦点会跑到遮罩后面
  if (!$('#drawerMask') && !document.querySelector('.dialog-mask')) setAppInert(false);
  const prev = CMDK_PREV; CMDK_PREV = null;
  if (prev && prev !== document.body && document.contains(prev) && !(prev.closest && prev.closest('[inert]'))) { try { prev.focus(); } catch (e) {} }
}
document.addEventListener('keydown', e => {
  const ck = $('#cmdk');
  const open = !!(ck && !ck.classList.contains('hidden'));
  if ((e.ctrlKey || e.metaKey) && (e.key === 'k' || e.key === 'K')) { e.preventDefault(); openCmdk(); }
  else if (open && e.key === 'Escape') { e.preventDefault(); closeCmdk(); }
  else if (open && e.key === 'Tab') trapFocus(ck.querySelector('.cmdk-box'), e);
});

routeFromHash();

/* v2.19.1 电影海报背景（趋势榜单随机 fanart，localStorage 6h 缓存） */
(function(){
  try{
    var KEY='subhub.fan', now=Date.now(), c=null;
    try{ c=JSON.parse(localStorage.getItem(KEY)||'null'); }catch(e){}
    function setFan(u){ if(u) document.documentElement.style.setProperty('--fan','url("'+String(u).replace(/["\\)\n\r]/g,'')+'")'); }
    if(c && c.url && (now-c.ts) < 6*3600*1000){ setFan(c.url); return; }
    // P2-02：裸 fetch 无超时会占用连接；backdrop 直接拼进 CSS url() 未转义可注入额外声明。
    // 这里加 AbortController 8s 超时，setFan 里剥掉引号/括号/换行防止逃出属性边界。
    var _ac=(typeof AbortController!=='undefined')?new AbortController():null;
    var _to=setTimeout(function(){ if(_ac) try{_ac.abort();}catch(e){} },8000);
    fetch(BASE + '/api/discover?kind=trending&page=1', _ac?{signal:_ac.signal}:{})
    .then(function(r){return r.json();}).then(function(d){
      clearTimeout(_to);
      var arr=((d&&(d.results||d.items))||[]).filter(function(x){return x && x.backdrop;});
      if(!arr.length) return;
      var pick=arr[Math.floor(Math.random()*arr.length)].backdrop;
      setFan(pick);
      try{ localStorage.setItem(KEY, JSON.stringify({url:pick,ts:Date.now()})); }catch(e){}
    }).catch(function(){ clearTimeout(_to); });
  }catch(e){}
})();

/* ===== P2-7 服务心跳（顶栏 pill 每 30s 拉 /api/metrics） ===== */
function setSvcState(ok, text) {
  const pill = document.getElementById('svcPill');
  const dot = document.getElementById('svcDot');
  const txt = document.getElementById('svcTxt');
  if (pill) { pill.classList.toggle('svc-bad', !ok); pill.classList.toggle('svc-ok', !!ok); }
  if (dot) dot.style.background = ok ? '' : '#ff5a5a';
  if (txt) txt.textContent = text;
  // 侧栏底部「服务运行中」同步心跳状态（空引用保护）
  const sDot = document.getElementById('sideDot');
  const sTxt = document.getElementById('sideTxt');
  if (sDot) sDot.style.background = ok ? '' : '#ff5a5a';
  if (sTxt) sTxt.textContent = ok ? '服务运行中' : '服务异常';
}
function fmtUptime(sec) {
  sec = Math.floor(sec || 0);
  const d = Math.floor(sec / 86400), h = Math.floor((sec % 86400) / 3600), m = Math.floor((sec % 3600) / 60);
  if (d > 0) return d + '天' + h + '小时';
  if (h > 0) return h + '小时' + m + '分';
  if (m > 0) return m + '分';
  return sec + '秒';
}
async function pingService() {
  try {
    const m = await api('/api/metrics', {timeout: 8000});
    const up = (m && Number(m.uptime)) || 0;
    setSvcState(true, up > 0 ? ('运行 ' + fmtUptime(up)) : '服务在线');
  } catch (e) { setSvcState(false, '服务异常'); }
}
pingService();
setInterval(() => { if (document.hidden) return; pingService(); }, 30000);

/* ===== Phase B P1-3 运行态中枢：单一 1.5s 快照轮询 + 事件广播 ===== */
function _applyRuntime(snap) {
  window.__RUNTIME = snap || {};
  const c = (snap && snap.counts) || {};
  const n = (Number(c.running) || 0) + (Number(c.queued) || 0) + (Number(c.stopping) || 0);
  const pill = document.getElementById('runPill');
  const txt = document.getElementById('runTxt');
  if (txt) {
    // D-15：显示真实 running/queued/stopping 明细
    var _parts = ['运行中 ' + (Number(c.running) || 0)];
    if (Number(c.queued) || 0) _parts.push('排队 ' + (Number(c.queued) || 0));
    if (Number(c.stopping) || 0) _parts.push('停止中 ' + (Number(c.stopping) || 0));
    txt.textContent = _parts.join(' · ');
  }
  if (pill) pill.classList.toggle('hidden', n <= 0);
  try { document.dispatchEvent(new CustomEvent('subhub:runtime', {detail: snap || {}})); } catch (e) {}
}
let _RT_INFLIGHT = false;
async function setRuntimePoll() {
  if (document.hidden) return;
  // P2-01：请求超时 4000ms > 轮询间隔 1500ms，若无守卫会叠加最多 ~3 个并发 /api/runtime，
  // 每个快照都 dispatchEvent('subhub:runtime') → 额外触发 loadTasks，造成任务列表抖动。
  if (_RT_INFLIGHT) return;
  _RT_INFLIGHT = true;
  try {
    const snap = await api('/api/runtime', {timeout: 4000});
    _applyRuntime(snap);
  } catch (e) {
    /* 静默：单次网络抖动下次轮询自会纠正，不清空浮层 */
  } finally {
    _RT_INFLIGHT = false;
  }
}
setRuntimePoll();
setInterval(setRuntimePoll, 1500);

/* ui.js — 页面切换 / 抽屉 / 对话框 / 分享预览 */
const PAGETITLE = {dash:'仪表盘',subs:'订阅',search:'资源',discover:'发现',media:'媒体库',organize:'库整理',tasks:'任务',reap:'本地清理',diagnosis:'季结构诊断',corrections:'纠偏记忆',heal:'订阅自愈',sources:'片源优选',calendar:'追更日历',inspect:'智能巡检',set:'设置'};
const PAGESUB = {
  dash:'订阅与任务总览', subs:'从 MoviePilot 同步订阅 · 管理网盘转存计划', search:'搜索 123 分享 · 转存与任务', discover:'TMDB 实时榜单 · 订阅请到 MoviePilot',
  media:'飞牛影视媒体墙 + 123 云盘文件', organize:'按 TMDB 审计与整理 123 媒体库', tasks:'实时任务与运行日志', reap:'本地热缓存清理',
  diagnosis:'TMDB 与库内季集结构比对 · season_map 建议', corrections:'人工集号纠偏记录 · 季图建议', heal:'错集、重复集、越界集号检查与修复计划',
  sources:'候选打分、渠道健康与优选偏好', calendar:'开播感知调度 · 本周追更与逾期缺集', inspect:'订阅、季结构、纠偏、任务、片源与磁盘巡检 · 异常清单与一键处理', set:'账号、云盘源与连接'
};

function goPage(t) {
  if (location.hash === '#/' + t) { if (window.showPage) showPage(t); return; }
  location.hash = '#/' + t;
}
/* 待复核下钻：tasks.js 为懒加载脚本；脚本未就绪时先记意图，boot.js 载入任务页脚本后应用 review 筛选 */
function goReview() {
  window.__reviewIntent = true;
  goPage('tasks');
}
const LOADERS = {
  dash: () => loadDash(), subs: () => loadSubs(), search: () => {}, discover: () => { if (window.loadDiscover) loadDiscover(); },
  media: () => loadMedia(), organize: () => loadOrganize(), tasks: () => loadTasks(), reap: () => loadReap(),
  diagnosis: () => dxLoadSubs(), corrections: () => loadCorrections(), heal: () => loadHeal(),
  sources: () => loadSourcePick(), calendar: () => loadCalendar(), inspect: () => loadInspection(), set: () => loadSet()
};

function focusables(el) {
  return [...el.querySelectorAll('a[href],button,input,select,textarea,[tabindex]:not([tabindex="-1"])')]
    .filter(x => !x.disabled && x.offsetParent !== null);
}
function trapFocus(container, e) {
  if (!container || e.key !== 'Tab') return;
  const items = focusables(container);
  if (!items.length) { e.preventDefault(); return; }
  const first = items[0], last = items[items.length - 1];
  if (e.shiftKey && document.activeElement === first) { e.preventDefault(); last.focus(); }
  else if (!e.shiftKey && document.activeElement === last) { e.preventDefault(); first.focus(); }
}
function setAppInert(on) {
  const app = document.querySelector('.app');
  if (!app) return;
  if (on) app.setAttribute('inert', '');
  else app.removeAttribute('inert');
}

/* 右侧抽屉：遮罩 + ESC + Tab 焦点循环 + 滚动锁定 + 关闭后恢复焦点 */
let _lastFocus = null;
let _drawerKey = null;
function openDrawer(title, html, opts) {
  opts = opts || {};
  if ($('#drawerMask')) closeDrawer(true);
  _lastFocus = document.activeElement;
  const mask = document.createElement('div');
  mask.id = 'drawerMask';
  /* center=true：居中浮层（适合表单），默认仍是右侧抽屉。 */
  mask.className = 'drawer-mask' + (opts.center ? ' center' : '');
  mask.innerHTML = `<div class="drawer" role="dialog" aria-modal="true" aria-labelledby="drawerTitle">
    <div class="drawer-head"><div><h3 id="drawerTitle">${esc(title)}</h3>${opts.sub ? `<div class="small">${esc(opts.sub)}</div>` : ''}</div><button class="drawer-close" data-close="1" aria-label="关闭">✕</button></div>
    <div class="drawer-body${opts.bodyClass ? ' ' + opts.bodyClass : ''}">${html}</div>
    ${opts.footer ? `<div class="form-actions drawer-foot">${opts.footer}</div>` : ''}
  </div>`;
  document.body.appendChild(mask);
  document.body.style.overflow = 'hidden';
  setAppInert(true);
  const dialog = mask.querySelector('.drawer');
  _drawerKey = e => {
    if (e.key === 'Escape') { e.preventDefault(); closeDrawer(); }
    else if (e.key === 'Tab') trapFocus(dialog, e);
  };
  document.addEventListener('keydown', _drawerKey);
  mask.addEventListener('click', e => {
    if (e.target === mask || e.target.closest('[data-close]')) closeDrawer();
  });
  requestAnimationFrame(() => mask.classList.add('open'));
  setTimeout(() => { const b = mask.querySelector('.drawer-close'); if (b) b.focus(); }, 50);
}
function closeDrawer(immediate) {
  const d = $('#drawerMask');
  if (!d) return;
  d.classList.remove('open');
  if (immediate) d.remove();
  else setTimeout(() => { if (d.parentNode) d.remove(); }, 220);
  document.body.style.overflow = '';
  setAppInert(false);
  if (_drawerKey) { document.removeEventListener('keydown', _drawerKey); _drawerKey = null; }
  if (_lastFocus && _lastFocus.focus) { try { _lastFocus.focus(); } catch (e) {} }
  _lastFocus = null;
}

/* 通用对话框：替代原生 confirm/prompt，自动带焦点陷阱和焦点恢复 */
let _dialog = null;
function openDialog(opts) {
  opts = opts || {};
  return new Promise(resolve => {
    if (_dialog) { try { _dialog.close(null); } catch (e) {} }
    const prev = document.activeElement;
    const app = document.querySelector('.app');
    const appWasInert = !!(app && app.hasAttribute('inert'));
    if (app) app.setAttribute('inert', '');
    const kind = opts.kind || 'confirm';
    const mask = document.createElement('div');
    mask.className = 'dialog-mask';
    mask.innerHTML = `<div class="dialog" role="dialog" aria-modal="true" aria-labelledby="dlgTitle">
      <h3 id="dlgTitle">${esc(opts.title || '请确认')}</h3>
      <p class="dialog-msg">${esc(opts.message || '')}</p>
      ${kind === 'prompt' ? `<input class="dialog-input" type="text" value="${esc(opts.value || '')}" aria-label="${esc(opts.title || '输入')}">` : ''}
      <div class="form-actions"><button class="ghost" data-dialog-cancel>${esc(opts.cancelText || '取消')}</button><button class="act ${opts.danger ? 'danger' : ''}" data-dialog-ok>${esc(opts.confirmText || '继续')}</button></div>
    </div>`;
    document.body.appendChild(mask);
    document.body.style.overflow = 'hidden';
    const dialog = mask.querySelector('.dialog');
    const input = mask.querySelector('.dialog-input');
    const ok = mask.querySelector('[data-dialog-ok]');
    let done = false;
    const finish = val => {
      if (done) return;
      done = true;
      document.removeEventListener('keydown', key);
      mask.classList.remove('open');
      setTimeout(() => mask.remove(), 160);
      document.body.style.overflow = '';
      if (app) { if (appWasInert) app.setAttribute('inert', ''); else app.removeAttribute('inert'); }
      _dialog = null;
      if (prev && prev.focus) { try { prev.focus(); } catch (e) {} }
      resolve(val);
    };
    const key = e => {
      if (e.key === 'Escape') { e.preventDefault(); finish(kind === 'prompt' ? null : false); }
      else if (e.key === 'Tab') trapFocus(dialog, e);
    };
    _dialog = {close: finish};
    document.addEventListener('keydown', key);
    mask.addEventListener('click', e => { if (e.target === mask) finish(kind === 'prompt' ? null : false); });
    mask.querySelector('[data-dialog-cancel]').onclick = () => finish(kind === 'prompt' ? null : false);
    ok.onclick = () => finish(kind === 'prompt' ? input.value : true);
    if (input) input.addEventListener('keydown', e => { if (e.key === 'Enter') finish(input.value); });
    requestAnimationFrame(() => mask.classList.add('open'));
    setTimeout(() => { const el = input || ok; if (el) el.focus(); if (input) input.select(); }, 40);
  });
}
function confirmDialog(message, opts) {
  return openDialog(Object.assign({title:'请确认', message, kind:'confirm', confirmText:'继续', cancelText:'取消'}, opts || {}));
}
function promptDialog(message, value, opts) {
  return openDialog(Object.assign({title:'请输入', message, kind:'prompt', value:value || '', confirmText:'确定', cancelText:'取消'}, opts || {}));
}

function setSubView(v) { SUBVIEW = v; renderSubs(); }
/* 单选按钮组（筛选 / 视图 / 模式）：切换 .on 的同时同步 aria-pressed，读屏才能听出当前选中项 */
function pressSync(nodes, onEl) {
  (nodes || []).forEach(x => { const on = x === onEl; x.classList.toggle('on', on); x.setAttribute('aria-pressed', on ? 'true' : 'false'); });
}

/* 分享内容预览；pickable=true 时由调用方接收勾选 rel 列表 */
async function showPreview(sc, rc, opts) {
  opts = opts || {};
  const pickable = !!opts.pickable;
  openDrawer(opts.title || '分享内容预览', '<div class="empty">解析中…（文件夹会临时转存后列举）</div>', {
    sub: opts.sub || '',
    footer: `<button class="ghost" data-close="1">取消</button>${opts.actionLabel ? `<button class="act" id="pvact" disabled>${esc(opts.actionLabel)}</button>` : ''}`
  });
  const body = $('#drawerMask .drawer-body');
  const act = $('#pvact');
  // Phase5：锁定本次抽屉的节点身份。60s 解析期间用户可能关闭/换抽屉，
  // 结果只能写入仍存活且属于自己的 body/act，否则丢弃——避免写入脱离 DOM 的死节点。
  const _myBody = body;
  const _alive = () => (_myBody && document.body.contains(_myBody) && _myBody === $('#drawerMask .drawer-body'));
  const _myAct = act;
  try {
    const r = await api(`/api/pan/share/list?shareCode=${encodeURIComponent(sc)}&receiveCode=${encodeURIComponent(rc || '')}&depth=3`, {timeout: 60000});
    if (!_alive()) return;
    if (!r || !r.success) {
      body.innerHTML = `<div class="notice warn">解析失败，未开启转存：${esc((r && r.error) || '未知错误')}</div>`;
      return;
    }
    const tree = r.tree || [];
    if (!tree.length) body.innerHTML = '<div class="empty">（空分享）</div>';
    else if (pickable) {
      let h = `<p class="small">共 ${tree.length} 项${r.truncated ? '（已截断）' : ''} · 勾选要保存的剧集/文件；同名已存在的会自动跳过</p><div class="preview-tree">`;
      tree.forEach(n => {
        const rel = n.rel || n.name, pad = `padding-left:${n.depth * 18}px`;
        h += `<label class="pvnode" style="${pad}"><input type="checkbox" class="${n.isDir ? 'pvdir' : 'pvck'}" data-rel="${attr(rel)}" ${n.isDir ? '' : 'checked'}> <span class="nm ${n.isDir ? 'pvdir' : ''}">${n.isDir ? '📁' : '🎬'} ${esc(n.name)}</span>${n.size ? `<span class="sz">${fmtSize(n.size)}</span>` : ''}</label>`;
      });
      body.innerHTML = h + '</div>';
      body.querySelectorAll('.pvdir').forEach(chk => chk.addEventListener('change', () => {
        const b = chk.dataset.rel.replace(/\/$/, '');
        body.querySelectorAll('.pvck').forEach(c => { if (c.dataset.rel === b || c.dataset.rel.startsWith(b + '/')) c.checked = chk.checked; });
      }));
    } else {
      body.innerHTML = `<p class="small">共 ${tree.length} 项${r.truncated ? '（已截断）' : ''}</p><div class="preview-tree">` +
        tree.map(n => `<div class="pvnode" style="padding-left:${n.depth * 18}px"><span class="nm ${n.isDir ? 'pvdir' : ''}">${n.isDir ? '📁' : '🎬'} ${esc(n.name)}</span>${(!n.isDir && n.size) ? `<span class="sz">${fmtSize(n.size)}</span>` : ''}</div>`).join('') + '</div>';
    }
    if (_myAct && document.body.contains(_myAct)) {
      _myAct.disabled = false;
      _myAct.onclick = async () => {
        let picks = null;
        if (pickable) {
          picks = [...body.querySelectorAll('.pvck:checked')].map(x => x.dataset.rel);
          if (!picks.length) { toast('请至少勾选一项'); return; }
        }
        setBusy(_myAct, true, '处理中…');
        try { if (opts.onAction) await opts.onAction(picks); closeDrawer(); }
        catch (e) { toast('操作失败：' + e.message, 'err'); setBusy(_myAct, false); }
      };
    }
  } catch (e) {
    if (_alive()) body.innerHTML = `<div class="notice warn">出错，未开启转存：${esc(e.message)}</div>`;
  }
}

/* ===== Phase3 F3-1 统一三态助手 =====
   stateView(el, o)
   el: 元素或选择器字符串（若为 <tbody> 自动用 <tr><td colspan> 包裹，兼容表格）
   o = { loading, empty, error, retry, text }
     - error  : 错误文案 + 重试按钮（点击调 o.retry）
     - loading: 加载中骨架（转圈 + 「加载中…」）
     - empty  : 空态文案
   纯函数、无外部依赖（仅用全局 esc）。 */
function stateView(el, o) {
  o = o || {};
  const node = (typeof el === 'string') ? document.querySelector(el) : el;
  if (!node) return;
  let html = '';
  if (o.error) {
    const msg = o.text || (typeof o.error === 'string' ? o.error : '加载失败');
    html = `<div class="empty err stateview">⚠ ${esc(msg)}${o.retry ? ' <button type="button" class="ghost btn-mini sv-retry">重试</button>' : ''}</div>`;
  } else if (o.loading) {
    html = `<div class="stateview sv-loading" role="status" aria-busy="true"><span class="sv-spin"></span>${esc(o.text || '加载中…')}</div>`;
  } else if (o.empty != null && o.empty !== false) {
    html = `<div class="empty stateview">${esc(typeof o.empty === 'string' ? o.empty : (o.text || '暂无数据'))}</div>`;
  } else if (o.text != null) {
    html = `<div class="stateview">${esc(o.text)}</div>`;
  } else {
    return;
  }
  if (node.tagName === 'TBODY') {
    const tbl = node.closest('table');
    const cols = tbl ? tbl.querySelectorAll('thead tr:first-child th').length : 0;
    node.innerHTML = `<tr><td colspan="${cols || 8}">${html}</td></tr>`;
  }
  else node.innerHTML = html;
  if (o.error && o.retry) {
    const b = node.querySelector('.sv-retry');
    if (b) b.addEventListener('click', () => { try { o.retry(); } catch (e) {} });
  }
}

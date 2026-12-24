/* api.js — 通用工具：API / 转义 / 格式化 / 状态 */
const $ = s => document.querySelector(s);
const $$ = s => [...document.querySelectorAll(s)];
const CATS = ["国漫","日番","国产剧","欧美剧","日韩剧","纪录片","演唱会","华语电影","外语电影","动画电影"];

const BASE = location.pathname.startsWith('/app/') ? location.pathname.replace(/\/$/,'') : '';
const API_TIMEOUT = 20000;

function abortError(message) {
  const e = new Error(message || '请求已取消');
  e.name = 'AbortError';
  return e;
}

/* 统一请求：超时、手动取消、HTTP 错误、非 JSON、空响应都给出可读错误 */
async function api(path, opt) {
  opt = opt || {};
  const headers = Object.assign({'Accept':'application/json'}, opt.headers || {});
  if (opt.body && !headers['Content-Type']) headers['Content-Type'] = 'application/json';
  const external = opt.signal || null;
  const ctrl = new AbortController();
  let timedOut = false;
  const timeout = opt.timeout == null ? API_TIMEOUT : Number(opt.timeout);
  const timer = timeout > 0 ? setTimeout(() => { timedOut = true; ctrl.abort(); }, timeout) : 0;
  const abortExternal = () => ctrl.abort();
  if (external) {
    if (external.aborted) ctrl.abort();
    else external.addEventListener('abort', abortExternal, {once:true});
  }
  const fetchOpt = Object.assign({}, opt, {headers, signal: ctrl.signal});
  delete fetchOpt.timeout;
  let res, text;
  try {
    res = await fetch(BASE + path, fetchOpt);
    // E-5：body 读取纳入超时窗口——原实现 fetch 头到达即清 timer，若服务端迟迟不发 body
    // 会永久挂起。这里在 timer 仍生效时读完 body；abort 会同时中止 fetch 与 body 流。
    try { text = await res.text(); }
    catch (e) {
      if (e && e.name === 'AbortError') {
        if (timedOut) throw new Error('请求超时（' + Math.round(timeout / 1000) + ' 秒）');
        throw abortError();
      }
      throw new Error('读取响应失败：' + e.message);
    }
  } catch (e) {
    if (e && e.name === 'AbortError') {
      if (timedOut) throw new Error('请求超时（' + Math.round(timeout / 1000) + ' 秒）');
      throw abortError();
    }
    if (e && /^(读取响应失败|请求超时)/.test(e.message)) throw e;
    throw new Error('网络连接失败：' + e.message);
  } finally {
    if (timer) clearTimeout(timer);
    if (external) external.removeEventListener('abort', abortExternal);
  }
  let data = null;
  if (text) {
    try { data = JSON.parse(text); } catch (e) {
      throw new Error('接口返回不是 JSON（HTTP ' + res.status + '）：' + text.slice(0, 160));
    }
  }
  if (!res.ok) {
    // D5-P2：401/403 统一提示会话失效，避免只抛一个生硬的 HTTP 状态码。
    if (res.status === 401 || res.status === 403) {
      const msg = (data && (data.error || data.message)) || '会话已失效，请刷新页面重新登录';
      throw new Error(msg);
    }
    const msg = (data && (data.error || data.message)) || ('HTTP ' + res.status);
    throw new Error(msg);
  }
  return data;
}

function toast(msg, type) {
  const t = $('#toast');
  if (!t) return;
  t.textContent = String(msg == null ? '' : msg);
  t.className = 'toast show' + (type ? ' ' + type : '');
  clearTimeout(t._timer);
  t._timer = setTimeout(() => t.classList.remove('show'), 3200);
}

function esc(s) {
  return String(s == null ? '' : s)
    .replace(/&/g,'&amp;').replace(/</g,'&lt;').replace(/>/g,'&gt;')
    .replace(/"/g,'&quot;').replace(/'/g,'&#39;');
}
const attr = esc;
/* 共享转义助手（原在 subs.js）：onclick 内嵌 JS 字符串参数；media/organize 等懒加载页也依赖 */
function attrJS(s) {
  // 用于 onclick="fn('...')" 这类 JS 字符串参数：先做 JS 转义，再做 HTML 属性转义。
  // 不能直接用 esc/attr：HTML 解析器会把 &#39; 解码回 '，从而破坏 JS 字符串。
  return esc(String(s == null ? '' : s)
    .replace(/\\/g, '\\\\')
    .replace(/'/g, "\\'")
    .replace(/\r/g, '\\r')
    .replace(/\n/g, '\\n')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029'));
}

/* 共享分类识别助手（原在 search.js）：搜索页与订阅表单共用 */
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


function clip(s, n) {
  s = String(s == null ? '' : s);
  n = n || 80;
  return s.length > n ? s.slice(0, n) + '…' : s;
}
function int(v) {
  const n = parseInt(v, 10);
  return isFinite(n) ? n : 0;
}

const STATUS_LABEL = {
  done:'完成', ok:'成功', uptodate:'已最新', running:'运行中', dry:'预演',
  stopping:'停止中', stopped:'已停止', interrupted:'已中断',
  skip:'跳过', skipped:'跳过', cancelled:'已取消', nosource:'无可用源',
  no_reuse:'无 123 哈希', no_episode:'未识别集号',
  noreuse:'无 123 哈希', noepisode:'未识别集号', partial:'部分完成',
  infra:'环境异常', sourceerror:'源站异常',
  fail:'失败', error:'异常', pending:'待运行', queued:'排队中', timeout:'超时'
};
const STATUS_CLASS = {
  done:'b-ok', ok:'b-ok', uptodate:'b-ok', running:'b-r', dry:'b-r',
  stopping:'b-r', stopped:'b-w', interrupted:'b-x',
  // R5E-04：T6 起 job 会出现 skipped / cancelled（db._STAGE_BY_STATUS 已映射），
  // 前端缺映射时徽标显示英文原文且被计入 pending。
  skip:'b-r', skipped:'b-r', cancelled:'b-w', nosource:'b-w',
  no_reuse:'b-w', no_episode:'b-w',
  noreuse:'b-w', noepisode:'b-w', partial:'b-w', infra:'b-x', sourceerror:'b-w',
  fail:'b-x', error:'b-x', timeout:'b-x',
  pending:'b-r', queued:'b-r'
};
function normStatus(s) {
  s = String(s == null ? '' : s).trim();
  if (s === 'no_reuse') return 'noreuse';
  if (s === 'no_episode') return 'noepisode';
  return s;
}
function statusLabel(s) { s = normStatus(s); return STATUS_LABEL[s] || s || '未知'; }
function statusClass(s) { return STATUS_CLASS[normStatus(s)] || ''; }
function badge(s) {
  s = normStatus(s);
  return `<span class="badge ${statusClass(s)}">${esc(statusLabel(s))}</span>`;
}

function fmtSize(n) {
  n = Number(n || 0);
  if (n >= 1099511627776) return (n / 1099511627776).toFixed(2) + ' TB';
  if (n >= 1073741824) return (n / 1073741824).toFixed(2) + ' GB';
  if (n >= 1048576) return (n / 1048576).toFixed(1) + ' MB';
  if (n >= 1024) return (n / 1024).toFixed(1) + ' KB';
  return n + ' B';
}
function fmtTime(s) {
  if (!s) return '—';
  return String(s).replace('T',' ').replace(/\.\d+$/,'').slice(0,19);
}
function ago(s) {
  if (!s) return '—';
  const t = new Date(String(s).replace(' ','T')).getTime();
  if (!isFinite(t)) return String(s);
  const sec = Math.max(0, Math.floor((Date.now() - t) / 1000));
  if (sec < 60) return sec + ' 秒前';
  if (sec < 3600) return Math.floor(sec / 60) + ' 分钟前';
  if (sec < 86400) return Math.floor(sec / 3600) + ' 小时前';
  return Math.floor(sec / 86400) + ' 天前';
}

function jobsTable(js, opts) {
  opts = opts || {};
  if (!js || !js.length) return '<div class="empty">暂无任务</div>';
  return `<div class="table-wrap"><table class="jobs-table"><thead><tr><th>时间</th><th>类型</th><th>目标</th><th>状态</th><th>信息</th></tr></thead><tbody>` +
    // P3-48：保留 tr 的 row 语义（读屏仍可「第几行/列头」导航），只加 tabindex + Enter/空格打开
    js.map(j => `<tr data-job="${esc(j.id)}" class="job-row" tabindex="0" title="按 Enter 查看任务详情" onclick="openJobDetail(${Number(j.id)})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openJobDetail(${Number(j.id)});}">
      <td class="mono nowrap" data-label="时间">${esc(fmtTime(j.ts))}</td>
      <td data-label="类型"><span class="tag">${esc(j.kind || '')}</span></td>
      <td class="ellipsis" data-label="目标">${esc(j.target || '')}</td>
      <td data-label="状态">${badge(j.status)}</td>
      <td class="small ellipsis" data-label="信息">${esc(clip(j.message, 90))}</td>
    </tr>`).join('') + `</tbody></table></div>`;
}

function setBusy(btn, busy, text) {
  if (!btn) return;
  if (busy) {
    // D5-P2：幂等——重复 busy=true 不覆盖已保存的原始 innerHTML，避免恢复时丢掉原内容。
    if (btn._html == null) btn._html = btn.innerHTML;
    btn.disabled = true;
    btn.classList.add('is-loading');
    btn.setAttribute('aria-busy', 'true');
    if (text) btn.textContent = text;
  } else {
    btn.disabled = false;
    btn.classList.remove('is-loading');
    btn.removeAttribute('aria-busy');
    if (btn._html != null) { btn.innerHTML = btn._html; btn._html = null; }
  }
}

/* tasks.js — 任务中心：统计、筛选、自动刷新、可视化详情 */
let TASKS = [];
let TASKFILTER = 'all';
let TASK_REQ = 0, TASK_CTRL = null;
/* M10：服务端分页游标（before_id）+ 是否还有下一页 + 加载更多互斥 */
let TASK_CURSOR = null, TASK_HAS_MORE = false, TASK_MORE_BUSY = false;
const TASK_PAGE_SIZE = 50;

/* Phase B：运行态中枢事件驱动刷新（仅任务页且 counts 变化才重载，替代原 3s 轮询） */
let _RT_COUNTS_SIG = '', _RT_PROG_SIG = '', _RT_LAST_LOAD = 0, _RT_TIMER = null;
const TASK_RT_MIN_GAP = 5000;   // 两次静默重载的最小间隔（毫秒）
function _rtStateSig(snap) {
  const c = (snap && snap.counts) || {};
  return (c.running || 0) + '/' + (c.queued || 0) + '/' + (c.stopping || 0) + '#' + ((snap && snap.jobs_sig) || '');
}
/* P2-23：静默重载节流——最多每 5s 一次；间隔内的状态变化合并成一次尾随刷新。 */
function taskRuntimeReload() {
  if (_RT_TIMER) return;
  const wait = TASK_RT_MIN_GAP - (Date.now() - _RT_LAST_LOAD);
  if (wait <= 0) { _RT_LAST_LOAD = Date.now(); loadTasks(true); return; }
  _RT_TIMER = setTimeout(() => {
    _RT_TIMER = null;
    if (typeof _currentPage === 'undefined' || _currentPage !== 'tasks') return;
    _RT_LAST_LOAD = Date.now(); loadTasks(true);
  }, wait);
}
document.addEventListener('subhub:runtime', function (e) {
  if (typeof _currentPage === 'undefined' || _currentPage !== 'tasks') return;
  // D-16：counts 之外再纳入 jobs_sig（最近 job 的 status/stage/message 版本），
  // counts 不变但某任务状态/信息变化时也能轻量刷新。
  const csig = _rtStateSig(e && e.detail);
  // R5E-02：转存运行期只更新 progress（moved/total），job 行内容不变——这种情况不再整表重载，
  // 只就地改各行进度条（taskPatchProgress），避免 1.5s 级的全量刷新。
  const psig = (e && e.detail && e.detail.progress_sig) || '';
  if (psig !== _RT_PROG_SIG) { _RT_PROG_SIG = psig; taskPatchProgress(); }
  if (csig === _RT_COUNTS_SIG) return;
  _RT_COUNTS_SIG = csig;
  taskRuntimeReload();
});

/* ---- 渠道 / 类型元信息 ---- */
const TASK_CH_META = {
  quark:   { label: '夸克',   color: '#a78bfa' },
  baidu:   { label: '百度',   color: '#60a5fa' },
  xunlei:  { label: '迅雷',   color: '#38bdf8' },
  '123':   { label: '123',    color: '#f5b544' },
  aliyun:  { label: '阿里',   color: '#fb923c' },
  uc:      { label: 'UC',     color: '#34d399' },
  '115':   { label: '115',    color: '#f472b6' },
  guangya: { label: '光雅',   color: '#22d3ee' },
  magnet:  { label: '磁力',   color: '#94a3b8' },
  mobile:  { label: '移动',   color: '#c084fc' },
  other:   { label: '其他',   color: '#64748b' }
};
const TASK_KIND_META = {
  pan_run:      { label: '订阅补全', icon: '⇩', color: '#22d3ee', bg: 'rgba(34,211,238,.14)', bd: 'rgba(34,211,238,.34)' },
  pan_transfer: { label: '转存',     icon: '⇄', color: '#a78bfa', bg: 'rgba(167,139,250,.14)', bd: 'rgba(167,139,250,.34)' },
  reap_apply:   { label: '文件清理', icon: '✦', color: '#34d399', bg: 'rgba(52,211,153,.14)', bd: 'rgba(52,211,153,.34)' },
  reap_scan:    { label: '清理扫描', icon: '◇', color: '#34d399', bg: 'rgba(52,211,153,.12)', bd: 'rgba(52,211,153,.30)' },
  reap_purge:   { label: '回收站清空', icon: '✕', color: '#f87171', bg: 'rgba(248,113,113,.14)', bd: 'rgba(248,113,113,.34)' },
  xunlei_dl:    { label: '迅雷下载', icon: '⇣', color: '#38bdf8', bg: 'rgba(56,189,248,.14)', bd: 'rgba(56,189,248,.34)' },
  xunlei_import:{ label: '迅雷入库', icon: '⇧', color: '#818cf8', bg: 'rgba(129,140,248,.14)', bd: 'rgba(129,140,248,.34)' },
  xunlei_offline:{ label: 'CD2离线', icon: '☁', color: '#38bdf8', bg: 'rgba(56,189,248,.14)', bd: 'rgba(56,189,248,.34)' },
  xunlei_magnet:{ label: '磁力下载', icon: '⇊', color: '#22d3ee', bg: 'rgba(34,211,238,.14)', bd: 'rgba(34,211,238,.34)' },
  xunlei_trash_clean:{ label: '回收站清洗', icon: '⌫', color: '#f87171', bg: 'rgba(248,113,113,.14)', bd: 'rgba(248,113,113,.34)' },
  download:     { label: '下载',     icon: '⭳', color: '#38bdf8', bg: 'rgba(56,189,248,.12)', bd: 'rgba(56,189,248,.30)' },
  parse:        { label: '解析',     icon: '⌕', color: '#fbbf24', bg: 'rgba(251,191,36,.12)', bd: 'rgba(251,191,36,.30)' },
  strm:         { label: 'STRM 生成', icon: '⌗', color: '#22d3ee', bg: 'rgba(34,211,238,.12)', bd: 'rgba(34,211,238,.30)' },
  settings_save:{ label: '设置保存', icon: '⚙', color: '#94a3b8', bg: 'rgba(148,163,184,.12)', bd: 'rgba(148,163,184,.30)' },
  cloud_delete: { label: '云删除',   icon: '⌦', color: '#f87171', bg: 'rgba(248,113,113,.12)', bd: 'rgba(248,113,113,.30)' },
  sub_cycle:    { label: '订阅循环', icon: '↻', color: '#22d3ee', bg: 'rgba(34,211,238,.12)', bd: 'rgba(34,211,238,.30)' },
  strm_run:     { label: 'STRM 执行', icon: '⌗', color: '#22d3ee', bg: 'rgba(34,211,238,.12)', bd: 'rgba(34,211,238,.30)' },
  category_paths:{ label: '分类路径', icon: '▤', color: '#fbbf24', bg: 'rgba(251,191,36,.12)', bd: 'rgba(251,191,36,.30)' }
};
function taskKindMeta(k){ return TASK_KIND_META[k] || { label: '其他任务', icon: '•', color: '#93a1b6', bg: 'rgba(147,161,182,.14)', bd: 'rgba(147,161,182,.32)' }; }
function taskChMeta(k){ return TASK_CH_META[k] || { label: k || '?', color: '#64748b' }; }

/* 状态 → 筛选分组。前端 chip、本地筛选与下推给后端的 status 列表共用这一张表，
   避免两处口径漂移；未登记的状态归入 other。 */
const TASK_STATUS_GROUP = {
  queued: 'queued', pending: 'queued',
  running: 'running', stopping: 'running',
  fail: 'fail', error: 'fail', timeout: 'fail', interrupted: 'fail',
  done: 'done', ok: 'done', uptodate: 'done',
  partial: 'partial',   // M-18：部分完成独立，不并入 done
  stopped: 'stopped', cancelled: 'stopped',    // M-18：已停止独立，不再并入 skip；R5E-04 补 cancelled
  skip: 'skip', skipped: 'skip', nosource: 'skip'
};
function taskStatusKey(s) {
  return Object.prototype.hasOwnProperty.call(TASK_STATUS_GROUP, s) ? TASK_STATUS_GROUP[s] : 'other';
}

/* ---- 结果解析（容错：message 可能是完整/被截断的 JSON，也可能是纯文本）---- */
function taskParse(j) {
  const out = { det: {}, msg: String(j.message || ''), mj: null, hasMsgJson: false };
  let det = j.detail;
  if (typeof det === 'string') { try { det = JSON.parse(det); } catch (e) { det = null; } }
  out.det = (det && typeof det === 'object') ? det : {};
  const m = out.msg.trim();
  const looksJson = m.startsWith('{') || /"(deleted_files|deleted_dirs|protected_files|protected_dirs|dry_run|report)"\s*:/.test(m);
  if (looksJson) {
    out.hasMsgJson = true;
    try { out.mj = JSON.parse(m); }
    catch (e) {
      // message 被截断：提取关键数字/字符串字段
      const o = {};
      const num = k => { const r = m.match(new RegExp('"' + k + '"\\s*:\\s*(-?\\d+)')); if (r) o[k] = Number(r[1]); };
      ['deleted_files','deleted_dirs','protected_files','protected_dirs','skipped'].forEach(num);
      const str = (k) => { const r = m.match(new RegExp('"' + k + '"\\s*:\\s*"([^"]*)"')); if (r) o[k] = r[1]; };
      ['root','report'].forEach(str);
      const b = m.match(/"dry_run"\s*:\s*(true|false)/); if (b) o.dry_run = (b[1] === 'true');
      out.mj = o;
    }
  }
  return out;
}

/* 从任务推导可视化指标 / 条形 / 缺集 */
function taskVisual(j) {
  const p = taskParse(j);
  const d = p.det || {};
  const km = taskKindMeta(j.kind);
  const v = { kind: j.kind, kindLabel: km.label, km, det: d, mj: p.mj, msg: p.msg, hasMsgJson: p.hasMsgJson,
              metrics: [], bars: [], ranking: [], missing: [], error: '', note: '' };
  if (j.status === 'fail' || j.status === 'error' || j.status === 'timeout') v.error = p.msg || '任务失败';
  if (j.kind === 'pan_run') {
    const n = k => Number(d[k]);
    const existing = isFinite(n('existing_count')) ? n('existing_count') : null;
    const moved = isFinite(n('moved_count')) ? n('moved_count') : null;
    const skipped = isFinite(n('skipped_count')) ? n('skipped_count') : null;
    const missing = isFinite(n('missing_count')) ? n('missing_count') : null;
    if (existing !== null) v.metrics.push({ label: '库内已有', value: existing, tone: '' });
    if (moved !== null)    v.metrics.push({ label: '本次移动', value: moved, tone: moved > 0 ? 'ok' : '' });
    if (skipped !== null)  v.metrics.push({ label: '跳过已存', value: skipped, tone: '' });
    if (missing !== null)  v.metrics.push({ label: '仍缺集数', value: missing, tone: missing > 0 ? 'warn' : 'ok' });
    if (isFinite(n('shares_count'))) v.metrics.push({ label: '分享数', value: n('shares_count'), tone: '' });
    const st = d.stats || {};
    Object.keys(st).forEach(k => {
      const cnt = Number(st[k]) || 0;
      if (cnt > 0) v.bars.push({ key: k, label: taskChMeta(k).label, color: taskChMeta(k).color, value: cnt });
    });
    v.bars.sort((a, b) => b.value - a.value);
    const rank = Array.isArray(d.ranking) ? d.ranking : [];
    v.ranking = rank.map(r => ({
      title: r.title || r.shareCode || '(未知)',
      channel: r.channel || '',
      valid: r.valid !== false && !r.err,
      err: r.err || '',
      match: (typeof r.title_match === 'number') ? r.title_match : null
    }));
    const sm = Array.isArray(d.still_missing) ? d.still_missing : [];
    const cm = Array.isArray(d.coverage_missing) ? d.coverage_missing : [];
    v.missing = (sm.length ? sm : cm).map(x => String(x));
    if (!v.missing.length && Array.isArray(d.moved_labels) && d.moved_labels.length) {
      v.note = '本次移动：' + d.moved_labels.slice(0, 12).join('、');
    }
  } else if (j.kind === 'reap_apply') {
    const mj = p.mj || {};
    const add = (label, key, tone) => { if (isFinite(Number(mj[key]))) v.metrics.push({ label: label, value: Number(mj[key]), tone: tone || '' }); };
    add('删除文件', 'deleted_files', Number(mj.deleted_files) > 0 ? 'warn' : '');
    add('删除目录', 'deleted_dirs', Number(mj.deleted_dirs) > 0 ? 'warn' : '');
    add('保护文件', 'protected_files', '');
    add('保护目录', 'protected_dirs', '');
    add('跳过', 'skipped', '');
    if (mj.dry_run === true) v.note = '预演模式（未实际删除）';
    if (mj.root) v.note = (v.note ? v.note + ' · ' : '') + '范围 ' + mj.root;
  } else if (j.kind === 'xunlei_dl' || j.kind === 'xunlei_import' || j.kind === 'xunlei_offline' || j.kind === 'xunlei_magnet') {
    if (d.url) v.note = '链接：' + d.url;
    if (d.phase) v.metrics.push({ label: '阶段', value: d.phase, tone: d.phase === 'done' ? 'ok' : '' });
    if (isFinite(Number(d.progress))) v.metrics.push({ label: '进度', value: Number(d.progress) + '%', tone: Number(d.progress) >= 100 ? 'ok' : '' });
    if (isFinite(Number(d.file_count))) v.metrics.push({ label: '文件数', value: Number(d.file_count), tone: Number(d.file_count) > 0 ? 'ok' : '' });
    if (d.target) v.note = (v.note ? v.note + ' · ' : '') + '目标 ' + d.target;
  } else if (!v.metrics.length) {
    // 兜底：detail 里挑数字字段
    Object.keys(d).forEach(k => {
      if (typeof d[k] === 'number' && /count|total|files|dirs|moved|skipped|missing|existing/.test(k)) {
        v.metrics.push({ label: k, value: d[k], tone: '' });
      }
    });
  }
  return v;
}

/* 本地汇总（仅统计展示出来的任务，文件清理类已过滤） */
function _taskBlankSummary() {
  return { total: 0, running: 0, queued: 0, fail: 0, done: 0, pending: 0, skipped: 0, stopped: 0, partial: 0, review: 0 };
}
function _taskTally(s, key, n) {
  if (key === 'queued') s.queued += n;
  else if (key === 'running') s.running += n;
  else if (key === 'fail') s.fail += n;
  else if (key === 'done') s.done += n;
  else if (key === 'skip') s.skipped += n;
  else if (key === 'stopped') s.stopped += n;
  else if (key === 'partial') s.partial += n;
  else s.pending += n;
}
function taskSummary(jobs) {
  const s = _taskBlankSummary();
  jobs.forEach(j => {
    if (Number(j.review) === 1) s.review++;   // P2-4：待复核独立计数（与状态正交）
    _taskTally(s, taskStatusKey(j.status), 1);
  });
  s.total = jobs.length;
  return s;
}
/* 服务端全表计数（/api/tasks 的 counts）→ chip 数字，口径与 taskSummary 一致；
   拿不到 counts 时回退到已加载页的本地汇总。 */
let TASK_COUNTS = null;
function taskCountsSummary(c) {
  if (!c || !c.by_status) return null;
  const s = _taskBlankSummary();
  Object.keys(c.by_status).forEach(st => {
    const n = Number(c.by_status[st]) || 0;
    s.total += n;
    _taskTally(s, taskStatusKey(st), n);
  });
  s.review = Number(c.review) || 0;
  return s;
}
function taskStatsNow() { return taskCountsSummary(TASK_COUNTS) || taskSummary(TASKS); }

/* 筛选下推：按当前 chip 附加 status/review 参数，由服务端对全表过滤并分页，
   避免「失败任务不在最近 50 条内就筛不出来」。 */
function taskListUrl() {
  // summary=0：后端不再为这次请求分页扫全表算 summary（前端只用 counts）
  let url = '/api/tasks?limit=' + TASK_PAGE_SIZE + '&summary=0';
  if (TASKFILTER === 'review') url += '&review=1';
  else if (TASKFILTER !== 'all') {
    const sts = Object.keys(TASK_STATUS_GROUP).filter(k => TASK_STATUS_GROUP[k] === TASKFILTER);
    if (sts.length) url += '&status=' + sts.join(',');
  }
  return url;
}
function taskFilterMatch(j) {
  if (TASKFILTER === 'all') return true;
  if (TASKFILTER === 'review') return Number(j.review) === 1;   // P2-4：待复核筛选
  return taskStatusKey(j.status) === TASKFILTER;
}

function renderTaskStats(sum) {
  // 不再单列大卡片：把各项数量直接嵌到筛选 chip 上
  const el = $('#taskfilters');
  if (!el) return;
  sum = sum || {};
  const map = { all: sum.total, running: sum.running, queued: sum.queued, fail: sum.fail, skip: sum.skipped, stopped: sum.stopped, partial: sum.partial, done: sum.done, review: sum.review };
  $$('#taskfilters .chip').forEach(ch => {
    const k = ch.dataset.s;
    if (!ch.dataset.label) ch.dataset.label = ch.textContent.trim();
    const n = map[k];
    const zero = (n === 0 && k !== 'all');
    ch.innerHTML = esc(ch.dataset.label) + (n != null ? ` <b class="${zero ? 'z' : ''}">${n}</b>` : '');
  });
}

/* 列表行的迷你可视化条（各云候选 Top4） */
function miniBars(bars, maxN) {
  if (!bars.length) return '';
  const top = bars.slice(0, maxN || 4);
  const max = Math.max.apply(null, top.map(b => b.value).concat([1]));
  return `<div class="minibars">` + top.map(b =>
    `<span class="mbar"><i style="width:${Math.max(6, Math.round(b.value / max * 46))}px;background:${b.color}"></i><em>${esc(b.label)}</em><b>${b.value}</b></span>`
  ).join('') + `</div>`;
}

let _TASK_SIG = '';   // F5-2：内容签名缓存
/* T-01：pan_run 实时 moved/total（消费运行态中枢快照 window.__RUNTIME.progress） */
function taskProgHtml(j) {
  if (!j || j.kind !== 'pan_run') return '';
  const _rt = (typeof window !== 'undefined' && window.__RUNTIME && window.__RUNTIME.progress) || {};
  const _pr = _rt[j.sid] || _rt[String(j.sid)] || null;
  return (_pr && Number(_pr.total) > 0)
    ? `<div class="jprog"><span class="jp-bar"><i style="width:${Math.min(100, Math.round((Number(_pr.moved)||0) * 100 / (Number(_pr.total)||1)))}%"></i></span><span class="jp-num">${Number(_pr.moved)||0}/${Number(_pr.total)||0}${_pr.phase ? ' · ' + esc(String(_pr.phase)) : ''}</span></div>`
    : '';
}
/* P2-23：运行态只有进度变化时，就地改各行进度条，不重载列表 */
function taskPatchProgress() {
  const box = $('#joblist'); if (!box) return;
  const byId = {};
  TASKS.forEach(j => { byId[Number(j.id)] = j; });
  box.querySelectorAll('.jobrow[data-job-id]').forEach(el => {
    const j = byId[Number(el.dataset.jobId)];
    const cur = el.querySelector('.jprog');
    if (!j || !cur) return;   // 新出现的进度条交给下一次列表刷新
    const html = taskProgHtml(j);
    if (!html) { cur.remove(); return; }
    if (cur.outerHTML !== html) cur.outerHTML = html;
  });
}
/* P3-44：任务详情轮询只替换本行。若该行已不满足当前筛选（如「运行中」筛下的任务已结束），
   退回整表重绘，保证列表口径与筛选一致。 */
function taskPatchRow(id) {
  const j = TASKS.find(x => Number(x.id) === Number(id));
  const el = document.querySelector('.jobrow[data-job-id="' + Number(id) + '"]');
  if (!j || !el || !taskFilterMatch(j)) { renderTasks(); return; }
  const html = jobRowHTML(j);
  if (el.outerHTML !== html) el.outerHTML = html;
}
/* R4-E P1-7：签名原来用 message.length，等长改写（如「转存中…」→「转存完成」同长度）
   永远不触发重绘；改为内容摘要（djb2 + 长度），与后端 runtime.py 的 md5 摘要意图一致。 */
function _sigHash(s) {
  s = String(s == null ? '' : s);
  let h = 5381;
  for (let i = 0; i < s.length; i++) h = ((h << 5) + h + s.charCodeAt(i)) | 0;
  return h + ':' + s.length;
}
function renderTasks() {
  const list = TASKS.filter(taskFilterMatch);
  if (!$('#joblist')) return;
  if (!list.length) { _TASK_SIG = ''; stateView('#joblist', {empty: TASKFILTER === 'all' ? '暂无任务' : '没有匹配的任务'}); return; }
  // P2-19：签名需包含 detail/review/ts，否则 jobStartPoll 只更新 detail（行内指标/条形/
  // 命名待修复/待复核标记）时上面 sig 相同会早退，行内信息永不刷新。
  // R5E-02：行内进度条读的是 window.__RUNTIME.progress，签名必须带上它，否则
  // 进度变化但 job 行内容不变时 sig 相同 → 早退不重绘。
  const _rtSig = (typeof window !== 'undefined' && window.__RUNTIME && window.__RUNTIME.progress) || {};
  const sig = TASKFILTER + '#' + TASKS.length + '#' + TASK_CURSOR + '#' + (TASK_HAS_MORE ? 1 : 0) + '#' + TASKS.map(j => {
    const _d = taskVisual(j).det || {};
    const _pr = (j.kind === 'pan_run') ? (_rtSig[j.sid] || _rtSig[String(j.sid)] || null) : null;
    const _fp = (j.review ? 'r' : '') + '|' + (j.ts || '') + '|'
      + (Array.isArray(_d.rename_failed) ? _d.rename_failed.length : (_d.rename_failed ? 1 : 0)) + '|'
      + (Array.isArray(_d.channels) ? _d.channels.length : 0) + '|'
      + ((Number(_d.moved) || 0) + '/' + (Number(_d.total) || 0)) + '|'
      + (_pr ? ((Number(_pr.moved) || 0) + '/' + (Number(_pr.total) || 0) + ':' + (_pr.phase || '')) : '');
    return j.id + ':' + j.status + ':' + _sigHash(j.message) + ':' + _fp;
  }).join('|');
  if (sig === _TASK_SIG) return;   // F5-2：内容无变化则跳过重绘
  _TASK_SIG = sig;
  const shown = list;                       // M10：TASKS 已是按页加载的集合，直接展示
  const more = TASK_HAS_MORE ? 1 : 0;
  $('#joblist').innerHTML = shown.map(jobRowHTML).join('') + (more > 0 ? `<div class="jobmore"><button class="ghost" onclick="taskMore()">加载更多</button></div>` : '');
}
/* P3-44：单行渲染独立成函数——任务详情轮询只就地替换本行，不再整表重建（避免滚动跳动/闪烁） */
function jobRowHTML(j) {
    const v = taskVisual(j);
    const isRun = j.kind === 'pan_run';
    const _progHtml = taskProgHtml(j);
    // 迷你指标（最多 3 个）
    const pills = v.metrics.slice(0, isRun ? 4 : 3).map(m =>
      `<span class="mpill ${m.tone || ''}">${esc(m.label)}<b>${esc(String(m.value))}</b></span>`).join('');
    const errLine = v.error ? `<div class="jerr">⚠ ${esc(clip(v.error, 120))}</div>` : '';
    // v2.26.0 R2：123 重命名失败可见（detail.rename_failed）
    const _rfRaw = (v.det && v.det.rename_failed) || null;
    const _rf = Array.isArray(_rfRaw) ? _rfRaw : (_rfRaw ? [_rfRaw] : []);
    const renameLine = _rf.length
      ? `<div class="jerr" title="${esc(_rf.join('；'))}">⚠ <b>命名待修复</b>${_rf.slice(0, 2).map(x => ' · ' + esc(clip(String(x), 80))).join('')}${_rf.length > 2 ? ' · …' : ''}</div>`
      : '';
    // 文案：reap_apply 若 message 是 JSON，则折叠成人类可读摘要
    let subTxt = v.msg;
    if (j.kind === 'reap_apply' && v.hasMsgJson) {
      const mj = v.mj || {};
      subTxt = '删除 ' + (mj.deleted_files || 0) + ' 文件 / ' + (mj.deleted_dirs || 0) + ' 目录'
        + (Number(mj.protected_files || 0) + Number(mj.protected_dirs || 0) > 0
            ? ' · 保护 ' + (Number(mj.protected_files || 0) + Number(mj.protected_dirs || 0)) : '')
        + (mj.dry_run ? ' · 预演' : '')
        + (mj.root ? ' · ' + mj.root : '');
    }
    const sub = v.error ? '' : `<div class="jmeta">${esc(clip(subTxt, 140))}</div>`;
    const bars = (isRun && !v.error) ? miniBars(v.bars, 4) : '';
    const chN = (v.det && Array.isArray(v.det.channels)) ? v.det.channels.length : 0;
    const chanChip = chN ? `<span class="mpill chan" title="点击查看分通道跳过原因">跳过原因 <b>${chN} 通道</b></span>` : '';
    const tgt = (j.target && j.target !== 'reap') ? ' ' + esc(j.target) : '';
    // 可访问性：role=button 的可访问名称取 aria-label，行内文字不会被朗读。
    // 名称须带上类型、目标、状态与失败摘要，否则读屏只能听到「查看任务详情 #id」。
    const ariaTxt = '任务 #' + Number(j.id) + ' · ' + v.kindLabel
      + (j.target && j.target !== 'reap' ? ' · ' + String(j.target) : '')
      + ' · ' + statusLabel(j.status)
      + (v.error ? ' · 失败：' + clip(v.error, 60) : '')
      + (_rf.length ? ' · 命名待修复 ' + _rf.length + ' 项' : '')
      + (Number(j.review) === 1 ? ' · 待复核' : '')
      + ' · 查看详情';
    return `<div class="jobrow click" data-job-id="${Number(j.id)}" tabindex="0" role="button" aria-label="${esc(ariaTxt)}" onclick="openJobDetail(${Number(j.id)})" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();openJobDetail(${Number(j.id)});}">
      <div class="jk" style="background:${v.km.bg};border-color:${v.km.bd};color:${v.km.color}">${v.km.icon}</div>
      <div class="jt">
        <div class="jtitle"><span class="jkind" style="color:${v.km.color};border-color:${v.km.bd};background:${v.km.bg}">${esc(v.kindLabel)}</span>${tgt}</div>
        ${sub}${errLine}${renameLine}
        ${(pills || chanChip) ? `<div class="mpills">${pills}${chanChip}</div>` : ''}
        ${bars}${_progHtml}
      </div>
      <div class="jright">${badge(j.status)}<div class="jtime">${esc(ago(j.ts))}</div><div class="jdur">${esc(jobDuration(j))}</div></div>
    </div>`;
}
async function taskMore() {
  if (TASK_MORE_BUSY || !TASK_HAS_MORE) return;   // M10：请求下一批（服务端 before_id 游标）
  // Phase5：代次守卫——loadTasks 整体替换 TASKS 期间，旧分页结果不得追回到新列表。
  const _gen = (window._taskListGen = (window._taskListGen || 0) + 1);
  TASK_MORE_BUSY = true;
  try {
    let url = taskListUrl();
    if (TASK_CURSOR != null) url += '&before_id=' + TASK_CURSOR;
    const r = await api(url, {timeout: 20000});
    // 列表已被 loadTasks 重新加载（代次变化 或 TASKS 首屏已变）→ 丢弃本次追加
    if (_gen !== window._taskListGen) return;
    const add = (r && r.jobs) || [];
    const seen = new Set(TASKS.map(j => Number(j.id)));
    add.forEach(j => { const id = Number(j.id); if (!seen.has(id)) { TASKS.push(j); seen.add(id); } });
    if (add.length) TASK_CURSOR = Number(add[add.length - 1].id);
    TASK_HAS_MORE = add.length >= TASK_PAGE_SIZE;
    if (r && r.counts) TASK_COUNTS = r.counts;
    _TASK_SIG = ''; renderTaskStats(taskStatsNow()); renderTasks();
  } catch (e) { toast('加载更多失败：' + e.message, 'err'); }
  finally { TASK_MORE_BUSY = false; }
}
function fmtDur(sec) {
  sec = Math.max(0, Math.floor(sec));
  if (sec < 60) return sec + 's';
  const m = Math.floor(sec / 60); if (m < 60) return m + 'm';
  const h = Math.floor(m / 60); return h + 'h' + (m % 60 ? (m % 60) + 'm' : '');
}
function jobDuration(j) {
  const ts = Number(j.ts) || 0;
  if (!ts || !jobIsActive(j)) return '';
  const now = Math.floor(Date.now() / 1000);
  const start = ts > 1e12 ? Math.floor(ts / 1000) : ts;
  return '已运行 ' + fmtDur(now - start);
}
function goReview() {
  goPage('tasks');
  TASKFILTER = 'review';
  pressSync($$('#taskfilters .chip'), $$('#taskfilters .chip').find(x => x.dataset.s === 'review'));
  loadTasks(true);
}

async function gotoTask(id) {
  id = Number(id) || 0;
  if (!id) { goPage('tasks'); return; }
  TASKFILTER = 'all';
  pressSync($$('#taskfilters .chip'), $$('#taskfilters .chip').find(x => x.dataset.s === 'all'));
  goPage('tasks');
  await loadTasks(true);
  const idx = TASKS.findIndex(j => Number(j.id) === id);
  if (idx < 0) { toast('任务 #' + id + ' 暂不在任务列表', 'warn'); return; }
  renderTasks();
  requestAnimationFrame(() => {
    const el = document.querySelector('.jobrow[data-job-id="' + id + '"]');
    if (el) {
      el.scrollIntoView({behavior:'smooth', block:'center'});
      el.classList.add('flash');
      setTimeout(() => el.classList.remove('flash'), 2600);
    } else {
      toast('任务 #' + id + ' 暂不在任务列表（可能已清理或分页未覆盖）', 'warn');
    }
  });
}

let TASK_LOADED_FILTER = null;   // 最近一次成功加载（含缓存命中）的筛选
/* P3-54：任务页顶部状态行（role=status）：首次加载态与静默刷新失败都在页面内可见 */
function taskNote(t) {
  const el = $('#tasknote'); if (!el) return;
  t = t || '';
  if (el.textContent === t) return;
  el.textContent = t;
  el.hidden = !t;
}
async function loadTasks(silent) {
  const my = ++TASK_REQ;
  // Phase5：整体重载列表 → 递增分页代次，令在途的 taskMore 追加作废
  window._taskListGen = (window._taskListGen || 0) + 1;
  // 这次加载会带回此刻的运行态：记下时间与状态签名，避免刚进页又被同一份快照触发一次重载
  _RT_LAST_LOAD = Date.now();
  _RT_COUNTS_SIG = _rtStateSig(typeof window !== 'undefined' ? window.__RUNTIME : null);
  try {
    const _c = Cache.get('tasks', 3600000);
    // 缓存只存「全部」首屏；带筛选时不拿它顶数（否则会显示上一次筛选的子集）
    if (TASKFILTER === 'all' && Array.isArray(_c) && _c.length && !TASKS.length) { TASKS = _c; TASK_LOADED_FILTER = TASKFILTER; renderTaskStats(taskStatsNow()); renderTasks(); }
  } catch (e) {}
  // P3-54：首次进入且无缓存时先给加载态，避免看到空卡片分不清「加载中/无任务/故障」
  if (!TASKS.length && !silent) { _TASK_SIG = ''; stateView('#joblist', {loading: true, text: '正在加载任务…'}); }
  if (TASK_CTRL) TASK_CTRL.abort();
  TASK_CTRL = new AbortController();
  try {
    const r = await api(taskListUrl(), {signal: TASK_CTRL.signal, timeout: 20000});
    if (my !== TASK_REQ) return;
    // M08：reap_apply/reap_purge 纳入任务列表（不再过滤 reap_apply）；M10：首屏按 limit 分页
    const fresh = (r.jobs || []);
    // P2-35：静默刷新且用户已「加载更多」时，只换首屏、保留已加载的旧页，
    // 否则每次运行态变化都会把列表重置回第一页、滚动位置丢失。
    if (silent && TASK_LOADED_FILTER === TASKFILTER && fresh.length && TASKS.length > fresh.length) {
      const cut = Math.min.apply(null, fresh.map(j => Number(j.id)));
      TASKS = fresh.concat(TASKS.filter(j => Number(j.id) < cut));
    } else {
      TASKS = fresh;
    }
    TASK_CURSOR = TASKS.length ? Number(TASKS[TASKS.length - 1].id) : null;
    TASK_HAS_MORE = fresh.length >= TASK_PAGE_SIZE;
    try { if (TASKFILTER === 'all') Cache.set('tasks', fresh); } catch (e) {}
    TASK_COUNTS = (r && r.counts) || null;
    TASK_LOADED_FILTER = TASKFILTER;
    taskNote('');
    renderTaskStats(taskStatsNow());
    renderTasks();
  } catch (e) {
    if (e.name === 'AbortError') return;
    if (my !== TASK_REQ) return;
    // E-1：加载失败清空内容签名，避免下次成功返回内容与旧签名相同时 renderTasks 早退不重绘。
    _TASK_SIG = '';
    // P3-54：静默刷新失败在页面内提示（不弹 toast，避免运行态轮询每 5s 刷屏）
    if (silent) { if (TASKS.length) taskNote('刷新失败，显示上次数据：' + e.message); return; }
    if (TASKS.length && TASK_LOADED_FILTER === TASKFILTER) {
      // P2-31：已有同一筛选的列表快照：保留，只提示刷新失败
      toast('刷新失败，当前显示缓存数据：' + e.message, 'warn');
      return;
    }
    toast('任务加载失败：' + e.message, 'err');
    stateView('#joblist', {error: e, retry: () => loadTasks(), text: '任务加载失败：' + e.message});
  }
}

function setTaskFilter(f, el) {
  TASKFILTER = f;
  pressSync($$('#taskfilters .chip'), el);
  // 筛选下推服务端：已加载页里有匹配就先按新筛选渲染，否则显示加载态；随后拉该筛选的全表首页
  if (TASKS.some(taskFilterMatch)) renderTasks();
  else { _TASK_SIG = ''; stateView('#joblist', {loading: true}); }
  loadTasks();
}

/* ---- 详情抽屉：可视化面板 ---- */
function metricCards(metrics) {
  if (!metrics || !metrics.length) return '';
  return `<div class="viz-grid">` + metrics.map(m =>
    `<div class="viz-metric ${m.tone || ''}"><div class="vm-l">${esc(m.label)}</div><div class="vm-v">${esc(String(m.value))}</div></div>`
  ).join('') + `</div>`;
}

function barChart(bars) {
  if (!bars || !bars.length) return '';
  const max = Math.max.apply(null, bars.map(b => b.value).concat([1]));
  return `<div class="viz-sec-t">候选来源分布</div><div class="bar-chart">` + bars.map(b =>
    `<div class="bar-row"><span class="bar-label">${esc(b.label)}</span>
      <span class="bar-track"><i style="width:${Math.max(3, Math.round(b.value / max * 100))}%;background:${b.color}"></i></span>
      <span class="bar-val">${b.value}</span></div>`
  ).join('') + `</div>`;
}

function rankTable(rows) {
  if (!rows || !rows.length) return '';
  const valid = rows.filter(r => r.valid).length;
  const body = rows.slice(0, 12).map(r =>
    `<div class="rank-row"><span class="rk-dot ${r.valid ? 'ok' : 'bad'}"></span>
      <span class="rk-title" title="${esc(r.title)}">${esc(clip(r.title, 46))}</span>
      <span class="rk-ch">${esc(r.channel || '')}</span>
      <span class="rk-tag ${r.valid ? 'ok' : 'bad'}">${r.valid ? '可用' : esc(clip(r.err || '失效', 18))}</span>
    </div>`).join('');
  return `<div class="viz-sec-t">候选排行 · 共 ${rows.length} 条，可用 ${valid} 条${rows.length > 12 ? '（显示前 12）' : ''}</div>
    <div class="rank-table">${body}</div>`;
}

function missingChips(missing) {
  if (!missing || !missing.length) return '';
  const head = missing.slice(0, 40).map(x => `<span class="chip miss-chip">${esc(x)}</span>`).join('');
  const more = missing.length > 40 ? `<span class="chip miss-chip">…等 ${missing.length} 项</span>` : '';
  return `<div class="viz-sec-t">仍缺 / 未覆盖（${missing.length}）</div><div class="chips">${head}${more}</div>`;
}

function chanTable(ch) {
  if (!Array.isArray(ch) || !ch.length) return '';
  const rows = ch.map(c => {
    const searched = (c.searched == null) ? '—' : String(c.searched);
    const usable = (c.usable == null) ? '—' : String(c.usable);
    const tone = Number(c.usable) > 0 ? 'ok' : 'bad';
    return `<div class="chan-row">
      <span class="chan-name">${esc(c.label || c.key || '')}</span>
      <span class="chan-num">搜到 <b>${esc(searched)}</b></span>
      <span class="chan-num">可用 <b class="${tone}">${esc(usable)}</b></span>
      <span class="chan-note" title="${esc(c.note || '')}">${esc(clip(c.note || '', 60))}</span>
    </div>`;
  }).join('');
  return `<div class="viz-sec-t">分通道明细 · 共 ${ch.length} 条通道</div><div class="chan-table">${rows}</div>`;
}

function rawBlock(rawObj, rawText) {
  let txt;
  try { txt = rawObj ? JSON.stringify(rawObj, null, 2) : String(rawText || ''); } catch (e) { txt = String(rawText || ''); }
  return `<details class="raw-details"><summary>原始数据</summary><pre class="mono output-box">${esc(txt)}</pre></details>`;
}

/* M-22：任务详情抽屉 —— 组装主体 + 底部操作（重试/停止/去订阅），运行中自动轮询刷新 */
let _JOB_TIMER = null, _JOB_DETAIL_ID = null;
function jobIsActive(j) {
  const st = String((j && j.status) || '');
  return st === 'running' || st === 'pending' || st === 'queued' || st === 'stopping';
}
function jobDrawerParts(j) {
  const v = taskVisual(j);
  let headTarget = j.target || '—';
  if ((!j.target || j.target === 'reap') && v.mj && v.mj.root) headTarget = v.mj.root;
  const head = `<div class="viz-head">
      <div class="viz-status">${badge(j.status)}</div>
      <div class="viz-headmeta"><span>目标</span><b>${esc(headTarget)}</b></div>
      <div class="viz-headmeta"><span>时间</span><b>${esc(fmtTime(j.ts))}</b></div>
    </div>`;
  const errBox = v.error ? `<div class="notice warn">⚠ ${esc(v.error)}</div>` : '';
  const noteBox = v.note ? `<div class="notice">${esc(v.note)}</div>` : '';
  const msgBox = (!v.error && v.msg && !v.hasMsgJson) ? `<div class="notice">${esc(v.msg)}</div>` : '';
  const logBox = `<div class="viz-sec-t">运行日志</div><pre class="mono output-box jlog">${esc(v.msg || '（无消息）')}</pre>`;
  const timeBox = `<div class="small" style="margin:4px 0 8px;color:var(--mut2)">开始 ${esc(fmtTime(j.ts))}${jobDuration(j) ? ' · ' + esc(jobDuration(j)) : ''}</div>`;
  const sections = timeBox + logBox + chanTable((v.det && v.det.channels) || null) + metricCards(v.metrics) + barChart(v.bars) + rankTable(v.ranking) + missingChips(v.missing);
  const raw = rawBlock(Object.keys(v.det || {}).length ? v.det : v.mj, v.msg);
  const body = head + errBox + msgBox + noteBox + sections + raw;
  const active = jobIsActive(j);
  const isPan = j.kind === 'pan_run';
  const sid = Number(j.sid || 0);
  let footer = '';
  if (Number(j.review) === 1) {
    footer += `<button class="act" onclick="openReviewEditor(${Number(j.id)})">进入复核</button>`;
  }
  if (isPan && sid) {
    if (String(j.status) === 'stopping') footer += `<button class="ghost" disabled>停止中…</button>`;
    else footer += active
      ? `<button class="ghost" onclick="jobStop(${Number(j.id)})">停止</button>`
      : `<button class="ghost" onclick="jobRetry(${Number(j.id)})">重试</button>`;
  }
  const isPt = j.kind === 'pan_transfer';
  if (isPt) {
    if (String(j.status) === 'stopping') footer += `<button class="ghost" disabled>停止中…</button>`;
    else if (active) footer += `<button class="ghost" onclick="jobPanTransferStop(${Number(j.id)})">停止</button>`;
  }
  const isXl = j.kind === 'xunlei_dl' || j.kind === 'xunlei_import' || j.kind === 'xunlei_offline' || j.kind === 'xunlei_magnet';
  if (isXl) {
    if (String(j.status) === 'stopping') footer += `<button class="ghost" disabled>停止中…</button>`;
    else if (active) footer += `<button class="ghost" onclick="jobXunleiStop(${Number(j.id)})">停止</button>`;
    else if (j.kind === 'xunlei_dl' || j.kind === 'xunlei_offline' || j.kind === 'xunlei_magnet') {
      const _du = (v.det && (v.det.url || (v.det.detail && v.det.detail.url))) || '';
      const _tu = /^(https?:|magnet:|ed2k:|thunder:)/i.test(String(j.target || '')) ? String(j.target || '') : '';
      if (_du || _tu) footer += `<button class="ghost danger" onclick="jobXunleiRetry(${Number(j.id)})">重试</button>`;
      else footer += `<button class="ghost" onclick="toast('缺少原始链接，请去资源页重新提交','warn')">重试（缺链接）</button>`;
    }
  }
  const _pt = j.kind === 'pan_transfer';
  const _dest = isPan ? 'subs' : (_pt ? 'search' : (j.kind === 'reap_apply' ? 'reap' : (isXl ? 'search' : 'tasks')));
  const _destLabel = isPan ? '去订阅' : (_pt ? '去资源页' : (j.kind === 'reap_apply' ? '去清理' : (isXl ? '去资源页' : '回任务列表')));
  // P3-49：pan_run 带上 sid 直达该订阅详情，不再落到未筛选的整页列表
  if (isPan && sid) footer += `<button class="ghost" onclick="closeDrawer();goPage('subs');setTimeout(function(){detailSub(${sid});},60)">去订阅</button>`;
  else footer += `<button class="ghost" onclick="closeDrawer();goPage('${_dest}')">${_destLabel}</button>`;
  footer += `<button class="ghost" data-close="1">关闭</button>`;
  return { v: v, body: body, footer: footer, active: active };
}
function jobStopPoll() { if (_JOB_TIMER) { clearInterval(_JOB_TIMER); _JOB_TIMER = null; } }
async function openJobDetail(id) {
  let j = TASKS.find(x => Number(x.id) === Number(id));
  if (!j) { await loadTasks(true); j = TASKS.find(x => Number(x.id) === Number(id)); }
  if (!j) { toast('任务不在当前列表，请刷新', 'err'); return; }
  // T-01：复核任务先开详情（详情抽屉内含「复核处置」按钮），不再直接跳编辑器
  _JOB_DETAIL_ID = Number(id);
  jobStopPoll();
  const parts = jobDrawerParts(j);
  openDrawer('任务 #' + j.id + ' · ' + parts.v.kindLabel, parts.body, {sub: '点击遮罩或按 ESC 关闭', footer: parts.footer});
  // R4-E P1-1：给抽屉打上 job 归属标记，轮询据此判定「这个抽屉还是不是我的」，
  // 避免 await 返回时抽屉已被换成别的任务/别的内容（跨抽屉串写）。
  const _mask0 = document.querySelector('#drawerMask');
  if (_mask0) _mask0.setAttribute('data-job-id', String(Number(id)));
  if (parts.active) jobStartPoll(Number(id));
}
/* R4-E P1-1：轮询生命周期收紧——
   ① in-flight 守卫：原来每 2.5s 无条件发一次请求，而单请求超时 12s，最多约 5 个并发在途；
   ② 抽屉归属：await 返回后必须复核「遮罩还在、仍带 open、data-job-id 仍是本 job」，
      否则把结果写进用户刚换上的另一个抽屉（跨抽屉串写）；
   ③ 关闭抽屉即停轮询（见 _hookDrawerClose），不再等到下一个 tick 才发现遮罩没了。 */
function _jobDrawerMine(id) {
  const mask = document.querySelector('#drawerMask');
  if (!mask) return null;
  if (String(mask.getAttribute('data-job-id') || '') !== String(id)) return null;
  if (!mask.classList.contains('open')) return null;
  return mask;
}
function _jobStopPollIfMine(t) { if (_JOB_TIMER === t) jobStopPoll(); }
function jobStartPoll(id) {
  jobStopPoll();
  let _inflight = false;
  // R5E-01：tick 闭包只停「自己这一代」的定时器。旧实现一律调全局 jobStopPoll()，
  // 任务 A 的迟到响应会把任务 B 刚建的 _JOB_TIMER 清掉，B 抽屉从此不再刷新。
  let _myTimer = null;
  _myTimer = setInterval(async () => {
    if (_inflight) return;
    if (!_jobDrawerMine(id) || _JOB_DETAIL_ID !== id) { _jobStopPollIfMine(_myTimer); return; }
    _inflight = true;
    try {
      const r = await api('/api/jobs/' + id, {timeout: 12000});
      const mask = _jobDrawerMine(id);
      if (!mask || _JOB_DETAIL_ID !== id) { _jobStopPollIfMine(_myTimer); return; }   // await 期间抽屉已关/已换
      if (!r || !r.ok) return;
      let t = TASKS.find(x => Number(x.id) === id);
      if (!t) { t = { id: id, kind: r.kind, status: r.status, message: r.message, target: r.target, ts: r.ts, detail: r.result, sid: 0 }; TASKS.unshift(t); }
      else { t.status = r.status; t.message = r.message; if (r.result !== undefined) t.detail = r.result; }
      const parts = jobDrawerParts(t);
      const bodyEl = mask.querySelector('.drawer-body');
      if (bodyEl) bodyEl.innerHTML = parts.body;
      const fas = mask.querySelectorAll('.form-actions');
      if (fas.length) fas[fas.length - 1].innerHTML = parts.footer;
      renderTaskStats(taskStatsNow()); taskPatchRow(id);
      if (!parts.active) _jobStopPollIfMine(_myTimer);
    } catch (e) {}
    finally { _inflight = false; }
  }, 2500);
}
/* R4-E P1-1：抽屉关闭/替换时立即停轮询（原来要等下一个 tick 才发现遮罩已移除）。 */
(function _hookDrawerClose() {
  if (typeof window === 'undefined' || typeof window.closeDrawer !== 'function') return;
  const _orig = window.closeDrawer;
  if (_orig.__jobPollHooked) return;
  const _wrapped = function (immediate) {
    try { jobStopPoll(); } catch (e) {}
    // R5E-03：关闭抽屉时清掉归属，避免停止类回调只凭 _JOB_DETAIL_ID 把任务详情节
    // 写进之后打开的无关抽屉（订阅详情/预览等）。
    try { _JOB_DETAIL_ID = null; } catch (e) {}
    return _orig(immediate);
  };
  _wrapped.__jobPollHooked = true;
  window.closeDrawer = _wrapped;
})();
async function jobRetry(id) {
  const j = TASKS.find(x => Number(x.id) === Number(id));
  let sid = Number((j && j.sid) || 0);
  // D-17：pan_run 旧任务可能无 sid，按 target（订阅名/ID）反查订阅
  if (!sid && j && j.kind === 'pan_run' && j.target) {
    try {
      const subs = await api('/api/pan/subscriptions', {timeout: 8000});
      const arr = Array.isArray(subs) ? subs : ((subs && subs.items) || []);
      const hit = arr.find(s => String(s.name || '') === String(j.target) || String(s.id) === String(j.target));
      if (hit) sid = Number(hit.id);
    } catch (e) {}
  }
  if (!sid) { toast('缺少订阅标识（无法按名称匹配订阅），请到订阅页重试', 'err'); return; }
  if (!(await confirmDialog('将按订阅 #' + sid + ' 的计划重新执行转存，可能写入 123 云盘。继续？', {confirmText: '重试', danger: true}))) return;
  try {
    const r = await api('/api/pan/subscriptions/' + sid + '/run?apply=1', {method: 'POST', body: '{}'});
    toast('已重新启动' + (r && r.started ? '' : '（未启动）'), 'ok');
    closeDrawer(); loadTasks(true);
  } catch (e) { toast('重试失败：' + e.message, 'err'); }
}
/* ===== P1-10 迅雷任务取消 / 重试（不影响 pan_run 逻辑） ===== */
async function jobXunleiStop(id) {
  const j = TASKS.find(x => Number(x.id) === Number(id));
  try {
    const r = await api('/api/xunlei/stop', {method: 'POST', body: JSON.stringify({job_id: Number(id)})});
    if (r && r.ok === false) { toast('停止失败：' + (r.error || '未知错误'), 'err'); return; }
    toast('已请求停止迅雷任务 #' + id, 'ok');
    if (j) { j.status = 'stopping'; _paintJobRow(j); }
    const _mask = j ? _jobDrawerMine(id) : null;
    if (_mask) {
      const parts = jobDrawerParts(j);
      const b = _mask.querySelector('.drawer-body'); if (b) b.innerHTML = parts.body;
      const fas = _mask.querySelectorAll('.form-actions'); if (fas.length) fas[fas.length - 1].innerHTML = parts.footer;
    }
    if (j && _mask) jobStartPoll(Number(id));
    renderTasks();
  } catch (e) { toast('停止失败：' + e.message, 'err'); }
}
async function jobXunleiRetry(id) {
  const j = TASKS.find(x => Number(x.id) === Number(id));
  const det = (j && taskVisual(j).det) || {};
  const kind = (j && j.kind) || '';
  const name = det.name || (j && j.target) || '';
  // D-17：缺分类时提示选择，不强制默认「动画电影」
  let category = det.category || '';
  if (!category) {
    const cats = (typeof CATS !== 'undefined' && CATS && CATS.length) ? CATS : ['动画电影', '电视剧', '纪录片', '综艺', '动漫'];
    const pk = await promptDialog('请选择/输入分类（' + cats.join(' / ') + '）：', cats[0] || '');
    if (pk == null) return;
    category = String(pk).trim() || cats[0] || '动画电影';
  }
  if (kind === 'xunlei_import') {
    const path = det.path || (det.detail && det.detail.path) || '';
    if (!path) { toast('缺少待导入文件路径，请重新下载', 'warn'); return; }
    if (!(await confirmDialog('将重新导入到 123 云盘：' + (det.name || path) + '\n分类：' + category + '\n继续？', {confirmText: '重试'}))) return;
    try {
      const r = await api('/api/xunlei/import', {method: 'POST', body: JSON.stringify({path: path, name: name, category: category})});
      if (r && r.ok === false) { toast('重试失败：' + (r.error || '未知错误'), 'err'); return; }
      toast('已重新提交导入 #' + ((r && r.job_id) || ''), 'ok');
      closeDrawer(); loadTasks(true);
    } catch (e) { toast('重试失败：' + e.message, 'err'); }
    return;
  }
  let url = det.url || (det.detail && det.detail.url) || '';
  if (!url && j && /^(https?:|magnet:|ed2k:|thunder:)/i.test(String(j.target || ''))) url = String(j.target);
  if (!url) { toast('缺少原始链接，请去资源页重新提交', 'warn'); return; }
  if (!(await confirmDialog('将重新提交迅雷下载：' + name + '\n继续？', {confirmText: '重试'}))) return;
  try {
    const ep = (kind === 'xunlei_offline') ? '/api/xunlei/offline' : ((kind === 'xunlei_magnet') ? '/api/xunlei/magnet' : '/api/xunlei/download');
    const r = await api(ep, {method: 'POST', body: JSON.stringify({url: url, name: name, category: category})});
    if (r && r.ok === false) { toast('重试失败：' + (r.error || '未知错误'), 'err'); return; }
    toast('已重新提交' + ((kind === 'xunlei_offline') ? 'CD2 离线下载' : ((kind === 'xunlei_magnet') ? '磁力下载' : '迅雷下载')) + ' #' + ((r && r.job_id) || ''), 'ok');
    closeDrawer(); loadTasks(true);
  } catch (e) { toast('重试失败：' + e.message, 'err'); }
}
/* ===== C-1 任务停止就地更新（局部刷新行与抽屉，不整表重绘） ===== */
function _paintJobRow(j) {
  const el = document.querySelector('.jobrow[data-job-id="' + Number(j.id) + '"]');
  if (!el) return;
  const right = el.querySelector('.jright');
  // P2-20：原实现只重写 badge + jtime，丢掉渲染时的 .jdur（时长列），
  // 轮询就地刷新后时长列消失。这里保留 .jdur。
  if (right) right.innerHTML = badge(j.status) + '<div class="jtime">' + esc(ago(j.ts)) + '</div>'
    + '<div class="jdur">' + esc(jobDuration(j)) + '</div>';
}
function _markJobStopping(id, finalStatus) {
  const j = TASKS.find(x => Number(x.id) === Number(id));
  if (!j) return;
  j.status = finalStatus || 'stopping';
  _paintJobRow(j);
  // R5E-03：必须确认当前抽屉仍属于本任务，不能只凭 _JOB_DETAIL_ID。
  const mask = _jobDrawerMine(id);
  if (mask) {
    const parts = jobDrawerParts(j);
    const bodyEl = mask.querySelector('.drawer-body');
    if (bodyEl) bodyEl.innerHTML = parts.body;
    const fas = mask.querySelectorAll('.form-actions');
    if (fas.length) fas[fas.length - 1].innerHTML = parts.footer;
  }
}
async function jobStop(id) {
  const j = TASKS.find(x => Number(x.id) === Number(id));
  const sid = Number((j && j.sid) || 0);
  if (!sid) { toast('缺少订阅标识，无法停止', 'err'); return; }
  if (!(await confirmDialog('请求停止订阅 #' + sid + ' 的本次运行？', {confirmText: '停止', danger: true}))) return;
  // D5-P2-21：in-flight 守卫，避免连点重复发停止请求
  window._jobStopSet = window._jobStopSet || new Set();
  if (window._jobStopSet.has(sid)) return;
  window._jobStopSet.add(sid);
  try {
    const r = await api('/api/pan/subscriptions/stop', {method: 'POST', body: JSON.stringify({id: sid})});
    /* C-1：成功后本地就地回显（不整表重绘）；running=false 视为已停止 */
    const stopped = r && r.running === false;
    _markJobStopping(id, stopped ? 'stopped' : 'stopping');
    toast(stopped ? '已停止' : '已请求停止，将在检查点退出', 'ok');
  } catch (e) { toast('停止失败：' + e.message, 'err'); }
  finally { window._jobStopSet.delete(sid); }
}

/* ===== B-P2-08 pan_transfer 任务精确停止 ===== */
async function jobPanTransferStop(id) {
  const j = TASKS.find(x => Number(x.id) === Number(id));
  if (!(await confirmDialog('请求停止转存任务 #' + id + '？', {confirmText: '停止', danger: true}))) return;
  try {
    const r = await api('/api/pan/transfer/stop', {method: 'POST', body: JSON.stringify({job_id: Number(id)}), timeout: 15000});
    if (r && r.ok === false) { toast('停止失败：' + (r.error || '未知错误'), 'err'); return; }
    const stopped = !!(r && Array.isArray(r.stopped) && r.stopped.map(Number).includes(Number(id)));
    toast(stopped ? '已请求停止，将在检查点退出' : '该任务可能已结束或未在运行', stopped ? 'ok' : 'warn');
    if (j) { j.status = 'stopping'; _paintJobRow(j); }
    const _mask = j ? _jobDrawerMine(id) : null;
    if (_mask) {
      const parts = jobDrawerParts(j);
      const b = _mask.querySelector('.drawer-body'); if (b) b.innerHTML = parts.body;
      const fas = _mask.querySelectorAll('.form-actions'); if (fas.length) fas[fas.length - 1].innerHTML = parts.footer;
    }
    if (j && _mask) jobStartPoll(Number(id));
    renderTasks();
  } catch (e) { toast('停止失败：' + e.message, 'err'); }
}

/* ===== P2-5 停止全部转存 ===== */
async function stopAllTransfer(btn) {
  if (!(await confirmDialog('请求停止所有运行中的转存任务？', {confirmText: '停止全部', danger: true}))) return;
  if (typeof setBusy === 'function') setBusy(btn, true, '停止中…');
  try {
    const r = await api('/api/pan/transfer/stop', {method: 'POST', body: '{}', timeout: 15000});
    const n = (r && Array.isArray(r.stopped)) ? r.stopped.length : 0;
    /* C-1：本地把所有被停止任务就地置 stopping（不整表重绘）；真实状态由 subhub:runtime 校正 */
    const ids = (r && Array.isArray(r.stopped)) ? r.stopped : [];
    ids.forEach(x => _markJobStopping(x, 'stopping'));
    toast(n ? ('已请求停止 ' + n + ' 个转存任务') : '当前没有运行中的转存任务', n ? 'ok' : '');
    if (typeof hideTransferBar === 'function') hideTransferBar();
  } catch (e) { toast('停止失败：' + e.message, 'err'); }
  finally { if (typeof setBusy === 'function') setBusy(btn, false); }
}

/* ===== P2-4 复核编辑 ===== */
async function openReviewEditor(id) {
  // Phase5：进入复核会替换抽屉内容，必须停掉任务详情轮询并清掉详情 id，
  // 否则旧 job 的轮询 body/footer 会覆盖复核抽屉。
  jobStopPoll();
  _JOB_DETAIL_ID = null;
  let rec = null;
  try {
    const r = await api('/api/review/list?limit=200', {timeout: 15000});
    if (r && r.ok && Array.isArray(r.items)) rec = r.items.find(x => Number(x.job_id) === Number(id)) || null;
  } catch (e) { toast('加载复核信息失败：' + e.message, 'err'); return; }
  if (!rec) { toast('该任务不在待复核列表', 'err'); return; }
  const body = `
    <div class="notice">原始名称：<b>${esc(rec.raw_name || '')}</b></div>
    <div class="notice">失败原因：${esc(rec.message || '未生成规范名')}</div>
    <label class="field"><span>季（0=单季/未知）</span><input id="rvSeason" type="number" min="0" value="${Number(rec.season || 0)}"></label>
    <label class="field"><span>集</span><input id="rvEpisode" type="number" min="0" value="${Number(rec.episode || 0)}"></label>
    <label class="field"><span>规范名称（可留空沿用）</span><input id="rvName" type="text" value="${esc(rec.name || '')}" placeholder="例如：剧名 S01E02 2160p.mkv"></label>
    <label class="field"><span>CD2 目标路径（可留空沿用）</span><input id="rvPath" type="text" value="${esc(rec.cd2_path || rec.path || '')}" placeholder="例如：/media/tv/剧名/..."></label>`;
  const footer = `<button class="act" onclick="submitReview(${Number(id)})">保存并完成</button>
    <button class="ghost" onclick="dismissReview(${Number(id)})">保留原样</button>
    <button class="ghost" data-close="1">取消</button>`;
  openDrawer('复核任务 #' + id, body, {sub: '名称变更会先重命名 123 文件；成功后写回台账并标记完成', footer: footer});
}
async function submitReview(id) {
  const season = document.getElementById('rvSeason');
  const episode = document.getElementById('rvEpisode');
  const name = document.getElementById('rvName');
  const path = document.getElementById('rvPath');
  const payload = {job_id: Number(id)};
  if (season && season.value !== '') payload.season = Number(season.value);
  if (episode && episode.value !== '') payload.episode = Number(episode.value);
  if (name && name.value.trim() !== '') payload.name = name.value.trim();
  if (path && path.value.trim() !== '') payload.path = path.value.trim();
  if (!(await confirmDialog('名称有变更时会先重命名 123 文件，再写回台账并完成复核，继续？', {confirmText: '保存', danger: true}))) return;
  // D5-P2-21：in-flight 守卫，避免重复提交复核
  window._reviewBusy = window._reviewBusy || new Set();
  if (window._reviewBusy.has(Number(id))) return;
  window._reviewBusy.add(Number(id));
  try {
    const r = await api('/api/review/resolve', {method: 'POST', body: JSON.stringify(payload), timeout: 15000});
    if (r && r.ok) { toast(r.renamed ? ('已重命名（' + (r.via || '123') + '）并完成复核') : '已保存并完成复核', 'ok'); closeDrawer(); await loadTasks(true); }
    else toast('保存失败：' + ((r && r.error) || '未知错误'), 'err');
  } catch (e) { toast('保存失败：' + e.message, 'err'); }
  finally { window._reviewBusy.delete(Number(id)); }
}
async function dismissReview(id) {
  if (!(await confirmDialog('保留原样并解除复核标记？', {confirmText: '解除', danger: false}))) return;
  try {
    const r = await api('/api/review/resolve', {method: 'POST', body: JSON.stringify({job_id: Number(id)}), timeout: 15000});
    if (r && r.ok) { toast('已解除复核标记', 'ok'); closeDrawer(); await loadTasks(true); }
    else toast('操作失败：' + ((r && r.error) || '未知错误'), 'err');
  } catch (e) { toast('操作失败：' + e.message, 'err'); }
}

/* reap.js — 本地热缓存清理（保留原始输出便于排查） */
/* R4-D P1-9 / §6-9：后端 MIGRATE_PY 未配置时 /api/reap/* 全部失败且此前无任何提示，
   这里按 /api/runtime 的 reap.available 显式告警，避免「功能坏了」无从发现。 */
async function reapAvailBanner() {
  const box = $('#reapwarn');
  if (!box) return;
  let rp = null;
  try { const r = await api('/api/runtime'); rp = (r && r.reap) || null; } catch (e) { rp = null; }
  if (!rp) { box.innerHTML = ''; return; }
  if (rp.available === false) {
    box.innerHTML = '<div class="notice warn">本地清理通道不可用：' + esc(rp.reason || 'MIGRATE_PY 未配置') +
      '（扫描 / 预演 / 执行都会失败，请先在 .env 配置 MIGRATE_PY）</div>';
  } else {
    box.innerHTML = '';
  }
}
function loadReap() {
  const o = $('#reapout');
  if (o && !o.textContent) o.textContent = '点「扫描」查看当前本地热缓存概况。';
  reapAvailBanner();
}
function _reapParams() {
  return {
    min_age_days: int(($('#rp_age') && $('#rp_age').value) || 7),
    hot_days: ($('#rp_hot') && $('#rp_hot').value) === '' ? 0 : int($('#rp_hot').value),
    limit_gb: int(($('#rp_gb') && $('#rp_gb').value) || 0)
  };
}
function reapOut(s) { const o = $('#reapout'); if (o) o.textContent = s; }
function reapStat(label, value) { return `<div class="rs"><span>${esc(label)}</span><b>${esc(value)}</b></div>`; }
function renderReapStats(text) {
  const box = $('#reapstats'); if (!box) return;
  let data = null;
  const a = text.indexOf('{'), b = text.lastIndexOf('}');
  if (a >= 0 && b > a) { try { data = JSON.parse(text.slice(a, b + 1)); } catch (e) { data = null; } }
  const parts = [];
  if (data && data.total_files != null) {
    parts.push(reapStat('本地文件', data.total_files));
    parts.push(reapStat('本地占用', `${data.total_TB || 0} TB`));
    parts.push(reapStat('可清理文件', data.safe_files || 0));
    parts.push(reapStat('可释放', data.safe_size || `${data.safe_TB || 0} TB`));
    if (data.unsafe_files) parts.push(reapStat('保留/受保护', data.unsafe_files));
  } else {
    const m = text.match(/计划\/执行\s*(\d+)\s*项[，,]\s*释放\s*([0-9.]+\s*[A-Za-z]+)/);
    if (m) { parts.push(reapStat('计划/执行', m[1] + ' 项')); parts.push(reapStat('预计释放', m[2])); }
  }
  box.innerHTML = parts.join('');
}
/* P2-33：四个入口共用一把在途锁——扫描 / 预演未结束时「执行清理」「清空回收站」同样不可点，
   免得两个后台任务并发、结果区被后返回者覆盖，用户把扫描数字误当本次清理结果。
   持锁期间四个按钮置灰；结果区每行都带入口名与任务号，便于辨认归属。 */
const REAP_BTN_IDS = ['rpScan', 'rpPreview', 'rpApply', 'rpPurge'];
const REAP_LABELS = {scan: '扫描', preview: '预演', apply: '执行清理', purge: '清空回收站'};
function reapLock(kind) {
  window._reapBusy = kind;
  REAP_BTN_IDS.forEach(id => { const b = document.getElementById(id); if (b) b.disabled = true; });
}
function reapUnlock() {
  window._reapBusy = '';
  REAP_BTN_IDS.forEach(id => { const b = document.getElementById(id); if (b) b.disabled = false; });
}
function reapBusyMsg() { return '「' + (REAP_LABELS[window._reapBusy] || '清理') + '」进行中，请等它结束'; }
async function reapScan() {
  if (window._reapBusy) { toast(reapBusyMsg(), 'warn'); return; }
  reapLock('scan');
  try { await reapAsync('/api/reap/scan', {}, '扫描中…（本地库较小，通常数秒）', REAP_LABELS.scan); }
  finally { reapUnlock(); }
}
async function reapPreview() {
  if (window._reapBusy) { toast(reapBusyMsg(), 'warn'); return; }
  reapLock('preview');
  try { await reapAsync('/api/reap/preview', _reapParams(), '预演中…', REAP_LABELS.preview); }
  finally { reapUnlock(); }
}
/* R4-E P1-3/P1-4：后端把完整输出按行存内存表（GET /api/reap/result 分页），而 job.message
   只留尾部 300 字、job.detail 只有 {ok,result_lines,error}。原来扫描/预演走 reapRun() 只回显
   「已提交后台任务…」——结果永远不可达；执行/清空走 reapAsync() 也只取 j.message 尾部，
   统计卡因此空白。统一改为：轮询到终态后分页拉完整结果再渲染。 */
async function _reapResultText(jid) {
  let off = 0, lines = [], err = '';
  for (let i = 0; i < 40; i++) {          // 最多 40 页 × 2000 行；pending 时每次最多等 40×0.8s
    let r = null;
    try {
      r = await api('/api/reap/result?job=' + encodeURIComponent(jid) + '&offset=' + off + '&limit=2000',
                    {timeout: 20000});
    } catch (e) { err = e.message; break; }
    if (!r) break;
    if (r.pending) { await new Promise(z => setTimeout(z, 800)); continue; }
    const ls = Array.isArray(r.lines) ? r.lines : [];
    if (r.error) err = r.error;
    lines = lines.concat(ls);
    off += ls.length;
    if (!ls.length || off >= Number(r.total || 0)) break;
  }
  return {text: lines.join('\n'), error: err, lines: lines.length};
}
/* M08：清理/回收入口异步化 —— POST 拿 r.job 后轮询 GET /api/jobs/<id>，直到终态再展示结果 */
function _pollReapJob(jid, onTick) {
  return new Promise((resolve, reject) => {
    let n = 0;
    const t = setInterval(async () => {
      n++;
      // R5A-06：后端 reap 超时为 1800s，前端 600×2s=20min 会比后端先判超时。对齐到
      // 960×2s=32min（留余量），否则大库扫描/清理的结果在长任务上仍不可达。
      if (n > 960) { clearInterval(t); reject(new Error('后台任务超时未完成')); return; }
      try {
        const j = await api('/api/jobs/' + jid, {timeout: 8000});
        if (!j || !j.ok) return;
        if (onTick) onTick(j);
        const st = String(j.status || '');
        if (['done', 'ok', 'fail', 'error', 'timeout', 'stopped', 'skip'].includes(st)) { clearInterval(t); resolve(j); }
      } catch (e) { /* 轮询偶发错误忽略，继续 */ }
    }, 2000);
  });
}
async function reapAsync(url, body, loading, label) {
  label = label || '清理';
  const box = $('#reapstats');
  if (box) box.innerHTML = '<div class="indet" role="progressbar" aria-busy="true" aria-label="处理中"></div>';
  reapOut(loading);
  try {
    const r = await api(url, {method: 'POST', body: JSON.stringify(body)});
    if (r && r.ok === false) { reapOut('[' + label + '] 出错：' + (r.error || '未知错误')); if (box) box.innerHTML = ''; return; }
    const jid = (r && (r.job || r.job_id)) || 0;
    if (!jid) {
      const s = (r && (r.out || r.error)) || '（无输出）';
      reapOut('[' + label + '] ' + s); if (box) box.innerHTML = ''; renderReapStats(s); return;
    }
    reapOut('[' + label + ' #' + jid + '] 已提交后台任务，执行中…');
    const j = await _pollReapJob(jid, (jj) => { reapOut('[' + label + ' #' + jid + '] 执行中 · ' + (jj.message || '')); });
    const st = String((j && j.status) || '');
    let out = '';
    try { const rs = await _reapResultText(jid); out = rs.text || rs.error || ''; } catch (e) { out = ''; }
    if (!out) out = (j && j.result && (j.result.out || j.result.error)) || (j && j.message) || '';
    reapOut('[' + label + ' #' + jid + ' · ' + st + '] ' + out);
    if (box) box.innerHTML = '';
    renderReapStats(out);
    if (st !== 'done' && st !== 'ok') toast('清理任务 #' + jid + ' 结束：' + st, (st === 'fail' || st === 'error' || st === 'timeout') ? 'err' : 'warn');
  } catch (e) { reapOut('[' + label + '] 出错：' + e.message); if (box) box.innerHTML = ''; }
}
async function reapApply() {
  // Phase5：in-flight 守卫——在途期间禁止再次确认，避免本地文件被重复删除（不可恢复）。
  if (window._reapBusy) { toast(reapBusyMsg(), 'warn'); return; }
  if (!(await confirmDialog('确认执行本地清理？\n将永久删除符合条件的本地文件（云端 + strm 为备份，删除不可恢复）。', {confirmText:'执行清理', danger:true}))) return;
  if (window._reapBusy) { toast(reapBusyMsg(), 'warn'); return; }   // confirm 期间可能已被另一次点击置位
  reapLock('apply');
  try {
    const p = _reapParams(); p.confirm = true;
    await reapAsync('/api/reap/apply', p, '已提交，执行中，请稍候…', REAP_LABELS.apply);
  } finally { reapUnlock(); }
}
async function reapPurge() {
  if (window._reapBusy) { toast(reapBusyMsg(), 'warn'); return; }
  if (!(await confirmDialog('清空回收站中超过 7 天的文件？', {confirmText:'清空回收站', danger:true}))) return;
  if (window._reapBusy) { toast(reapBusyMsg(), 'warn'); return; }
  reapLock('purge');
  try {
    await reapAsync('/api/reap/trash', {confirm: true, older_days: 7}, '已提交，清理中…', REAP_LABELS.purge);
  } finally { reapUnlock(); }
}

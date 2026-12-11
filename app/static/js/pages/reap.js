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
async function reapRun(fn, loading) {
  const box = $('#reapstats');
  if (box) box.innerHTML = '<div class="indet" role="progressbar" aria-busy="true" aria-label="处理中"></div>';
  reapOut(loading);
  try {
    const r = await fn(); const s = r.out || r.error || '（无输出）';
    reapOut(s);
    if (box) box.innerHTML = '';
    renderReapStats(s);
  }
  catch (e) { reapOut('出错：' + e.message); if (box) box.innerHTML = ''; }
}
async function reapScan() {
  // P2-08: in-flight 守卫，避免连点并发两次 /api/reap/scan 交替写 #reapout
  if (window._reapScanBusy) { toast('扫描进行中，请稍候', 'warn'); return; }
  window._reapScanBusy = true;
  try { await reapRun(() => api('/api/reap/scan', {method: 'POST', body: '{}'}), '扫描中…（本地库较小，通常数秒）'); }
  finally { window._reapScanBusy = false; }
}
async function reapPreview() {
  if (window._reapScanBusy) { toast('预演进行中，请稍候', 'warn'); return; }
  window._reapScanBusy = true;
  try { await reapRun(() => api('/api/reap/preview', {method: 'POST', body: JSON.stringify(_reapParams())}), '预演中…'); }
  finally { window._reapScanBusy = false; }
}
/* M08：清理/回收入口异步化 —— POST 拿 r.job 后轮询 GET /api/jobs/<id>，直到终态再展示结果 */
function _pollReapJob(jid, onTick) {
  return new Promise((resolve, reject) => {
    let n = 0;
    const t = setInterval(async () => {
      n++;
      if (n > 600) { clearInterval(t); reject(new Error('后台任务超时未完成')); return; }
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
async function reapAsync(url, body, loading) {
  const box = $('#reapstats');
  if (box) box.innerHTML = '<div class="indet" role="progressbar" aria-busy="true" aria-label="处理中"></div>';
  reapOut(loading);
  try {
    const r = await api(url, {method: 'POST', body: JSON.stringify(body)});
    if (r && r.ok === false) { reapOut('出错：' + (r.error || '未知错误')); if (box) box.innerHTML = ''; return; }
    const jid = (r && (r.job || r.job_id)) || 0;
    if (!jid) {
      const s = (r && (r.out || r.error)) || '（无输出）';
      reapOut(s); if (box) box.innerHTML = ''; renderReapStats(s); return;
    }
    reapOut('已提交后台任务 #' + jid + '，执行中…');
    const j = await _pollReapJob(jid, (jj) => { reapOut('后台任务 #' + jid + ' 执行中 · ' + (jj.message || '')); });
    const st = String((j && j.status) || '');
    const out = (j && j.result && (j.result.out || j.result.error)) || (j && j.message) || '';
    reapOut('[' + st + '] ' + out);
    if (box) box.innerHTML = '';
    renderReapStats(out);
    if (st !== 'done' && st !== 'ok') toast('清理任务 #' + jid + ' 结束：' + st, (st === 'fail' || st === 'error' || st === 'timeout') ? 'err' : 'warn');
  } catch (e) { reapOut('出错：' + e.message); if (box) box.innerHTML = ''; }
}
async function reapApply() {
  // Phase5：in-flight 守卫——在途期间禁止再次确认，避免本地文件被重复删除（不可恢复）。
  if (window._reapBusy) { toast('清理已在进行中，请稍候', 'warn'); return; }
  if (!(await confirmDialog('确认执行本地清理？\n将永久删除符合条件的本地文件（云端 + strm 为备份，删除不可恢复）。', {confirmText:'执行清理', danger:true}))) return;
  if (window._reapBusy) { toast('清理已在进行中，请稍候', 'warn'); return; }   // confirm 期间可能已被另一次点击置位
  window._reapBusy = true;
  try {
    const p = _reapParams(); p.confirm = true;
    await reapAsync('/api/reap/apply', p, '已提交，执行中，请稍候…');
  } finally { window._reapBusy = false; }
}
async function reapPurge() {
  if (window._reapBusy) { toast('清理已在进行中，请稍候', 'warn'); return; }
  if (!(await confirmDialog('清空回收站中超过 7 天的文件？', {confirmText:'清空回收站', danger:true}))) return;
  if (window._reapBusy) { toast('清理已在进行中，请稍候', 'warn'); return; }
  window._reapBusy = true;
  try {
    await reapAsync('/api/reap/trash', {confirm: true, older_days: 7}, '已提交，清理中…');
  } finally { window._reapBusy = false; }
}

/* dash.js — 仪表盘真实 KPI 与最近任务 */
function kpi(label, value, sub, cls, act) {
  // T-44：第 5 参数 act 为点击动作表达式，传入则卡片可下钻（键盘可达）
  const _attr = act
    ? ` class="kpi ${cls || ''} click" role="button" tabindex="0" onclick="${act}" onkeydown="if(event.key==='Enter'||event.key===' '){event.preventDefault();${act}}"`
    : ` class="kpi ${cls || ''}"`;
  return `<div${_attr}><div class="kl">${esc(label)}</div><div class="kv">${esc(value)}</div><div class="ks">${esc(sub || '')}</div></div>`;
}
async function loadDash() {
  // Phase5：代次守卫——多次 loadDash 交错时，只有最后一次的响应允许渲染，
  // 避免慢响应覆盖新数据；有缓存时刷新失败也不静默，给出提示。
  const _gen = (window._dashGen = (window._dashGen || 0) + 1);
  const _c = Cache.get('dash', 600000), _cm = Cache.get('metrics', 600000);
  if (_c) { try { renderDash(_c, _cm); } catch (e) {} }
  try {
    const r = await api('/api/dashboard');
    if (_gen !== window._dashGen) return;   // 已有更新的请求接管
    Cache.set('dash', r);
    let m = null;
    try { m = await api('/api/metrics'); if (m) Cache.set('metrics', m); } catch (e) { /* 指标为可选增强 */ }
    if (_gen !== window._dashGen) return;
    renderDash(r, m);
  } catch (e) {
    if (_gen !== window._dashGen) return;
    if (!_c) {
      toast('仪表盘加载失败：' + e.message, 'err');
      stateView('#dashgrid', {error: e, retry: loadDash, text: '仪表盘加载失败：' + e.message});
    } else {
      // 有缓存时刷新失败：不清空旧数据，但提示用户数据可能过期
      toast('仪表盘刷新失败，当前显示缓存数据：' + e.message, 'warn');
    }
  }
}
function renderDash(r, m) {
  const s = (r && r.stats) || {}, o = (r && r.overview) || {};
  const subs = o.pan_subs != null ? o.pan_subs : (s.subs_count || 0);
  // P1-12：待处理 = 后端 subs_todo（异常+待补，口径同订阅页「需处理」）；未返回时 subs_broken + subs_pending 兜底
  const _todo = (s.subs_todo != null) ? s.subs_todo : ((s.subs_broken || 0) + (s.subs_pending || 0));
  if ($('#dashgrid')) {
    const _h = (s.health != null ? s.health : 100);
    $('#dashgrid').innerHTML =
      kpi('订阅总数', subs, `${s.subs_enabled || 0} 启用 · 健康度 ${_h}%`, 'gold', "_drillSubs('all')") +
      kpi('运行中', s.subs_running || 0, s.subs_running ? '任务正在执行' : '当前空闲', s.subs_running ? 'run' : '', "_drillTasks('running')") +
      kpi('待处理', _todo, _todo ? '异常 / 待补订阅，将自动重试' : '没有待处理订阅', _todo ? 'warn' : 'ok', "_drillSubs('attention')") +
      kpi('今日完成', s.done_today || 0, `失败 ${s.fail_today || 0} · 累计失败 ${s.job_fail || 0}`, s.fail_today ? 'warn' : 'ok', "_drillTasks('done')");
  }
  if ($('#dashstamp')) $('#dashstamp').textContent = '更新于 ' + fmtTime(s.generated_at || new Date().toISOString());
  if (m && $('#dashmetrics')) {
    const rv = m.review || {}, js = m.jobs_stage || {}, fs = m.fast || {};
    // T-44：有待人工复核项时自动展开「运行可观测」details
    if ($('#obsDetails') && (rv.count || 0) > 0) $('#obsDetails').open = true;
    const active = (js.running || 0) + (js.organizing || 0) + (js.queued || 0);
    $('#dashmetrics').innerHTML =
      kpi('编排进行中', active, `排队${js.queued || 0}·运行${js.running || 0}·整理${js.organizing || 0}`, (js.running || 0) + (js.organizing || 0) > 0 ? 'run' : '') +
      kpi('待人工复核', rv.count || 0, (rv.count || 0) ? '命名不确定，需人工确认' : '无待复核项', (rv.count || 0) ? 'warn' : 'ok', "_drillTasks('review')") +
      kpi('秒传命中', (fs.reuse || 0) + ' / ' + ((fs.reuse || 0) + (fs.miss || 0)), `命中率 ${fs.reuse_rate || 0}% · 检测 ${fs.checks || 0} 次`, (fs.reuse || 0) > 0 ? 'ok' : '');
  }
  if ($('#dashtrend')) {
    const tr = s.trend || [];
    const box = $('#dashtrend');
    window._dashTrend = tr;
    box.innerHTML = trendChart(tr, box.clientWidth);
    // P2-37：折叠时容器宽度为 0（按 300 兜底），展开后按实际宽度重画一次
    const ob = $('#obsDetails');
    if (ob && !ob._trendHooked) {
      ob._trendHooked = true;
      ob.addEventListener('toggle', () => {
        const d = $('#dashtrend');
        if (ob.open && d && window._dashTrend) d.innerHTML = trendChart(window._dashTrend, d.clientWidth);
      });
    }
    if ($('#trendstamp')) $('#trendstamp').textContent = '新增 ' + tr.reduce((a, b) => a + (b.moved || 0), 0) + ' 集 · 失败 ' + tr.reduce((a, b) => a + (b.fail || 0), 0) + ' 次';
  }
  if ($('#dashjobs')) {
    const js2 = o.recent_jobs || [];
    $('#dashjobs').innerHTML = jobsTable(js2.slice(0, 8));
  }
}
function trendChart(tr, width) {
  if (!tr || !tr.length) return '<div class="empty small">暂无趋势数据</div>';
  const _tot = tr.reduce((a, b) => a + (b.moved || 0) + (b.fail || 0), 0);
  if (!_tot) return '<div class="trend-empty small">近 7 日暂无转存 / 失败记录</div>';
  // P2-37：viewBox 宽度取容器实际宽度（1:1 绘制），不再固定 300px 居中留白；标签 11px
  const W = Math.max(300, Math.round(width || 0)), H = 80, pad = 6;
  const base = H - 16, span = base - 20;   // 柱底 / 柱高上限
  const max = Math.max(1, ...tr.map(x => Math.max(x.moved || 0, x.fail || 0)));
  const n = tr.length, bw = (W - pad * 2) / n;
  let bars = '', dots = '', labels = '';
  tr.forEach((x, i) => {
    const mv = x.moved || 0, fl = x.fail || 0;
    const bh = Math.max(1, Math.round((mv / max) * span));
    const bx = pad + i * bw + bw * 0.15, by = base - bh, bwd = bw * 0.7;
    bars += '<rect x="' + bx.toFixed(1) + '" y="' + by.toFixed(1) + '" width="' + bwd.toFixed(1) + '" height="' + bh + '" rx="2" fill="var(--gold)" opacity="0.85"><title>' + x.label + ' 新增 ' + mv + ' 集</title></rect>';
    if (fl > 0) { const cy = base - Math.max(2, Math.round((fl / max) * span)); dots += '<circle cx="' + (bx + bwd / 2).toFixed(1) + '" cy="' + cy.toFixed(1) + '" r="3.2" fill="#f47272"><title>' + x.label + ' 失败 ' + fl + '</title></circle>'; }
    labels += '<text x="' + (bx + bwd / 2).toFixed(1) + '" y="' + (H - 4) + '" font-size="11" fill="var(--mut2)" text-anchor="middle">' + esc(String(x.label).slice(3)) + '</text>';
  });
  return '<svg viewBox="0 0 ' + W + ' ' + H + '" width="100%" height="' + H + '" role="img" aria-label="近7日新增集数与失败趋势">' + bars + dots + labels + '</svg><div class="trend-legend small">▮ 新增集数　● 失败次数</div>';
}

/* T-44：KPI 下钻——跳转到对应页面并应用筛选 */
function _drillTasks(f) {
  try { goPage('tasks'); } catch (e) {}
  const run = function () { try { var c = document.querySelector('#taskfilters .chip[data-s="' + f + '"]'); setTaskFilter(f, c); } catch (e) {} };
  // 页面脚本懒加载：脚本就绪后再应用筛选（whenPageReady 已就绪时同步执行）
  if (typeof whenPageReady === 'function') whenPageReady('tasks', run); else setTimeout(run, 0);
}
function _drillSubs(f) {
  try { goPage('subs'); } catch (e) {}
  const run = function () { try { var c = document.querySelector('#subchips .chip[data-f="' + f + '"]'); setSubFilter(f, c); } catch (e) {} };
  if (typeof whenPageReady === 'function') whenPageReady('subs', run); else setTimeout(run, 0);
}

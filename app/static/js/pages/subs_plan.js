/* subs_plan.js — 订阅页预演与批量：单订阅预演抽屉、执行/停止、批量预演与批量执行（依赖 subs.js） */

let _planOwner = '';
async function panPlan(id, btn) {
  /* C-2：单订阅预演后台化——复用 batch/plan 端点 + 1500ms 轮询状态，抽屉内不确定进度 + 取消；
     不再做 timeout:70000 的同步长轮询 */
  // Phase5：in-flight + 代次守卫——重复点击只保留最后一次；旧 job 的轮询不得覆盖新抽屉。
  if (window._panPlanState && window._panPlanState.busy) return;
  const _gen = (window._panPlanGen = (window._panPlanGen || 0) + 1);
  const _st = window._panPlanState = {busy: true, gen: _gen, stopped: false};
  if (btn) setBusy(btn, true, '预演中…');
  let job = null, owner = '';
  try {
    const r = await api('/api/pan/subscriptions/batch/plan', {method: 'POST', body: JSON.stringify({ids: [int(id)]}), timeout: 15000});
    job = r && r.job; owner = (r && r.owner) || ''; _planOwner = owner;
  } catch (e) {
    _st.busy = false;
    if (btn) setBusy(btn, false);
    toast('预演失败：' + e.message, 'err');
    return;
  }
  _st.busy = false;
  if (btn) setBusy(btn, false);
  if (!job) { toast('预演启动失败', 'err'); return; }
  openDrawer('预演 · 订阅 #' + id, `
    <div class="plan-loading">
      <div class="indet" role="progressbar" aria-busy="true" aria-valuetext="预演中"></div>
      <div class="small" id="ppHint" style="margin-top:6px">正在后台聚合并生成预演…</div>
      <div style="margin-top:12px"><button id="ppCancel" class="ghost btn-mini">取消</button></div>
    </div>`, {sub: '仅预演，不会写入任何文件'});
  const stop = () => { _st.stopped = true; };
  // 本抽屉的身份标记：只有当前代且抽屉仍是自己创建的，才允许写入/继续轮询
  const _mine = () => (_gen === window._panPlanGen && !_st.stopped && !!$('#ppHint'));
  const _failDrawer = (msg) => {
    if (!_mine()) return;
    const box = $('#ppHint');
    if (box) box.innerHTML = '<span class="err">' + esc(msg) + '</span> <button class="ghost btn-mini" id="ppRetry">重试</button>';
    const rb = $('#ppRetry'); if (rb) rb.onclick = () => { closeDrawer(); panPlan(id, null); };
  };
  const cbtn = $('#ppCancel');
  if (cbtn) cbtn.onclick = async () => {
    stop();
    try { await api('/api/pan/subscriptions/batch/plan/cancel', {method: 'POST', body: JSON.stringify({job, owner})}); } catch (e) {}
    cbtn.disabled = true;
    const h = $('#ppHint'); if (h) h.textContent = '已取消';
    toast('已取消预演', '');
  };
  const mask = $('#drawerMask');
  if (mask) {
    const _mk = (e) => { if (e.target === mask || e.target.closest('[data-close]')) stop(); };
    mask.addEventListener('click', _mk);
    // 抽屉关闭时解绑，避免随 mask 复用累积监听
    const _cleanup = () => { try { mask.removeEventListener('click', _mk); } catch (e) {} };
    _st.cleanup = _cleanup;
  }
  let fails = 0, elapsed = 0;
  const tick = async () => {
    if (!_mine()) return;
    elapsed += 1500;
    if (elapsed > 120000) { _failDrawer('预演耗时较长，请稍后在任务页查看'); return; }
    try {
      const s = await api('/api/pan/subscriptions/batch/plan/status?job=' + encodeURIComponent(job), {timeout: 15000});
      if (!_mine()) return;
      fails = 0;
      if (s.status === 'done') {
        const r0 = (s.results || [])[0] || null;
        let plan = r0;
        const rich = r0 && (r0.tmdb || (r0.seasons && r0.seasons.length) || Array.isArray(r0.missing) || Array.isArray(r0.still_missing));
        if (!rich) {
          /* 后台任务仅回传摘要；再取一次完整预演（命中 _plan 缓存，通常秒返回） */
          try { const fp = await api('/api/pan/subscriptions/' + id + '/plan', {timeout: 30000}); if (fp && !fp.preparing) plan = fp; } catch (e) {}
          if (!_mine()) return;
        }
        if (plan) renderPlan(id, plan); else { closeDrawer(); toast('预演无结果', 'warn'); }
        return;
      }
      if (s.status === 'cancelled') { const h = $('#ppHint'); if (h) h.textContent = '已取消'; return; }
      if (s.status === 'error') { _failDrawer('预演出错：' + (s.error || '未知错误')); return; }
      const done = int(s.done) || 0, tot = int(s.total) || 0;
      const h = $('#ppHint'); if (h) h.textContent = '正在后台聚合…' + (tot ? '（' + done + '/' + tot + '）' : '');
    } catch (e) {
      fails++;
      if (fails > 3) { _failDrawer('状态刷新失败：' + e.message); return; }
    }
    if (_mine()) setTimeout(tick, 1500);
  };
  setTimeout(tick, 1500);
}
function epChips(arr, cls) {
  if (!arr || !arr.length) return '<span class="small">无</span>';
  return `<div class="ep-list">${arr.map(x => `<span class="ep ${cls || ''}">${esc(x)}</span>`).join('')}</div>`;
}
function planTmdbInfo(p) {
  const t = p.tmdb || {}, c = p.completion || {};
  const meta = [];
  if (t.year) meta.push(t.year);
  if (t.status_cn || t.status) meta.push(t.status_cn || t.status);
  if (t.vote_average) meta.push('评分 ' + t.vote_average);
  if ((t.genres || []).length) meta.push(t.genres.join(' / '));
  if ((t.networks || []).length) meta.push(t.networks.join(' / '));
  const poster = t.poster ? `<img src="${attr(t.poster)}" alt="${esc(t.title || '')}" loading="lazy">` : `<div class="fph">${esc((t.title || '?').slice(0, 1))}</div>`;
  return `<div class="tmdb-info">
    <div class="tmdb-poster">${poster}</div>
    <div class="tmdb-main">
      <div class="tmdb-title">${esc(t.title || '')}${t.original_title ? `<span>${esc(t.original_title)}</span>` : ''}</div>
      <div class="tmdb-meta">${meta.map(esc).join(' · ')}</div>
      ${t.overview ? `<div class="tmdb-overview">${esc(t.overview)}</div>` : ''}
      <div class="tmdb-stats"><span>TMDB ${int(t.number_of_seasons)} 季 ${int(t.number_of_episodes)} 集</span><span class="ok">已有 ${int(c.existing)} 集</span><span class="miss">缺 ${int(c.missing)} 集</span></div>
    </div>
  </div>`;
}
function planSeasons(p) {
  const seasons = (p.seasons || []).filter(s => int(s.episode_count) || (s.episodes || []).length);
  if (!seasons.length) return '';
  return `<div class="season-wall">${seasons.map(s => {
    const eps = s.episodes || [];
    const total = int(s.episode_count) || eps.length;
    const have = s.existing == null ? eps.filter(e => e.existing).length : int(s.existing);
    return `<div class="season-block">
      <div class="season-head"><b>${esc(s.name || ('第 ' + s.season_number + ' 季'))}</b><span>${total} 集 · 已有 ${have}/${total}</span></div>
      <div class="ep-grid">${eps.map(e => `<span class="ep ${e.existing ? 'ok' : 'miss'}" role="img" aria-label="${esc(e.label)} ${e.existing ? '已有' : '缺失'}" title="${e.existing ? '已有' : '缺失'}">${esc(e.label)}</span>`).join('')}</div>
    </div>`;
  }).join('')}</div>`;
}
function planRanking(p) {
  const all = Array.isArray(p.ranking) ? p.ranking : [];
  const rows = all.filter(x => x && !x.err && !x.filtered && (x.title || x.shareCode));
  if (!rows.length) return '';
  const top = rows.slice(0, 5);
  const body = top.map((x, i) => {
    const attrs = x.attrs || {};
    const tags = [];
    if (attrs.res) tags.push(attrs.res);
    if (attrs.codec) tags.push(String(attrs.codec).toUpperCase());
    if (attrs.hdr) tags.push(attrs.hdr === 'dv' ? 'DV' : 'HDR');
    if (attrs.src_type) tags.push(attrs.src_type);
    if (attrs.audio) tags.push(attrs.audio);
    if (attrs.cnsub === true) tags.push('中字');
    else if (attrs.cnsub === false) tags.push('无中字');
    const parts = (x.reasons || []).slice(0, 4).map(esc).join(' · ');
    const score = x.score == null ? '' : Number(x.score).toFixed(1);
    return `<div class="plan-rank-row">
      <div><b>#${i + 1}</b> ${esc(x.title || x.shareCode || '')}</div>
      <div class="small">${x.channel ? esc(x.channel) + ' · ' : ''}${score ? '得分 ' + esc(score) : ''}${tags.length ? ' · ' + tags.map(esc).join(' / ') : ''}${x.blocked ? ' · <span class="tag warn">冷却中</span>' : ''}</div>
      ${parts ? `<div class="small">${parts}</div>` : ''}
    </div>`;
  }).join('');
  return `<details class="plan-rank"><summary>候选优选依据（前 ${top.length} / ${rows.length}）</summary>${body}</details>`;
}
function renderPlan(id, p) {
  const ok = !!p.ok;
  const cov = Array.isArray(p.missing) ? p.missing : (p.covered || []);
  let html = '';
  if (p.tmdb && p.tmdb.id) html += planTmdbInfo(p);
  else html += '<div class="notice warn">未匹配到 TMDB 信息，无法按标准季集判断</div>';
  if (p.seasons && p.seasons.length) html += planSeasons(p);
  else if (ok || p.noreuse || p.no_reuse || ((p.noreuse == null && p.no_reuse == null) && p.still_missing)) {
    const miss = p.still_missing || [], ex = p.existing || [];
    html += `<div class="plan-summary"><div class="plan-box">已有集数<b>${ex.length}</b></div><div class="plan-box">本次可补<b>${cov.length}</b></div><div class="plan-box miss">仍缺<b>${miss.length}</b></div></div>`;
    html += `<div class="small">已有：</div>${epChips(ex)}<div class="small">可补：</div>${epChips(cov)}<div class="small">仍缺：</div>${epChips(miss, 'miss')}`;
  }
  html += planRanking(p);
  if (Array.isArray(p.remapped) && p.remapped.length) html += `<div class="small" style="margin-top:6px">集号换算：${p.remapped.map(x => esc((x.from || '') + ' → ' + (x.to || ''))).join('、')}</div>`;
  if (!ok && p.msg) html += `<div class="notice warn" style="margin-top:10px">${esc(p.msg)}</div>`;
  openDrawer('预演 · ' + (p.target_name || ('订阅 #' + id)), html, {
    sub: '仅预演，不会写入任何文件',
    footer: ok && cov.length ? `<button class="ghost" data-close="1">关闭</button><button class="act" id="planRunBtn">执行补齐 ${cov.length} 集</button>` : `<button class="ghost" data-close="1">关闭</button>`
  });
  const run = $('#planRunBtn');
  if (run) run.onclick = () => { closeDrawer(); runSub(id, run); };
}
async function runSub(id, btn) {
  // P2-12：renderSubs() 会重建卡片，旧 btn 脱离 DOM 后再 disable 无效，新卡片的「执行」
  // 按钮立即可再次点击 → 重复启动。用按 id 的 in-flight 集合挡住重复提交。
  window._RUNNING_SUBS = window._RUNNING_SUBS || {};
  if (window._RUNNING_SUBS[int(id)]) { toast('该订阅正在启动中，请稍候', 'warn'); return; }
  if (!btn || !btn.disabled) {
    if (!(await confirmDialog('将按订阅 #' + id + ' 的计划执行转存，可能写入 123 云盘。继续？', {confirmText:'执行转存', danger:true}))) return;
  }
  window._RUNNING_SUBS[int(id)] = true;
  const isBtn = btn && btn.tagName === 'BUTTON';
  if (isBtn) setBusy(btn, true, '已启动…');
  try {
    const r = await api('/api/pan/subscriptions/' + id + '/run?apply=1', {method: 'POST', body: '{}'});
    if (r && r.started) {
      /* C-3：本地持久回显「运行中」——置 last_status 并即时更新卡/行 chip 与按钮，后续由 subhub:runtime 校正 */
      const x = SUBS.find(s => int(s.id) === int(id)) || null;
      if (x) x.last_status = 'running';
      SUBPROG[int(id)] = Object.assign({}, SUBPROG[int(id)] || {}, {running: true, phase: 'plan'});
      toast('任务已启动', 'ok');
      renderSubs();
      setTimeout(loadSubProgress, 800);
      if (isBtn) { btn.textContent = '运行中…'; btn.disabled = true; }
      return;
    }
    const _whyRaw = String((r && (r.message || r.reason || r.error)) || '');
    // P3-55：后端英文原因映射为中文，避免「already running / not found」直接抛给用户
    const _why = /already\s*running|is\s*running/i.test(_whyRaw) ? '该订阅已在运行，请等本次结束'
      : /not\s*found|no\s*such/i.test(_whyRaw) ? '未找到该订阅，可能已被删除'
      : (_whyRaw || '可能已在运行或队列未接受，请查看任务页');
    toast('任务未启动：' + _why, 'warn');
  } catch (e) { toast('启动失败：' + e.message, 'err'); }
  finally { if (isBtn) setBusy(btn, false); delete window._RUNNING_SUBS[int(id)]; }
}
async function stopSub(id, btn) {
  if (!(await confirmDialog('停止订阅 #' + id + ' 的运行？任务会在下一个检查点退出。', {confirmText: '停止', danger: true}))) return;
  const isBtn = btn && btn.tagName === 'BUTTON';
  if (isBtn) setBusy(btn, true, '停止中…');
  try {
    const r = await api('/api/pan/subscriptions/stop', {method: 'POST', body: JSON.stringify({id: Number(id)})});
    toast((r && r.running) ? '已请求停止，运行将在下一个检查点退出' : '当前无运行中的任务', (r && r.running) ? 'ok' : '');
    setTimeout(() => loadSubs(true), 800);
  } catch (e) {
    toast('停止失败：' + e.message, 'err');
    if (isBtn) setBusy(btn, false);
  }
}
let _bpTimer = null;
let _BP_GEN = 0;   // P2-13：轮次代次。openDrawer 复用 #drawerMask，旧 tick await 返回后会
                   // 用 $('#bpBody') 重新查询命中「新抽屉」的同 ID 元素并串写。tick 每次 await
                   // 后校验代次，过期即退出（不写、不挂定时器）。
function _bpStop() { if (_bpTimer) { clearTimeout(_bpTimer); _bpTimer = null; } }
function _bpRow(x) {
  if (x.state === 'pending') return `<tr><td><b>${esc(x.name || x.id)}</b></td><td><span class="status warn">排队中</span></td><td class="small">${esc('等待后台计算…')}</td><td></td></tr>`;
  if (x.state === 'cancelled') return `<tr><td><b>${esc(x.name || x.id)}</b></td><td><span class="status warn">已取消</span></td><td class="small">${esc('未计算')}</td><td></td></tr>`;
  const noHash = x.no_reuse, noEp = x.no_episode;
  const tag = x.ok ? '<span class="status ok">有源</span>' : (noHash ? '<span class="status warn">无 123 哈希</span>' : (noEp ? '<span class="status warn">未识别集号</span>' : '<span class="status warn">无源/异常</span>'));
  return `<tr><td><b>${esc(x.name || x.id)}</b></td><td>${tag}</td><td class="small">${esc(clip(x.msg || '', 150))}</td><td><button class="btn-mini" onclick="panPlan(${x.id},this)">详情</button></td></tr>`;
}
async function batchPlan(btn) {
  const ids = [...SUBSEL];
  if (!ids.length) { toast('请先勾选要预演的订阅', 'err'); return; }
  setBusy(btn, true, '预演中…');
  try {
    const r = await api('/api/pan/subscriptions/batch/plan', {method: 'POST', body: JSON.stringify({ids}), timeout: 15000});
    const job = r && r.job; _planOwner = (r && r.owner) || '';
    if (!job) { toast('没有订阅', 'warn'); return; }
    const total = int(r.total) || 0;
    _bpStop();
    const _gen = ++_BP_GEN;   // P2-13：新一轮预演，作废旧轮次的在途 tick
    openDrawer('批量预演 · 后台任务', `
      <div class="row" style="display:flex;align-items:center;gap:10px;margin-bottom:10px">
        <span id="bpProg" class="small">后台计算中 0/${total}…</span>
        <button id="bpCancel" class="ghost btn-mini">取消</button>
      </div>
      <div class="table-wrap"><table><thead><tr><th>订阅</th><th>结果</th><th>摘要</th><th></th></tr></thead><tbody id="bpBody"><tr><td colspan="4" class="small">排队中…</td></tr></tbody></table></div>`,
      {sub: '批量预演只读，不写入文件；后台计算，关闭抽屉即停止刷新'});
    let fails = 0;
    const tick = async () => {
      _bpTimer = null;
      // P2-13：轮次已切换（新的 batchPlan 打开了新抽屉）→ 旧 tick 直接退出，
      // 不写新抽屉、不重挂定时器。
      if (_gen !== _BP_GEN) return;
      // 抽屉已关闭（节点被移除）→ 停止轮询
      const bodyEl = $('#bpBody'), progEl = $('#bpProg');
      if (!bodyEl || !progEl) { _bpStop(); return; }
      try {
        const s = await api('/api/pan/subscriptions/batch/plan/status?job=' + encodeURIComponent(job), {timeout: 15000});
        if (_gen !== _BP_GEN) return;   // await 期间轮次可能已切换，避免串写新抽屉
        fails = 0;
        const res = s.results || [];
        bodyEl.innerHTML = res.map(_bpRow).join('') || '<tr><td colspan="4" class="small">没有订阅</td></tr>';
        const done = int(s.done) || 0, tot = int(s.total) || total;
        progEl.textContent = '后台计算中 ' + done + '/' + tot + '…';
        if (s.status === 'done') { progEl.textContent = '完成 ' + done + '/' + tot; _bpStop(); return; }
        if (s.status === 'cancelled') { progEl.textContent = '已取消（' + done + '/' + tot + '）'; _bpStop(); return; }
        if (s.status === 'error') { progEl.textContent = '计算出错'; toast('批量预演出错：' + (s.error || '未知错误'), 'err'); _bpStop(); return; }
      } catch (e) {
        fails++;
        if (fails > 3) { _bpStop(); const pe = $('#bpProg'); if (pe) pe.textContent = '刷新失败，已停止刷新'; toast('状态刷新失败：' + e.message, 'err'); return; }
      }
      _bpTimer = setTimeout(tick, 1500);
    };
    const cbtn = $('#bpCancel');
    if (cbtn) cbtn.onclick = async () => {
      _bpStop();
      try { await api('/api/pan/subscriptions/batch/plan/cancel', {method: 'POST', body: JSON.stringify({job, owner: _planOwner})}); } catch (e) {}
      const pe = $('#bpProg'); if (pe) pe.textContent = '已取消';
      cbtn.disabled = true;
    };
    // 抽屉被关闭（点 ✕/遮罩/data-close）时立即停表；DOM 检测在 tick 内兜底
    const mask = $('#drawerMask');
    if (mask) {
      const _mk = e => { if (e.target === mask || e.target.closest('[data-close]')) _bpStop(); };
      mask.addEventListener('click', _mk);
      // Phase5：解绑，避免随 mask 复用累积监听
      if (window._bpMaskCleanup) { try { window._bpMaskCleanup(); } catch (_) {} }
      window._bpMaskCleanup = () => { try { mask.removeEventListener('click', _mk); } catch (_) {} };
    }
    tick();
  } catch (e) { toast('批量预演失败：' + e.message, 'err'); }
  finally { setBusy(btn, false); }
}
async function batchRun(btn) {
  const ids = [...SUBSEL];
  if (!SUBSEL.size) { toast('请先选择订阅', 'err'); return; }
  if (!(await confirmDialog('将对 ' + SUBSEL.size + ' 个订阅写入 123 并执行转存，是否继续？', {confirmText:'执行', danger:true}))) return;
  setBusy(btn, true, '启动中…');
  try {
    const r = await api('/api/pan/subscriptions/batch/run', {method: 'POST', body: JSON.stringify({ids, apply: true})});
    const started = (r.started || []).length;
    const full = (r.skipped_full || []).length;
    const dup = (r.skipped_dup || []).length;
    const dis = Array.isArray(r.disabled) ? r.disabled.length : (Number(r.disabled || 0) || 0);
    // T-02 回执：展示 已启动 / 队列满 / 重复 / 已停用
    const _parts = ['已启动 ' + started];
    if (full) _parts.push('队列满 ' + full);
    if (dup) _parts.push('重复跳过 ' + dup);
    if (dis) _parts.push('已停用 ' + dis);
    toast(_parts.join(' · '), started > 0 ? 'ok' : 'warn');
    // M-22：批量执行后在卡内就地回显进度，不强制跳页
    setTimeout(loadSubProgress, 800);
  } catch (e) { toast('批量执行失败：' + e.message, 'err'); }
  finally { setBusy(btn, false); }
}

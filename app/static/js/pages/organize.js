/* organize.js — 123 /EMBY 库级 TMDB 审计与整理 */
const ORG = { audit: null, cat: '', q: '', onlyIssues: true, sel: new Set(), job: 0, applying: 0, auditTimer: 0, applyTimer: 0, pollGen: 0, applyGen: 0, loadGen: 0 };
/* R4-E P1-2：审计轮询与整理轮询原本共用 ORG.timer —— 后启动的一方会 clearInterval 掉另一方，
   表现为「整理完成没有 toast / 列表不刷新」或「审计结果不再轮询」。拆成两个独立句柄，各自只停自己。 */
function orgStopAuditPoll() { if (ORG.auditTimer) { clearInterval(ORG.auditTimer); ORG.auditTimer = 0; } }
function orgStopApplyPoll() { if (ORG.applyTimer) { clearInterval(ORG.applyTimer); ORG.applyTimer = 0; } }

function orgExport(e) {
  if (e) e.preventDefault();
  const u = (typeof BASE !== 'undefined' ? BASE : '') + '/api/library/audit/export?format=csv';
  window.open(u, '_blank', 'noopener');
}

function orgIssueLabel(x) {
  const map = {
    no_year: '缺年份', name_mismatch: '目录名不符', wrong_category: '分类错误',
    flat_files: '文件未分季', duplicate_episode: '重复集', unparsed_file: '未识别文件',
    missing_episode: '缺集', extra_episode: '多余集', file_name_mismatch: '文件名不符',
    duplicate_folder: '重复目录', parallel_versions: '同名不同版本',
    different_versions: '不同 TMDB 版本', ambiguous: '待确认', unmatched: '未匹配',
    season_layout_mismatch: '季结构不一致'
  };
  return map[x] || x;
}

function orgStatusBadge(st) {
  if (st === 'matched') return '<span class="badge ok">已匹配</span>';
  if (st === 'ambiguous') return '<span class="badge warn">待确认</span>';
  return '<span class="badge err">未匹配</span>';
}

function orgFiltered() {
  const q = (ORG.q || '').trim().toLowerCase();
  return ((ORG.audit && ORG.audit.items) || []).filter(x => {
    if (ORG.cat && x.category !== ORG.cat) return false;
    if (ORG.onlyIssues && !(x.issues || []).length) return false;
    if (!q) return true;
    return String(x.current_name || '').toLowerCase().includes(q) ||
      String((x.match || {}).title || '').toLowerCase().includes(q) ||
      String((x.match || {}).target_name || '').toLowerCase().includes(q);
  });
}

function orgRenderSummary() {
  const el = $('#orgSummary');
  if (!el) return;
  const s = (ORG.audit && ORG.audit.summary) || {};
  const when = (ORG.audit && ORG.audit.generated_at) || '尚未审计';
  el.innerHTML = `<div class="card-head"><h3>库级审计</h3><span class="small">${esc(when)}</span></div>
    <div class="kpis" style="display:grid;grid-template-columns:repeat(auto-fit,minmax(110px,1fr));gap:10px">
      ${[['条目', s.total || 0], ['已匹配', s.matched || 0], ['待确认', s.ambiguous || 0],
         ['未匹配', s.unmatched || 0], ['不合规', s.noncompliant || 0],
         ['缺集', s.missing_episode || 0], ['重复副本', s.duplicates || 0],
         ['同名版本', s.parallel_versions || 0]].map(([k, v]) =>
        // P3-42：与仪表盘等页一致——标签在上、数值在下
        `<div class="kpi"><div class="kl">${esc(k)}</div><div class="kv">${Number(v)}</div></div>`).join('')}
    </div>`;
}

function orgRenderRows() {
  const tb = $('#orglist');
  if (!tb) return;
  const rows = orgFiltered();
  if (!rows.length) {
    stateView(tb, { empty: ORG.audit ? '没有匹配条目' : '还没有审计结果，点击“扫描全库”开始' });
    return;
  }
  tb.innerHTML = rows.map(x => {
    const m = x.match || {};
    const c = x.completion || {};
    const issues = (x.issues || []).map(i => `<span class="tag">${esc(orgIssueLabel(i))}</span>`).join('');
    const checked = ORG.sel.has(x.id) ? 'checked' : '';
    return `<tr data-org-id="${attr(x.id)}">
      <td><input type="checkbox" class="orgck" data-id="${attr(x.id)}" ${checked} aria-label="选择 ${attr(x.current_name)}"></td>
      <td><div class="strong">${esc(x.current_name)}</div><div class="small mono">${esc(x.category)} · ${Number(x.total_files || 0)} 文件</div></td>
      <td>${m.status === 'matched' ? `<div>${esc(m.target_name || '')}</div><div class="small">${esc(m.media_type || '')} · TMDB ${esc(m.tmdb_id || '')}${m.year ? ' · ' + esc(m.year) : ''}</div>` : orgStatusBadge(m.status)}</td>
      <td>${issues || '<span class="small">—</span>'}</td>
      <td>${m.status === 'matched' && c.expected ? `${Number(c.existing || 0)}/${Number(c.expected || 0)}${Number(c.missing || 0) ? ` <span class="badge warn">缺 ${Number(c.missing)}</span>` : ''}` : '<span class="small">—</span>'}</td>
      <td><button class="btn-mini" onclick="orgDetail('${attrJS(x.id)}')">详情</button></td>
    </tr>`;
  }).join('');
  tb.querySelectorAll('.orgck').forEach(ck => ck.addEventListener('change', () => {
    if (ck.checked) ORG.sel.add(ck.dataset.id); else ORG.sel.delete(ck.dataset.id);
    orgRenderBar();
  }));
}

function orgRenderBar() {
  const el = $('#orgBar');
  if (!el) return;
  el.innerHTML = `<span class="small">已选 <b>${ORG.sel.size}</b> 条</span>
    <button class="ghost btn-mini" onclick="orgSelectAll(true)">全选当前</button>
    <button class="ghost btn-mini" onclick="orgSelectAll(false)">清空</button>
    <button class="act btn-mini" onclick="orgPreview()" ${ORG.sel.size ? '' : 'disabled'}>预演选中</button>
    <button class="primary btn-mini" onclick="orgApply()" ${(ORG.sel.size && !ORG.applying) ? '' : 'disabled'}>${ORG.applying ? '执行中…' : '执行选中'}</button>`;
}

function orgRender() {
  orgRenderSummary();
  orgRenderRows();
  orgRenderBar();
}

async function loadOrganize(refresh) {
  if (ORG.audit && !refresh) { orgRender(); return; }
  const _gen = (ORG.loadGen = (ORG.loadGen || 0) + 1);   // P2-26：代次守卫，旧响应不得覆盖新结果
  stateView('#orglist', { loading: true, text: '读取审计结果…' });
  try {
    const r = await api('/api/library/audit' + (refresh ? '?refresh=1' : ''), { timeout: 30000 });
    if (_gen !== ORG.loadGen) return;
    if (r && r.running) {
      ORG.job = Number(r.job || 0);
      if (r.audit) { ORG.audit = r.audit; orgRender(); }
      orgPoll(ORG.job);
      return;
    }
    ORG.audit = r || {};
    ORG.sel.clear();
    orgRender();
    loadOrgManifests();
  } catch (e) {
    if (_gen !== ORG.loadGen) return;
    stateView('#orglist', { error: e, retry: () => loadOrganize(refresh), text: '审计加载失败：' + e.message });
  }
}

function orgSetJobText(t) { const box = $('#orgJob'); if (box) box.innerHTML = `<span class="small">${esc(t)}</span>`; }

function orgPoll(jid) {
  orgStopAuditPoll();
  if (!jid) return;
  // P2-26：每轮建新 timer 即作废旧轮次。旧 tick 在 await 返回后若发现代次已变，
  // 不得停掉新一轮轮询（现在只停自己这一路）也不得用旧响应驱动渲染。
  const _gen = ++ORG.pollGen;
  orgSetJobText(`审计任务 #${jid} 运行中…`);
  ORG.auditTimer = setInterval(async () => {
    try {
      const r = await api('/api/jobs/' + jid, { timeout: 12000 });
      if (_gen !== ORG.pollGen) return;   // 已被新一轮取代
      if (!r || !r.ok) return;
      if (r.status === 'running' || r.status === 'queued') return;
      orgStopAuditPoll();   // 只停自己，不误杀整理轮询
      orgSetJobText(r.message || '审计结束');
      ORG.audit = null;
      await loadOrganize(false);
    } catch (e) { /* 下一次再试 */ }
  }, 3000);
}

function orgSelectAll(on) {
  if (on) orgFiltered().forEach(x => ORG.sel.add(x.id)); else ORG.sel.clear();
  orgRenderRows(); orgRenderBar();
}

function orgSetCat(v) { ORG.cat = v; orgRenderRows(); orgRenderBar(); }
function orgSetIssues(on) { ORG.onlyIssues = !!on; orgRenderRows(); }
let _orgSearchT = 0;
function orgSearch(v) {
  ORG.q = v;
  // P2-10：输入防抖，停止打字 200ms 后才重建审计表
  clearTimeout(_orgSearchT);
  _orgSearchT = setTimeout(orgRenderRows, 200);
}

async function orgPreview() {
  const ids = [...ORG.sel];
  if (!ids.length) return;
  openDrawer('预演库整理', '<div class="empty">生成预览…</div>', { sub: '只读，不会修改 123 文件' });
  const body = $('#drawerMask .drawer-body');
  try {
    const r = await api('/api/library/audit/apply', {
      method: 'POST', body: JSON.stringify({ item_ids: ids, dry_run: true }), timeout: 60000
    });
    if (!r || !r.ok) throw new Error((r && r.error) || '预演失败');
    body.innerHTML = (r.items || []).map(x => `<div class="card" style="padding:12px">
      <div class="card-head"><h3>${esc(x.current || '')}</h3>${x.ok ? '<span class="badge ok">可执行</span>' : '<span class="badge err">需处理</span>'}</div>
      ${x.error ? `<div class="notice warn">${esc(x.error)}</div>` : ''}
      <div class="small">目标：${esc(x.target_category || '')} / ${esc(x.target_name || '')}</div>
      ${(x.warnings || []).map(w => `<div class="small">⚠ ${esc(w)}</div>`).join('')}
      ${(x.plans || []).length ? `<div class="table-wrap" style="margin-top:8px"><table><thead><tr><th>原文件</th><th>目标文件</th></tr></thead><tbody>${x.plans.slice(0, 80).map(p => `<tr><td class="mono small">${esc(p.old || '')}</td><td class="mono small">${esc(p.new || '')}</td></tr>`).join('')}</tbody></table></div>` : '<div class="small">无文件级改动</div>'}
    </div>`).join('') || '<div class="empty">没有可执行条目</div>';
  } catch (e) {
    body.innerHTML = `<div class="notice warn">预演失败：${esc(e.message)}</div>`;
  }
}

async function orgApply() {
  // Phase5：in-flight 守卫——避免并发两次 apply 在同一批条目上（后端 library_apply 无跨请求互斥）。
  if (window._orgApplyBusy) { toast('整理已在进行中，请稍候', 'warn'); return; }
  // P2-32：整理任务运行期间（可能数分钟）不再接受第二次提交；后端有锁，重复提交只会先提示「已启动」再失败
  if (ORG.applying) { toast('整理任务 #' + ORG.applying + ' 仍在运行，请等它结束', 'warn'); return; }
  const ids = [...ORG.sel];
  if (!ids.length) return;
  const ok = await confirmDialog(`将对 ${ids.length} 个条目执行目录移动/改名/文件整理。会先生成 manifest，可用 manifest 回滚；确认执行？`, {
    title: '确认整理 123 文件', confirmText: '确认执行'
  });
  if (!ok) return;
  if (window._orgApplyBusy || ORG.applying) { toast('整理已在进行中，请稍候', 'warn'); return; }
  window._orgApplyBusy = true;
  try {
    const r = await api('/api/library/audit/apply', {
      method: 'POST', body: JSON.stringify({ item_ids: ids, dry_run: false, confirm: true }), timeout: 30000
    });
    if (!r || !r.ok) throw new Error((r && r.error) || '启动失败');
    toast('已启动整理任务 #' + r.job, 'ok');
    ORG.job = Number(r.job || 0);
    ORG.applying = ORG.job;
    orgRenderBar();   // 「执行选中」置灰为「执行中…」，选择保留到终态
    orgSetJobText(`整理任务 #${ORG.job} 运行中…`);
    orgPollApply(ORG.job);
  } catch (e) { toast('执行失败：' + e.message, 'err'); }
  finally { window._orgApplyBusy = false; }
}

function orgPollApply(jid) {
  if (!jid) return;
  // Phase5：独立 timer 句柄（不再与审计轮询共用），重入时只清自己；每 tick 有 in-flight 守卫。
  orgStopApplyPoll();
  let _inflight = false;
  const _agen = ++ORG.applyGen;
  ORG.applyTimer = setInterval(async () => {
    if (_inflight) return;
    _inflight = true;
    try {
      const r = await api('/api/jobs/' + jid, { timeout: 12000 });
      if (_agen !== ORG.applyGen) return;   // 已被新一轮取代
      if (!r || !r.ok) return;
      if (r.status === 'running' || r.status === 'queued') {
        // P2-32：运行中把最新进度写到 #orgJob，页面看得到「在跑」
        orgSetJobText('整理任务 #' + jid + ' 运行中…' + (r.message ? ' ' + clip(r.message, 60) : ''));
        return;
      }
      orgStopApplyPoll();
      ORG.applying = 0;
      orgRenderBar();
      orgSetJobText('整理任务 #' + jid + ' 已结束：' + (r.message || r.status));
      toast(r.message || '整理结束', r.status === 'done' ? 'ok' : 'err');
      ORG.audit = null; ORG.sel.clear();
      await loadOrganize(false);
      loadOrgManifests();
    } catch (e) { /* retry */ }
    finally { _inflight = false; }
  }, 3000);
}

function orgDetail(id) {
  const x = ((ORG.audit && ORG.audit.items) || []).find(i => String(i.id) === String(id));
  if (!x) return;
  const m = x.match || {};
  const c = x.completion || {};
  const cands = (x.candidates || []).map(k => `<div class="small" style="padding:6px 0;border-bottom:1px solid var(--line)">
    ${esc(k.title || '')} ${k.year ? '(' + esc(k.year) + ')' : ''} · ${esc(k.media_type || '')} · TMDB ${esc(k.id || '')}
    <button class="btn-mini" onclick="orgOverride('${attrJS(x.id)}','${attrJS(k.id)}','${attrJS(k.media_type || 'tv')}','${attrJS(k.title || '')}')">采用</button>
  </div>`).join('');
  const actions = (x.actions || []).map(a => `<div class="small">• ${esc(a.label || a.type)}</div>`).join('') || '<div class="small">无自动动作</div>';
  openDrawer('库整理 · ' + (x.current_name || ''), `
    <div class="card" style="padding:12px">
      <div class="card-head"><h3>${esc(x.current_name || '')}</h3>${orgStatusBadge(m.status)}</div>
      <div class="small mono">${esc(x.category)} · ${esc(x.folder_id)} · ${Number(x.total_files || 0)} 文件</div>
      ${m.status === 'matched' ? `<p>目标：<b>${esc(m.target_name || '')}</b> · ${esc(m.target_category || '')}<br>
        TMDB ${esc(m.tmdb_id || '')} · ${esc(m.media_type || '')} · 季 ${esc(m.number_of_seasons || 0)} · 集 ${esc(m.number_of_episodes || 0)}</p>
        <p class="small">完整度：${Number(c.existing || 0)}/${Number(c.expected || 0)}，缺 ${Number(c.missing || 0)}，多 ${Number(c.extra || 0)}</p>` : `<p class="small">${esc(m.reason || '需人工确认')}</p>`}
      <div>${(x.issues || []).map(i => `<span class="tag">${esc(orgIssueLabel(i))}</span>`).join('')}</div>
      <h4>动作</h4>${actions}
      ${cands ? `<h4>TMDB 候选</h4>${cands}` : ''}
    </div>`, { sub: '采用候选后会写入 override，并需要重新审计' });
}

async function orgOverride(itemId, tmdbId, mediaType, title) {
  try {
    const r = await api('/api/library/audit/override', {
      method: 'POST', body: JSON.stringify({ item_id: itemId, tmdb_id: Number(tmdbId), media_type: mediaType, title: title })
    });
    if (!r || !r.ok) throw new Error((r && r.error) || '写入失败');
    toast('已记录 override，重新审计后生效', 'ok');
    closeDrawer();
  } catch (e) { toast('设置失败：' + e.message, 'err'); }
}

async function loadOrgManifests() {
  const el = $('#orgManifests');
  if (!el) return;
  try {
    const r = await api('/api/library/manifests', { timeout: 12000 });
    const rows = (r && r.manifests) || [];
    el.innerHTML = `<div class="card-head"><h3>执行记录 / 回滚</h3><span class="small">${rows.length} 条</span></div>` +
      (rows.length ? `<div class="table-wrap"><table><thead><tr><th>manifest</th><th>时间</th><th>状态</th><th>条目</th><th>操作</th></tr></thead><tbody>${rows.map(x => `<tr>
        <td class="mono small">${esc(x.id)}</td><td class="small">${esc(x.created_at || '')}</td>
        <td>${esc(x.status || '')}</td><td>${Number(x.items || 0)}</td>
        <td><button class="btn-mini" onclick="orgRollback('${attrJS(x.id)}')">回滚</button></td></tr>`).join('')}</tbody></table></div>` : '<div class="empty">还没有执行记录</div>');
  } catch (e) { el.innerHTML = `<div class="small">执行记录加载失败：${esc(e.message)}</div>`; }
}

async function orgRollback(mid) {
  const ok = await confirmDialog('按 manifest 逆序恢复改名/移动？回收站里的空目录需要手动恢复。', { title: '回滚整理', confirmText: '回滚' });
  if (!ok) return;
  try {
    const r = await api('/api/library/audit/rollback', {
      method: 'POST', body: JSON.stringify({ manifest_id: mid, confirm: true }), timeout: 60000
    });
    toast(r && r.ok ? '回滚完成' : ('回滚部分完成：' + ((r && r.errors || []).join('; '))), r && r.ok ? 'ok' : 'err');
    loadOrgManifests(); ORG.audit = null; await loadOrganize(false);
  } catch (e) { toast('回滚失败：' + e.message, 'err'); }
}

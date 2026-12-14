/* heal.js — 订阅自愈与错集修复 */
let HEAL = { report: null, state: null, running: false, job: 0, timer: 0, gen: 0, busy: false, only: true };

function healStatus(x) {
  if (x.scan_error) return ['扫描失败', 'bad'];
  if (x.needs_attention) return ['待修复', 'warn'];
  return ['正常', 'ok'];
}

function healCountsText(c) {
  c = c || {};
  const bits = [];
  if (int(c.wrong_episode)) bits.push('错集 ' + int(c.wrong_episode));
  if (int(c.duplicate_episode)) bits.push('重复 ' + int(c.duplicate_episode));
  if (int(c.out_of_range)) bits.push('越界 ' + int(c.out_of_range));
  if (int(c.missing_episode)) bits.push('缺集 ' + int(c.missing_episode));
  if (int(c.parallel_versions)) bits.push('多版本 ' + int(c.parallel_versions));
  if (int(c.unparsed_file)) bits.push('未识别 ' + int(c.unparsed_file));
  return bits.join(' · ') || '未发现错集、重复、越界或缺集';
}

function healActionBody(a) {
  const typ = a.type;
  if (typ === 'rename') {
    const plans = a.plans || [];
    if (!plans.length) return '';
    return `<details class="sh-detail"><summary>查看改名预览（${plans.length} 个文件）</summary>
      <div class="sh-rename-list">${plans.slice(0, 30).map(p =>
        `<div class="sh-rename-row"><div class="mono small sh-old">${esc(p.old || '')}</div>
          <div class="mono small sh-new">→ ${esc(p.new || '')}</div>
          ${p.reason ? `<div class="small">${esc(p.reason)}</div>` : ''}</div>`).join('')}
      ${plans.length > 30 ? `<div class="small">…其余 ${plans.length - 30} 个</div>` : ''}</div></details>`;
  }
  if (typ === 'dedup') {
    const rows = a.files || [];
    return `<details class="sh-detail"><summary>查看重复副本（${rows.length} 个，进 123 回收站）</summary>
      <div class="sh-rename-list">${rows.slice(0, 30).map(p =>
        `<div class="sh-rename-row"><div class="mono small">${esc(p.name || '')}</div>
          <div class="small">S${String(int(p.season)).padStart(2, '0')}E${String(int(p.episode)).padStart(2, '0')} · 保留 ${esc(p.keep_name || p.keep_file_id || '')}</div></div>`).join('')}
      ${rows.length > 30 ? `<div class="small">…其余 ${rows.length - 30} 个</div>` : ''}</div></details>`;
  }
  if (typ === 'supplement') {
    const eps = a.missing_episodes || [];
    return `<div class="small sh-missing">缺集：${esc(eps.slice(0, 40).join('、'))}${eps.length > 40 ? '…' : ''}</div>`;
  }
  if (typ === 'season_map') {
    return `<div class="small sh-suggest-line"><code>${esc(a.season_map || '')}</code>
      ${a.confidence ? `<span class="tag">置信度 ${esc({ high: '高', medium: '中', low: '低' }[a.confidence] || a.confidence)}</span>` : ''}
      ${a.reason ? `<div>${esc(a.reason)}</div>` : ''}</div>`;
  }
  return '';
}

function healCard(x) {
  const st = healStatus(x);
  const sid = int(x.subscription_id);
  const acts = (x.actions || []).filter(a => a.executable);
  const manual = (x.actions || []).filter(a => !a.executable);
  const issues = x.issues || [];
  const season = int(x.season) > 0 ? ('第 ' + int(x.season) + ' 季') : '未限定季';
  return `<div class="card sh-card" id="shcard-${sid}">
    <div class="sh-card-head">
      <div class="sh-title">
        ${acts.length ? `<input type="checkbox" class="sh-sel" data-sid="${sid}" aria-label="选择 ${attr(x.name || '')}">` : ''}
        <div><b>${esc(x.name || ('#' + sid))}</b>
          <span class="tag">${esc(season)}</span>
          ${x.category ? `<span class="tag">${esc(x.category)}</span>` : ''}
          ${x.folder_name ? `<span class="small mono sh-folder">${esc(x.folder_name)}</span>` : ''}
        </div>
      </div>
      <span class="dx-status ${st[1]}">${esc(st[0])}</span>
    </div>
    <div class="small sh-counts">${esc(healCountsText(x.counts))}</div>
    ${issues.length ? `<div class="dx-issues sh-issues">${issues.slice(0, 8).map(i =>
      `<div class="dx-issue ${esc(i.level || 'info')}"><b>${esc(i.title || i.code || '')}</b>
        <div class="small">${esc(i.detail || '')}</div></div>`).join('')}</div>` : ''}
    ${acts.length ? `<div class="sh-actions">${acts.map(a => `<label class="sh-act-row">
      <input type="checkbox" class="sh-act" data-sid="${sid}" value="${attr(a.type || '')}" checked>
      <div class="sh-act-body"><div><b>${esc(a.label || a.type || '')}</b></div>${healActionBody(a)}</div>
    </label>`).join('')}</div>` : '<div class="small sh-noact">当前没有可自动执行的修复动作。</div>'}
    ${manual.length ? `<div class="sh-manual">${manual.map(a => `<div class="notice">${esc(a.label || '需人工确认')}</div>`).join('')}</div>` : ''}
  </div>`;
}

function healSummary() {
  const el = $('#shsummary');
  if (!el) return;
  const rep = HEAL.report || {};
  const sm = rep.summary || {};
  const kpis = [
    ['待处理', sm.needs_attention || 0], ['错集', sm.wrong_episode || 0],
    ['重复', sm.duplicate_episode || 0], ['越界', sm.out_of_range || 0],
    ['缺集', sm.missing_episode || 0], ['季图建议', sm.season_map || 0],
    ['扫描失败', sm.scan_error || 0],
  ];
  el.innerHTML = `<div class="card-head"><h2>自愈概览</h2><span class="small">${esc(rep.generated_at || '尚未检查')}</span></div>
    <div class="sh-kpis">${kpis.map(([k, v]) =>
      `<div class="kpi"><div class="kl">${esc(k)}</div><div class="kv">${Number(v)}</div></div>`).join('')}</div>`;
}

function healStateBar() {
  const el = $('#shsettings');
  if (!el) return;
  const st = HEAL.state || {};
  el.innerHTML = `<label class="setcheck"><input type="checkbox" id="shauto" ${st.enabled ? 'checked' : ''}>开启定期检查（只生成计划，不自动改库）</label>
    <label class="small sh-interval">每 <input type="number" id="shinterval" min="1" max="720" value="${int(st.interval_hours) || 12}"> 小时</label>
    <button class="ghost btn-mini" onclick="healSaveSettings()">保存设置</button>
    <span class="small">上次检查：${esc(st.last_run || '—')}</span>`;
}

function healRender() {
  healSummary();
  healStateBar();
  const body = $('#shbody');
  if (!body) return;
  const rep = HEAL.report;
  const items = (rep && rep.items) || [];
  const list = items.filter(x => !HEAL.only || x.needs_attention || x.scan_error);
  if (!list.length) {
    body.innerHTML = items.length
      ? '<div class="empty">当前订阅均无异常；取消「只看异常」可查看全部。</div>'
      : `<div class="empty">${HEAL.running ? '正在检查订阅…' : '还没有检查结果，点击「立即检查」开始。'}</div>`;
    return;
  }
  body.innerHTML = `<div class="sh-list-head">
      <span class="small">共 ${items.length} 条订阅，显示 ${list.length} 条</span>
      <div class="sh-list-tools">
        <label class="setcheck"><input type="checkbox" ${HEAL.only ? 'checked' : ''} onchange="healOnly(this.checked)">只看异常</label>
        <button class="ghost btn-mini" onclick="healSelectAll(true)">全选可修复</button>
        <button class="ghost btn-mini" onclick="healSelectAll(false)">清空</button>
        <button class="primary btn-mini" id="shApplyBtn" onclick="healApplySelected()">执行选中修复</button>
      </div>
    </div>` + list.map(healCard).join('');
}

function healOnly(v) { HEAL.only = !!v; healRender(); }

function healSelectAll(on) {
  document.querySelectorAll('.sh-sel').forEach(ck => { ck.checked = !!on; });
}

function healSelectedItems() {
  const items = [];
  document.querySelectorAll('.sh-sel:checked').forEach(ck => {
    const sid = int(ck.dataset.sid);
    const acts = [];
    document.querySelectorAll('.sh-act:checked').forEach(ac => {
      if (int(ac.dataset.sid) === sid && acts.indexOf(ac.value) < 0) acts.push(ac.value);
    });
    if (acts.length) items.push({ subscription_id: sid, actions: acts });
  });
  return items;
}

async function healSaveSettings() {
  const auto = $('#shauto'), iv = $('#shinterval');
  try {
    const r = await api('/api/selfheal/settings', {
      method: 'POST',
      body: JSON.stringify({
        enabled: !!(auto && auto.checked),
        interval_hours: int(iv && iv.value) || 12,
      })
    });
    HEAL.state = (r && r.state) || HEAL.state;
    healStateBar();
    toast('已保存自愈设置', 'ok');
  } catch (e) { toast('保存失败：' + (e.message || e), 'err'); }
}

function healStopPoll() {
  if (HEAL.timer) { clearInterval(HEAL.timer); HEAL.timer = 0; }
}

function healPoll(jid) {
  healStopPoll();
  if (!jid) return;
  const gen = ++HEAL.gen;
  HEAL.running = true;
  const prog = $('#shprogress');
  if (prog) prog.textContent = '检查任务 #' + jid + ' 运行中…';
  HEAL.timer = setInterval(async () => {
    try {
      const r = await api('/api/jobs/' + int(jid), { timeout: 12000 });
      if (gen !== HEAL.gen) return;
      if (!r || !r.ok) return;
      if (r.status === 'running' || r.status === 'queued') {
        if (prog) prog.textContent = (r.message || ('检查任务 #' + jid + ' 运行中…'));
        return;
      }
      healStopPoll();
      HEAL.running = false;
      if (prog) prog.textContent = r.message || '检查结束';
      toast(r.message || '检查结束', r.status === 'done' ? 'ok' : 'err');
      await loadHeal();
    } catch (e) { /* retry */ }
  }, 2500);
}

async function loadHeal() {
  const gen = ++HEAL.gen;
  try {
    const r = await api('/api/selfheal', { timeout: 20000 });
    if (gen !== HEAL.gen) return;
    HEAL.report = (r && r.report) || null;
    HEAL.state = (r && r.state) || {};
    HEAL.running = !!(r && r.running);
    HEAL.job = int(r && r.job);
    healRender();
    if (HEAL.running && HEAL.job) {
      healStopPoll();
      const pgen = ++HEAL.gen;
      const prog = $('#shprogress');
      if (prog) prog.textContent = '检查任务 #' + HEAL.job + ' 运行中…';
      HEAL.timer = setInterval(async () => {
        try {
          const j = await api('/api/jobs/' + HEAL.job, { timeout: 12000 });
          if (pgen !== HEAL.gen) return;
          if (!j || !j.ok) return;
          if (j.status === 'running' || j.status === 'queued') {
            if (prog) prog.textContent = j.message || '检查中…';
            return;
          }
          healStopPoll();
          HEAL.running = false;
          if (prog) prog.textContent = j.message || '检查结束';
          toast(j.message || '检查结束', j.status === 'done' ? 'ok' : 'err');
          await loadHeal();
        } catch (e) { /* retry */ }
      }, 2500);
    }
  } catch (e) {
    if (gen !== HEAL.gen) return;
    const body = $('#shbody');
    if (body) body.innerHTML = '<div class="empty">自愈数据加载失败：' + esc(e.message || e) + '</div>';
  }
}

async function healRun() {
  if (HEAL.busy || HEAL.running) { toast('自愈检查正在进行中', 'warn'); return; }
  HEAL.busy = true;
  const btn = $('#shRun'); if (btn) btn.disabled = true;
  const prog = $('#shprogress'); if (prog) prog.textContent = '提交检查任务…';
  try {
    const r = await api('/api/selfheal/run', { method: 'POST', body: JSON.stringify({}), timeout: 20000 });
    if (!r || !r.ok) throw new Error((r && r.error) || '启动失败');
    HEAL.running = true;
    HEAL.job = int(r.job);
    healPoll(HEAL.job);
  } catch (e) {
    if (prog) prog.textContent = '';
    toast('检查失败：' + (e.message || e), 'err');
  } finally {
    HEAL.busy = false;
    if (btn) btn.disabled = false;
  }
}

async function healApplySelected() {
  const items = healSelectedItems();
  if (!items.length) { toast('请先勾选订阅及要执行的修复动作', 'warn'); return; }
  if (window._healApplyBusy) { toast('修复正在执行，请稍候', 'warn'); return; }
  const totalActs = items.reduce((n, x) => n + x.actions.length, 0);
  const ok = await confirmDialog(
    `将对 ${items.length} 条订阅执行 ${totalActs} 项修复：批量改名/去重会写入 manifest 可回滚，补集会提交订阅运行。确认执行？`,
    { title: '确认订阅自愈修复', confirmText: '确认执行' });
  if (!ok) return;
  window._healApplyBusy = true;
  const btn = $('#shApplyBtn'); if (btn) { btn.disabled = true; btn.textContent = '执行中…'; }
  try {
    const r = await api('/api/selfheal/apply', {
      method: 'POST',
      body: JSON.stringify({ items: items, confirm: true }),
      timeout: 60000
    });
    const results = (r && r.results) || [];
    const bad = results.filter(x => !x.ok);
    if (r && r.ok) {
      toast(`修复完成：${results.length} 条订阅`, 'ok');
    } else {
      const errs = bad.flatMap(x => {
        if ((x.errors || []).length) return x.errors;
        return ((x.results || []).filter(y => y && y.ok === false)).flatMap(y => y.errors || []);
      });
      toast('部分修复失败：' + (errs.slice(0, 2).join('；') || (r && r.error) || '未知错误'), 'err');
    }
    await loadHeal();
  } catch (e) {
    toast('执行失败：' + (e.message || e), 'err');
    const b = $('#shApplyBtn'); if (b) { b.disabled = false; b.textContent = '执行选中修复'; }
  } finally { window._healApplyBusy = false; }
}

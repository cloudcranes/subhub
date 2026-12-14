/* diagnosis.js — 季结构诊断：TMDB 与 123 库内季集比对 */
let DX_SUBS = [], DX_RESULTS = [], DX_GEN = 0, DX_BUSY = false, DX_ONLY = true;

const DX_STATUS = {
  match: '正常', below: '缺集', above: '漂移', missing: '缺季',
  extra: '多季', merged: '合并单季', unknown: '未知',
};

function dxSubLabel(s) {
  const season = int(s.season) > 0 ? ('第 ' + int(s.season) + ' 季') : '未限定季';
  return (s.name || s.keyword || ('#' + s.id)) + ' · ' + season;
}

function dxSelectedId() {
  const el = $('#dxsub');
  return el ? int(el.value) : 0;
}

function dxSetBusy(on) {
  DX_BUSY = !!on;
  ['dxOne', 'dxAll', 'dxsub'].forEach(id => {
    const el = $('#' + id); if (el) el.disabled = !!on;
  });
}

function dxOnly(v) {
  DX_ONLY = !!v;
  dxRender();
}

async function dxLoadSubs() {
  const gen = ++DX_GEN;
  DX_RESULTS = [];
  try {
    const r = await api('/api/pan/subscriptions', { timeout: 20000 });
    if (gen !== DX_GEN) return;
    const all = Array.isArray(r) ? r : ((r && r.items) || []);
    DX_SUBS = all.filter(s => String(s.media_type || 'tv') !== 'movie'
      && int(s.archived) !== 1)
      .sort((a, b) => String(a.name || '').localeCompare(String(b.name || ''), 'zh'));
    const sel = $('#dxsub');
    if (sel) {
      const prev = int(sel.value);
      sel.innerHTML = DX_SUBS.length
        ? DX_SUBS.map(s => `<option value="${int(s.id)}">${esc(dxSubLabel(s))}</option>`).join('')
        : '<option value="0">暂无剧集订阅</option>';
      if (prev && DX_SUBS.some(s => int(s.id) === prev)) sel.value = String(prev);
    }
    const body = $('#dxbody');
    if (body && !DX_RESULTS.length) {
      body.innerHTML = DX_SUBS.length
        ? '<div class="empty">选择订阅后点「开始诊断」，或点「诊断全部」逐条扫描。</div>'
        : '<div class="empty">暂无未归档的剧集订阅。</div>';
    }
  } catch (e) {
    if (gen !== DX_GEN) return;
    const body = $('#dxbody');
    if (body) body.innerHTML = '<div class="empty">订阅加载失败：' + esc(e.message || e) + '</div>';
  }
}

function dxStatus(x) {
  if (x.scan_error) return ['扫描失败', 'bad'];
  if (x.suggested_season_map) return ['建议调整', 'warn'];
  if ((x.issues || []).some(i => i.code === 'missing_season')) return ['缺季', 'bad'];
  if ((x.issues || []).some(i => i.level === 'warn')) return ['有漂移', 'warn'];
  if ((x.issues || []).length) return ['有提示', 'info'];
  return ['结构正常', 'ok'];
}

function dxSeasonTable(x) {
  const rows = x.season_rows || [];
  if (!rows.length) return '';
  return `<div class="table-wrap dx-table-wrap"><table class="dx-table"><thead><tr>
    <th>季</th><th>TMDB</th><th>现季图</th><th>库内</th><th>状态</th>
  </tr></thead><tbody>${rows.map(r => {
    const st = DX_STATUS[r.status] || r.status;
    const cls = r.status === 'missing' ? 'bad' : (r.status === 'above' ? 'warn'
      : (r.status === 'below' ? 'info' : (r.status === 'match' ? 'ok' : '')));
    return `<tr><td>S${String(int(r.season)).padStart(2, '0')}</td>
      <td>${int(r.tmdb_count) || '—'}</td><td>${int(r.expected) || '—'}</td>
      <td>${int(r.library_count) || '—'}${r.library_count && !r.library_contiguous ? ' <span class="small">(非连续)</span>' : ''}</td>
      <td><span class="dx-badge ${cls}">${esc(st)}</span></td></tr>`;
  }).join('')}</tbody></table></div>`;
}

function dxIssues(x) {
  const issues = x.issues || [];
  if (!issues.length) return '<div class="small">未发现季结构异常。</div>';
  return '<div class="dx-issues">' + issues.map(i =>
    `<div class="dx-issue ${esc(i.level || 'info')}"><b>${esc(i.title || '')}</b><div class="small">${esc(i.detail || '')}</div></div>`
  ).join('') + '</div>';
}

function dxCard(x) {
  const st = dxStatus(x);
  const raw = x.raw_counts || {}, base = x.base_counts || {}, lib = x.library_counts || {};
  const fmt = o => Object.keys(o).sort((a, b) => int(a) - int(b))
    .map(k => 'S' + String(int(k)).padStart(2, '0') + ' ' + int(o[k])).join(' · ');
  const counts = [
    raw && Object.keys(raw).length ? ('TMDB ' + fmt(raw)) : 'TMDB 无数据',
    base && Object.keys(base).length ? ('季图 ' + fmt(base)) : '',
    lib && Object.keys(lib).length ? ('库内 ' + fmt(lib)) : '库内无数据',
  ].filter(Boolean).join(' · ');
  const conf = { high: '高', medium: '中', low: '低' }[x.suggestion_confidence] || '';
  const sug = x.suggested_season_map ? `<div class="dx-suggest">
      <div><span class="small">建议 season_map</span><code>${esc(x.suggested_season_map)}</code>${conf ? `<span class="tag">置信度 ${esc(conf)}</span>` : ''}</div>
      ${x.suggestion_reason ? `<div class="small">${esc(x.suggestion_reason)}</div>` : ''}
      <div class="form-actions"><button class="btn-mini" onclick="dxApply(${int(x.subscription_id)})">核对并应用</button></div>
    </div>` : '';
  return `<div class="card dx-card" id="dxcard-${int(x.subscription_id)}">
    <div class="dx-card-head"><div><b>${esc(x.name || ('#' + int(x.subscription_id)))}</b>
      <span class="tag">${int(x.season) > 0 ? ('第 ' + int(x.season) + ' 季') : '未限定季'}</span>
      ${x.category ? `<span class="tag">${esc(x.category)}</span>` : ''}</div>
      <span class="dx-status ${st[1]}">${esc(st[0])}</span></div>
    <div class="small dx-counts">${esc(counts)}</div>
    ${dxSeasonTable(x)}${dxIssues(x)}${sug}
  </div>`;
}

function dxErrorCard(sub, err) {
  return `<div class="card dx-card"><div class="dx-card-head"><div><b>${esc(sub.name || ('#' + int(sub.id)))}</b></div>
    <span class="dx-status bad">诊断失败</span></div>
    <div class="small">${esc(err && err.message ? err.message : err)}</div></div>`;
}

function dxRender() {
  const body = $('#dxbody');
  if (!body) return;
  const list = DX_RESULTS.filter(x => !DX_ONLY || x.needs_attention || x.scan_error || x.error);
  if (!list.length) {
    body.innerHTML = DX_RESULTS.length
      ? '<div class="empty">当前结果均无异常；取消「只看异常」可查看全部。</div>'
      : '<div class="empty">选择订阅后点「开始诊断」，或点「诊断全部」逐条扫描。</div>';
    return;
  }
  body.innerHTML = `<div class="dx-list-head"><span class="small">已诊断 ${DX_RESULTS.length} 条</span>
    <label class="setcheck"><input type="checkbox" ${DX_ONLY ? 'checked' : ''} onchange="dxOnly(this.checked)">只看异常</label></div>`
    + list.map(x => x.error ? dxErrorCard(x.sub || {}, x.error) : dxCard(x)).join('');
}

async function dxDiagnoseOne(sid, gen) {
  const r = await api('/api/pan/season_diagnosis?sid=' + int(sid), { timeout: 60000 });
  if (gen !== DX_GEN) return null;
  const x = r && r.result;
  if (!x) throw new Error('诊断接口未返回结果');
  DX_RESULTS = DX_RESULTS.filter(y => !y.error && int(y.subscription_id) !== int(sid));
  DX_RESULTS.unshift(x);
  dxRender();
  return x;
}

async function dxRunSelected() {
  if (DX_BUSY) return;
  const sid = dxSelectedId();
  if (!sid) { toast('请先选择订阅', 'err'); return; }
  const gen = ++DX_GEN;
  dxSetBusy(true);
  const prog = $('#dxprogress'); if (prog) prog.textContent = '诊断中…';
  try {
    await dxDiagnoseOne(sid, gen);
  } catch (e) {
    if (gen === DX_GEN) {
      const sub = DX_SUBS.find(s => int(s.id) === sid) || { id: sid };
      DX_RESULTS.unshift({ error: e.message || String(e), sub });
      dxRender();
      toast('诊断失败：' + (e.message || e), 'err');
    }
  } finally {
    if (gen === DX_GEN) {
      dxSetBusy(false);
      if (prog) prog.textContent = '';
    }
  }
}

async function dxRunAll() {
  if (DX_BUSY) return;
  if (!DX_SUBS.length) { toast('暂无剧集订阅', 'err'); return; }
  const ok = await confirmDialog('将逐条扫描最多 20 个剧集订阅（TMDB + 123 目录），可能需要一些时间。继续？',
    { title: '诊断全部订阅', confirmText: '开始诊断' });
  if (!ok) return;
  const list = DX_SUBS.slice(0, 20);
  const gen = ++DX_GEN;
  DX_RESULTS = [];
  dxSetBusy(true);
  const prog = $('#dxprogress');
  try {
    for (let i = 0; i < list.length; i++) {
      if (gen !== DX_GEN) break;
      if (prog) prog.textContent = `诊断中 ${i + 1}/${list.length}…`;
      try {
        await dxDiagnoseOne(list[i].id, gen);
      } catch (e) {
        if (gen !== DX_GEN) break;
        DX_RESULTS.unshift({ error: e.message || String(e), sub: list[i] });
        dxRender();
      }
    }
  } finally {
    if (gen === DX_GEN) {
      dxSetBusy(false);
      if (prog) prog.textContent = `已完成 ${DX_RESULTS.length} 条`;
      dxRender();
    }
  }
}

async function dxApply(sid) {
  const x = DX_RESULTS.find(y => !y.error && int(y.subscription_id) === int(sid));
  if (!x || !x.suggested_season_map) return;
  const val = await promptDialog(
    '应用到「' + (x.name || '订阅') + '」的季集数覆盖；可先核对修改。',
    x.suggested_season_map,
    { title: '应用季图建议', confirmText: '应用' }
  );
  if (val === null) return;
  try {
    await api('/api/pan/season_diagnosis/apply', {
      method: 'POST',
      body: JSON.stringify({ subscription_id: int(sid), season_map: String(val || '').trim() })
    });
    toast('已应用到 ' + (x.name || '订阅'), 'ok');
    const gen = ++DX_GEN;
    dxSetBusy(true);
    const prog = $('#dxprogress'); if (prog) prog.textContent = '重新诊断…';
    try { await dxDiagnoseOne(sid, gen); } finally {
      if (gen === DX_GEN) { dxSetBusy(false); if (prog) prog.textContent = ''; }
    }
  } catch (e) {
    toast('应用失败：' + (e.message || e), 'err');
  }
}

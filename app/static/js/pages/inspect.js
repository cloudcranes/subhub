/* inspect.js — 智能巡检与报告（v2.49.0） */
let INSP_STATE = null, INSP_GEN = 0, INSP_BUSY = false, INSP_TIMER = 0;
let INSP_SET_KEY = '', INSP_FILTER = 'all';

const INSP_SEV = {
  error: ['错误', 'bad'],
  warn: ['警告', 'warn'],
  info: ['提示', 'info'],
};

function inspBool(v) { return v === true || v === 1 || v === '1'; }

function inspRenderSettings(st) {
  const s = st || {};
  const el = $('#inspsettings');
  if (!el) return;
  const key = JSON.stringify(s);
  if (key === INSP_SET_KEY && el.dataset.ready === '1') return;
  INSP_SET_KEY = key;
  el.dataset.ready = '1';
  const lvl = s.notify_min_level === 'error' ? 'error' : 'warn';
  el.innerHTML = `<div class="sp-form cal-form">
    <label class="field"><span>自动巡检间隔（小时，1-720）</span>
      <input id="inspinterval" type="number" min="1" max="720" value="${int(s.interval_hours) || 12}"></label>
    <label class="field"><span>通知最低级别</span>
      <select id="inspminlevel">
        <option value="warn"${lvl === 'warn' ? ' selected' : ''}>警告及以上</option>
        <option value="error"${lvl === 'error' ? ' selected' : ''}>仅错误</option>
      </select></label>
    <label class="setcheck"><input type="checkbox" id="inspenabled"${inspBool(s.enabled) ? ' checked' : ''}>启用定时巡检</label>
    <label class="setcheck"><input type="checkbox" id="inspnotify"${inspBool(s.notify) ? ' checked' : ''}>推送巡检摘要</label>
    <label class="setcheck"><input type="checkbox" id="inspclean"${inspBool(s.notify_clean) ? ' checked' : ''}>无异常时也推送</label>
  </div>
  <div class="form-actions"><button class="act" id="inspSave" onclick="inspSaveSettings()">保存设置</button></div>`;
}

function inspRenderSummary(r) {
  const el = $('#inspstats');
  if (!el) return;
  if (!r) { el.innerHTML = ''; return; }
  const s = r.summary || {};
  const stateTxt = s.level === 'error' ? '异常' : (s.level === 'warn' ? '需关注' : '健康');
  const rows = [
    ['巡检状态', stateTxt],
    ['异常总数', int(s.total)],
    ['错误', int(s.error)],
    ['警告', int(s.warn)],
    ['提示', int(s.info)],
    ['活跃订阅', `${int(s.subs_total)}（需关注 ${int(s.subs_attention)}）`],
    ['数据源', `${int(s.sources_ok)} / ${int(s.sources_ok) + int(s.sources_error)}`],
    ['数据盘剩余', `${s.disk_free_gb != null ? Number(s.disk_free_gb).toFixed(1) : '—'} GB`],
  ];
  el.innerHTML = rows.map(([k, v]) =>
    `<div class="rs"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('');
}

function inspRenderErrors(r) {
  const el = $('#insperrors');
  if (!el) return;
  const errs = (r && Array.isArray(r.errors)) ? r.errors : [];
  if (!errs.length) {
    el.style.display = 'none';
    el.innerHTML = '';
    return;
  }
  el.style.display = '';
  el.innerHTML = '<div class="cal-errors"><b>数据源采集失败 ' + errs.length + ' 个：</b>'
    + errs.map(x => esc(String((x && (x.label || x.source)) || '数据源')
      + '：' + String((x && x.error) || '未知错误'))).join('；') + '</div>';
}

function inspRenderSources(r) {
  const el = $('#inspsources');
  if (!el) return;
  const list = (r && Array.isArray(r.sources)) ? r.sources : [];
  if (!list.length) {
    el.innerHTML = '<div class="empty">暂无数据源状态。</div>';
    return;
  }
  el.innerHTML = '<div class="table-wrap"><table class="sp-table"><thead><tr>'
    + '<th>数据源</th><th>状态</th><th>异常项</th><th>详情</th>'
    + '</tr></thead><tbody>' + list.map(s => {
      const ok = !!s.ok;
      return `<tr>
        <td>${esc(s.label || s.key || '')}</td>
        <td><span class="cal-state ${ok ? 'ok' : 'bad'}">${ok ? '正常' : '失败'}</span></td>
        <td>${int(s.count)}</td>
        <td class="small">${esc(ok ? (s.detail || '—') : (s.error || '采集失败'))}</td>
      </tr>`;
    }).join('') + '</tbody></table></div>';
}

function inspItemHtml(x, idx) {
  const meta = INSP_SEV[x.severity] || [x.severity || '提示', 'info'];
  const acts = (Array.isArray(x.actions) ? x.actions : []).map((a, ai) =>
    `<button type="button" class="btn-mini" onclick="inspAction(${int(idx)},${int(ai)})">${esc((a && a.label) || '处理')}</button>`).join('');
  return `<div class="inspect-item">
    <div class="inspect-item-head">
      <span class="cal-state ${meta[1]}">${esc(meta[0])}</span>
      <span class="tag">${esc(x.category_label || x.category || '')}</span>
      <b>${esc(x.title || '')}</b>
    </div>
    ${x.detail ? `<div class="inspect-detail">${esc(x.detail)}</div>` : ''}
    ${acts ? `<div class="inspect-actions">${acts}</div>` : ''}
  </div>`;
}

function inspRenderItems() {
  const el = $('#inspectitems');
  if (!el) return;
  const r = (INSP_STATE || {}).report;
  const all = (r && Array.isArray(r.items)) ? r.items : [];
  const pairs = all.map((x, i) => ({x, i}))
    .filter(({x}) => INSP_FILTER === 'all' || (x && x.severity === INSP_FILTER));
  const count = $('#inspcount');
  if (count) {
    if (!r) {
      count.textContent = '';
    } else {
      const total = int(r.items_total != null ? r.items_total : all.length);
      const trunc = r.truncated ? `（仅展示前 ${all.length} 条）` : '';
      count.textContent = `共 ${total} 项异常${trunc}`;
    }
  }
  if (!r) {
    el.innerHTML = '<div class="empty">尚无巡检报告，点「立即巡检」生成（后台执行，只读取现有状态）。</div>';
    return;
  }
  if (!all.length) {
    el.innerHTML = '<div class="empty">未发现异常。</div>';
    return;
  }
  if (!pairs.length) {
    el.innerHTML = '<div class="empty">当前筛选条件下无异常项。</div>';
    return;
  }
  el.innerHTML = pairs.map(({x, i}) => inspItemHtml(x, i)).join('');
}

function inspSetFilter(sev, btn) {
  INSP_FILTER = sev || 'all';
  $$('#inspfilters .chip').forEach(c => {
    const on = c.dataset.sev === INSP_FILTER;
    c.classList.toggle('on', on);
    c.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
  inspRenderItems();
}

function inspRender() {
  const st = INSP_STATE || {};
  inspRenderSettings(st.settings || {});
  const r = st.report || null;
  const upd = $('#inspupdated');
  if (upd) upd.textContent = r && r.generated_at ? ('最近更新：' + r.generated_at) : '';
  const running = !!st.running;
  const btn = $('#inspRun');
  if (btn) {
    btn.disabled = running;
    btn.textContent = running ? '巡检中…' : '立即巡检';
  }
  inspRenderSummary(r);
  inspRenderErrors(r);
  inspRenderSources(r);
  inspRenderItems();
  if (running) inspPoll();
}

function inspPoll() {
  clearTimeout(INSP_TIMER);
  INSP_TIMER = setTimeout(() => {
    if (typeof _currentPage !== 'undefined' && _currentPage !== 'inspect') return;
    if (document.hidden) { inspPoll(); return; }
    loadInspection();
  }, 2500);
}

async function loadInspection() {
  const gen = ++INSP_GEN;
  try {
    const r = await api('/api/inspection', { timeout: 20000 });
    if (gen !== INSP_GEN) return;
    INSP_STATE = r || {};
    inspRender();
  } catch (e) {
    if (gen !== INSP_GEN) return;
    if (INSP_STATE && INSP_STATE.running) {
      // 巡检进行中：单次轮询失败不终止轮询，也不清空已渲染的报告
      inspPoll();
      return;
    }
    const el = $('#inspectitems');
    if (el) el.innerHTML = '<div class="empty">加载失败：' + esc(e.message || e) + '</div>';
  }
}

async function inspRun() {
  if (INSP_BUSY) return;
  INSP_BUSY = true;
  const btn = $('#inspRun');
  if (btn) { btn.disabled = true; btn.textContent = '启动中…'; }
  try {
    const r = await api('/api/inspection/run', { method: 'POST', body: JSON.stringify({}) });
    INSP_STATE = Object.assign({}, INSP_STATE || {},
      { running: !!(r && r.running), job: (r && r.job) || 0 });
    toast('已开始智能巡检', 'ok');
    inspRender();
    clearTimeout(INSP_TIMER);
    INSP_TIMER = setTimeout(() => {
      if (typeof _currentPage === 'undefined' || _currentPage === 'inspect') loadInspection();
    }, 1200);
  } catch (e) {
    toast('启动失败：' + (e.message || e), 'err');
  } finally {
    INSP_BUSY = false;
    const b = $('#inspRun');
    if (b && !(INSP_STATE && INSP_STATE.running)) {
      b.disabled = false;
      b.textContent = '立即巡检';
    }
  }
}

async function inspSaveSettings() {
  if (INSP_BUSY) return;
  const val = id => { const el = $('#' + id); return el ? el.value : ''; };
  const chk = id => { const el = $('#' + id); return !!(el && el.checked); };
  const body = {
    enabled: chk('inspenabled'),
    interval_hours: int(val('inspinterval')),
    notify: chk('inspnotify'),
    notify_min_level: val('inspminlevel') || 'warn',
    notify_clean: chk('inspclean'),
  };
  INSP_BUSY = true;
  const btn = $('#inspSave');
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  try {
    const r = await api('/api/inspection/settings', { method: 'POST', body: JSON.stringify(body) });
    if (r && r.settings) {
      INSP_STATE = Object.assign({}, INSP_STATE || {}, { settings: r.settings });
      inspRenderSettings(r.settings);
    }
    toast('设置已保存', 'ok');
  } catch (e) {
    toast('保存失败：' + (e.message || e), 'err');
  } finally {
    INSP_BUSY = false;
    const b = $('#inspSave');
    if (b) { b.disabled = false; b.textContent = '保存设置'; }
  }
}

async function inspAction(idx, ai) {
  const r = (INSP_STATE && INSP_STATE.report) || {};
  const it = (r.items || [])[int(idx)];
  const a = ((it && it.actions) || [])[int(ai)];
  if (!a || !a.type) return;
  if (a.type === 'open_sub') {
    const sid = int(a.sid || (it && it.sid));
    if (sid <= 0) return;
    if (typeof goPage === 'function') goPage('subs');
    const _open = () => { if (typeof detailSub === 'function') { try { detailSub(sid); } catch (e) {} } };
    if (typeof whenPageReady === 'function') whenPageReady('subs', _open); else _open();
    return;
  }
  if (a.type === 'open_page') {
    if (a.page && typeof goPage === 'function') goPage(a.page);
    return;
  }
  if (a.type === 'run_calendar') {
    try {
      await api('/api/calendar/refresh', { method: 'POST', body: JSON.stringify({}) });
      toast('已开始重算追更日历', 'ok');
    } catch (e) {
      toast('启动失败：' + (e.message || e), 'err');
    }
    return;
  }
  if (a.type === 'run_heal') {
    try {
      await api('/api/selfheal/run', { method: 'POST', body: JSON.stringify({}) });
      toast('已开始自愈检查', 'ok');
    } catch (e) {
      toast('启动失败：' + (e.message || e), 'err');
    }
  }
}

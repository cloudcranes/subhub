/* calendar.js — 追更日历与开播感知调度（v2.47.0） */
let CAL_STATE = null, CAL_GEN = 0, CAL_BUSY = false, CAL_TIMER = 0, CAL_SET_KEY = '';

const CAL_STATE_META = {
  acquired: ['已入库', 'ok'],
  missing: ['缺集', 'bad'],
  upcoming: ['待播', 'info'],
  unknown: ['库内未知', 'warn'],
};

function calBool(v) { return v === true || v === 1 || v === '1'; }

function calTodayStr() {
  const d = new Date();
  const p = n => String(n).padStart(2, '0');
  return d.getFullYear() + '-' + p(d.getMonth() + 1) + '-' + p(d.getDate());
}

function calFmtShort(ts) {
  ts = Number(ts || 0);
  if (!ts) return '—';
  const d = new Date(ts * 1000);
  const p = n => String(n).padStart(2, '0');
  return p(d.getMonth() + 1) + '-' + p(d.getDate()) + ' ' + p(d.getHours()) + ':' + p(d.getMinutes());
}

function calRenderSettings(st) {
  const s = st || {};
  const el = $('#calsettings');
  if (!el) return;
  const key = JSON.stringify(s);
  if (key === CAL_SET_KEY && el.dataset.ready === '1') return;
  CAL_SET_KEY = key;
  el.dataset.ready = '1';
  el.innerHTML = `<div class="sp-form cal-form">
    <label class="field"><span>播出/上映日可检索延迟（小时，0-72）</span>
      <input id="caldelay" type="number" min="0" max="72" value="${int(s.air_delay_hours)}"></label>
    <label class="field"><span>开播/上映窗口（小时，1-72）</span>
      <input id="calwin" type="number" min="1" max="72" value="${int(s.air_window_hours) || 24}"></label>
    <label class="field"><span>窗口内轮询（分钟，10-720）</span>
      <input id="calpoll" type="number" min="10" max="720" value="${int(s.air_poll_minutes) || 60}"></label>
    <label class="field"><span>逾期阈值（小时，1-720）</span>
      <input id="caloverdue" type="number" min="1" max="720" value="${int(s.overdue_hours) || 24}"></label>
    <label class="field"><span>日历展示天数（1-60）</span>
      <input id="caldaycount" type="number" min="1" max="60" value="${int(s.calendar_days) || 14}"></label>
    <label class="field"><span>自动重算（小时，1-168）</span>
      <input id="calrefresh" type="number" min="1" max="168" value="${int(s.refresh_hours) || 6}"></label>
    <label class="field"><span>最长休眠（小时，1-720）</span>
      <input id="calmaxhib" type="number" min="1" max="720" value="${int(s.max_hibernate_hours) || 168}"></label>
    <label class="setcheck"><input type="checkbox" id="calenabled" ${calBool(s.enabled) ? 'checked' : ''}>启用开播感知调度</label>
    <label class="setcheck"><input type="checkbox" id="calmovieenabled" ${calBool(s.movie_enabled) ? 'checked' : ''}>启用电影上映窗口守卫</label>
    <label class="setcheck"><input type="checkbox" id="calhib" ${calBool(s.hibernate) ? 'checked' : ''}>停更 / 季间自动休眠</label>
  </div>
  <div class="form-actions"><button class="act" id="calSave" onclick="calSaveSettings()">保存设置</button></div>`;
}

function calRenderSummary(r, todayStr) {
  const el = $('#calstats');
  if (!el) return;
  const s = (r && r.summary) || {};
  const dayRow = ((r && r.days) || []).find(d => d.date === todayStr);
  const todayCount = dayRow ? (dayRow.items || []).length
    : ((r && r.today === todayStr) ? int(s.today) : 0);
  const na = s.next_air || null;
  const nextTxt = na && na.ts ? calFmtShort(na.ts) : '—';
  const rows = [
    ['覆盖订阅', `${int(s.matched)} / ${int(s.subs)}`],
    ['今日播出', todayCount],
    ['7 日内待补', int(s.week)],
    ['缺集', int(s.missing)],
    ['逾期', int(s.overdue)],
    ['下次开播', nextTxt],
  ];
  el.innerHTML = rows.map(([k, v]) =>
    `<div class="rs"><span>${esc(k)}</span><b>${esc(v)}</b></div>`).join('');
}

function calRenderErrors(r, todayStr) {
  const el = $('#calerrors');
  if (!el) return;
  const list = ((r && r.errors) || []).map(x => {
    const nm = x && x.name ? String(x.name) : ('#' + int(x && x.sid));
    return nm + '：' + String((x && x.error) || '未知错误');
  });
  if (r && r.today && todayStr && r.today !== todayStr) {
    list.unshift('报告日期为 ' + r.today + '，已跨日，请点「重算日历」更新');
  }
  if (!list.length) {
    el.style.display = 'none';
    el.innerHTML = '';
    return;
  }
  el.style.display = '';
  el.innerHTML = '<div class="cal-errors"><b>排期异常 ' + list.length + ' 条：</b>'
    + list.map(esc).join('；') + '</div>';
}

function calItemHtml(x) {
  const meta = CAL_STATE_META[x.state] || [x.state || '', ''];
  const cls = x.state === 'missing' ? (x.overdue ? 'bad' : 'warn') : meta[1];
  const poster = x.poster ? `<img class="cal-poster" src="${attr(x.poster)}" alt="" loading="lazy">` : '';
  let stateTxt = meta[0];
  if (x.state === 'missing' && int(x.late_hours) > 0) stateTxt += ' · 迟 ' + int(x.late_hours) + 'h';
  return `<div class="cal-item">
    ${poster}
    <div class="cal-item-main">
      <button type="button" class="cal-name" onclick="calOpenSub(${int(x.sid)})" title="查看订阅">${esc(x.name || '')}</button>
      <span class="tag">${esc(x.label || '')}</span>
      ${x.ep_name ? `<span class="small cal-epname">${esc(x.ep_name)}</span>` : ''}
    </div>
    <span class="cal-state ${cls}">${esc(stateTxt)}</span>
  </div>`;
}

function calRenderDays(r, todayStr) {
  const el = $('#caldays');
  if (!el) return;
  const days = (r && r.days) || [];
  if (!days.length) {
    el.innerHTML = '<div class="empty">暂无排期；请点「重算日历」。</div>';
    return;
  }
  const today = todayStr || calTodayStr();
  el.innerHTML = days.map(d => {
    const items = d.items || [];
    const isToday = d.date === today;
    return `<div class="cal-day${isToday ? ' today' : ''}">
      <div class="cal-date"><b>${isToday ? '今天' : esc(d.weekday)}</b><span>${esc(String(d.date || '').slice(5))}</span></div>
      <div class="cal-items">${items.length ? items.map(calItemHtml).join('')
        : '<span class="small cal-none">无播出</span>'}</div>
    </div>`;
  }).join('');
}

function calRenderMissing(r) {
  const el = $('#calmissing');
  const sm = $('#calmissum');
  if (!el) return;
  const list = (r && r.missing) || [];
  if (sm) {
    const s = (r && r.summary) || {};
    sm.textContent = list.length ? ('共 ' + int(s.missing) + ' 集未入库，其中逾期 ' + int(s.overdue) + ' 集') : '';
  }
  if (!list.length) {
    el.innerHTML = '<div class="empty">暂无已播未入库的缺集。</div>';
    return;
  }
  el.innerHTML = '<div class="table-wrap"><table class="sp-table"><thead><tr>'
    + '<th>订阅</th><th>集</th><th>播出日期</th><th>状态</th><th>集名</th>'
    + '</tr></thead><tbody>' + list.map(x => `<tr>
      <td><button type="button" class="cal-name" onclick="calOpenSub(${int(x.sid)})" title="查看订阅">${esc(x.name || '')}</button></td>
      <td><span class="tag">${esc(x.label || '')}</span></td>
      <td class="small">${esc(x.air_date || '—')}</td>
      <td>${x.overdue ? `<span class="cal-state bad">逾期 ${int(x.late_hours)}h</span>`
        : (x.undated ? '<span class="cal-state bad">缺集</span>' : '<span class="cal-state warn">已播未入库</span>')}</td>
      <td class="small">${esc(x.ep_name || '—')}</td>
    </tr>`).join('') + '</tbody></table></div>'
    + ((r && r.missing_truncated) ? '<div class="small mt-2">仅显示最近 ' + list.length + ' 条。</div>' : '');
}

function calRenderMovies(r) {
  const el = $('#calmovies');
  const sm = $('#calmoviesum');
  if (!el) return;
  const list = Object.values((r && r.movies) || {});
  const rank = x => x.state === 'window' ? 0 : (x.state === 'pending' ? 1 : (x.state === 'released' ? 2 : 3));
  list.sort((a, b) => {
    const d = rank(a) - rank(b);
    if (d) return d;
    return int(a.release_ts) - int(b.release_ts);
  });
  const s = (r && r.summary) || {};
  if (sm) {
    sm.textContent = list.length
      ? ('待上映 ' + int(s.movies_pending) + ' · 窗口期 ' + int(s.movies_window)
        + ' · 已发行 ' + int(s.movies_released) + ' · 未知 ' + int(s.movies_unknown)
        + (int(s.movies_in_library) ? ' · 已入库 ' + int(s.movies_in_library) : ''))
      : '';
  }
  if (!list.length) {
    el.innerHTML = '<div class="empty">暂无电影订阅；在订阅页添加电影后可跟踪上映窗口。</div>';
    return;
  }
  const meta = {
    pending: ['待上映', 'info'],
    window: ['窗口期', 'warn'],
    released: ['已发行', 'ok'],
    unknown: ['未知', 'idle'],
  };
  el.innerHTML = list.map(x => {
    const mm = meta[x.state] || [x.state || '', 'info'];
    const poster = x.poster ? `<img class="cal-poster" src="${attr(x.poster)}" alt="" loading="lazy">` : '';
    const parts = [];
    if (x.release_date) {
      parts.push(esc(x.release_label || '发行') + ' ' + esc(x.release_date));
    } else if (x.error) {
      parts.push(esc(x.error));
    } else {
      parts.push('发行日期未知');
    }
    if (x.release_region) parts.push('地区 ' + esc(x.release_region));
    if (x.override && x.release_label !== '手动覆盖') parts.push('手动覆盖');
    if (x.state === 'pending' && x.release_at) parts.push('休眠至 ' + esc(x.release_at));
    if (x.state === 'window' && x.window_end_at) parts.push('窗口至 ' + esc(x.window_end_at));
    if (x.in_library) parts.push('已入库');
    if (x.scan_error) parts.push('库内扫描失败');
    let stateTxt = mm[0];
    if (x.state === 'pending' && x.release_at) stateTxt += ' · 休眠';
    return `<div class="cal-item">
      ${poster}
      <div class="cal-item-main">
        <button type="button" class="cal-name" onclick="calOpenSub(${int(x.sid)})" title="查看订阅">${esc(x.name || '')}</button>
        <span class="small cal-epname">${parts.join(' · ')}</span>
      </div>
      <span class="cal-state ${mm[1]}">${esc(stateTxt)}</span>
    </div>`;
  }).join('');
}

function calRender() {
  const st = CAL_STATE || {};
  const todayStr = calTodayStr();
  calRenderSettings(st.settings || {});
  const r = st.report || null;
  const upd = $('#calupdated');
  if (upd) upd.textContent = r && r.generated_at ? ('最近更新：' + r.generated_at) : '';
  const running = !!st.running;
  const btn = $('#calRun');
  if (btn) { btn.disabled = running; btn.textContent = running ? '重算中…' : '重算日历'; }
  if (!r) {
    const sum = $('#calstats'); if (sum) sum.innerHTML = '';
    const msum = $('#calmissum'); if (msum) msum.textContent = '';
    const errs = $('#calerrors'); if (errs) { errs.innerHTML = ''; errs.style.display = 'none'; }
    const d = $('#caldays'); if (d) d.innerHTML = '<div class="empty">尚无日历报告，点「重算日历」生成（后台执行，可能需要一两分钟）。</div>';
    const mv = $('#calmovies'); if (mv) mv.innerHTML = '<div class="empty">尚无日历报告，点「重算日历」生成。</div>';
    const mvsum = $('#calmoviesum'); if (mvsum) mvsum.textContent = '';
    const m = $('#calmissing'); if (m) m.innerHTML = '<div class="empty">暂无缺集数据。</div>';
  } else {
    calRenderErrors(r, todayStr);
    calRenderSummary(r, todayStr);
    calRenderDays(r, todayStr);
    calRenderMovies(r);
    calRenderMissing(r);
  }
  if (running) calPoll();
}

function calPoll() {
  clearTimeout(CAL_TIMER);
  CAL_TIMER = setTimeout(() => {
    if (typeof _currentPage !== 'undefined' && _currentPage !== 'calendar') return;
    loadCalendar();
  }, 2500);
}

async function loadCalendar() {
  const gen = ++CAL_GEN;
  try {
    const r = await api('/api/calendar', { timeout: 20000 });
    if (gen !== CAL_GEN) return;
    CAL_STATE = r || {};
    calRender();
  } catch (e) {
    if (gen !== CAL_GEN) return;
    if (CAL_STATE && CAL_STATE.running) {
      // 重算进行中：单次轮询失败不终止轮询，也不清空已渲染的报告
      calPoll();
      return;
    }
    const el = $('#caldays');
    if (el) el.innerHTML = '<div class="empty">加载失败：' + esc(e.message || e) + '</div>';
  }
}

async function calRefresh() {
  if (CAL_BUSY) return;
  CAL_BUSY = true;
  const btn = $('#calRun');
  if (btn) { btn.disabled = true; btn.textContent = '启动中…'; }
  try {
    const r = await api('/api/calendar/refresh', { method: 'POST', body: JSON.stringify({}) });
    CAL_STATE = Object.assign({}, CAL_STATE || {}, { running: !!(r && r.running), job: (r && r.job) || 0 });
    toast('已开始重算追更日历', 'ok');
    calRender();
    clearTimeout(CAL_TIMER);
    CAL_TIMER = setTimeout(() => { if (_currentPage === 'calendar') loadCalendar(); }, 1200);
  } catch (e) {
    toast('启动失败：' + (e.message || e), 'err');
  } finally {
    CAL_BUSY = false;
    const b = $('#calRun');
    if (b && !(CAL_STATE && CAL_STATE.running)) { b.disabled = false; b.textContent = '重算日历'; }
  }
}

async function calSaveSettings() {
  if (CAL_BUSY) return;
  const val = id => { const el = $('#' + id); return el ? el.value : ''; };
  const chk = id => { const el = $('#' + id); return !!(el && el.checked); };
  const body = {
    enabled: chk('calenabled'),
    movie_enabled: chk('calmovieenabled'),
    hibernate: chk('calhib'),
    air_delay_hours: int(val('caldelay')),
    air_window_hours: int(val('calwin')),
    air_poll_minutes: int(val('calpoll')),
    overdue_hours: int(val('caloverdue')),
    calendar_days: int(val('caldaycount')),
    refresh_hours: int(val('calrefresh')),
    max_hibernate_hours: int(val('calmaxhib')),
  };
  CAL_BUSY = true;
  const btn = $('#calSave');
  if (btn) { btn.disabled = true; btn.textContent = '保存中…'; }
  try {
    const r = await api('/api/calendar/settings', { method: 'POST', body: JSON.stringify(body) });
    if (r && r.settings) {
      CAL_STATE = Object.assign({}, CAL_STATE || {}, { settings: r.settings });
      calRenderSettings(r.settings);
    }
    toast('设置已保存', 'ok');
  } catch (e) {
    toast('保存失败：' + (e.message || e), 'err');
  } finally {
    CAL_BUSY = false;
    const b = $('#calSave');
    if (b) { b.disabled = false; b.textContent = '保存设置'; }
  }
}

function calOpenSub(sid) {
  if (typeof goPage !== 'function') return;
  goPage('subs');
  const open = () => { if (typeof detailSub === 'function') { try { detailSub(int(sid)); } catch (e) {} } };
  if (typeof whenPageReady === 'function') whenPageReady('subs', open); else open();
}

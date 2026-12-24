/* subs.js — 订阅管理：状态、卡片/表格渲染、筛选与加载（列表核心）
   同页拆分：subs_ops.js 选择/进度/收藏，subs_plan.js 预演/执行/批量，subs_form.js 表单/详情/编辑。 */
let SUBS = [];
let SUBARCH = [];
let SUBFILTER = 'all';
let SUBQ = '';
let SUBVIEW = 'card';
let SUB_REQ = 0;
let SUB_CTRL = null;
let SUB_PAINT = 0;
let _addSubKey = null;
let SUBSEL = new Set();
let SELMODE = false;
let SUBSORT = 'default';
let FAV = (function () { try { return new Set((JSON.parse(localStorage.getItem('subhub.favs') || '[]') || []).map(function (v) { return parseInt(v, 10) || 0; })); } catch (e) { return new Set(); } })();
let COLLAPSE = (function () { try { return new Set(JSON.parse(localStorage.getItem('subhub.collapseCats') || '[]') || []); } catch (e) { return new Set(); } })();
let SUBCATGROUP = (function () { try { return localStorage.getItem('subhub.catgroup') === '1'; } catch (e) { return false; } })();
let SUBPROG = {};
let SUBDENS = 'compact';
/* 增量刷新：meta 分块返回后只替换内容有变化的卡片，避免整表重绘（闪烁 / 图片重载 / 滚动卡顿）。 */
let SUB_CARD_HTML = {};     // id -> 最近一次由 renderSubs 写入 DOM 的卡片 HTML
let SUB_DOM_EL = null;      // 上次整表渲染的容器；容器换了（页面重建）即视为未渲染
let SUB_DOM_SIG = '';       // 上次整表渲染对应的可见卡片 id 序列
let SUB_PAINTING = false;   // 分帧绘制进行中（DOM 尚不完整，不做增量替换）
/* meta 分页大小：8 → 100（约 270 个订阅由 34 次请求降到 3 次；后端只读缓存，开销与条数成正比） */
const SUB_META_CHUNK = 100;

function subStatus(x) {
  if (int(x.enabled) === 0) {
    const c0 = x.completion || {};
    if (c0.complete && int(c0.future) > 0) return ['已停用', 'idle'];
    if (c0.complete) return int(c0.extra) > 0 ? ['库内多 ' + int(c0.extra) + ' 集', 'warn'] : ['已完成', 'ok'];
    if (int(c0.expected) === 0) return ['未开播', 'idle'];
    return ['已停用', 'idle'];
  }
  const st = normStatus(x.last_status);
  if (st === 'running') return ['运行中', 'run'];
  if (st === 'stopping') return ['停止中', 'run'];
  if (st === 'stopped') return ['已停止', 'idle'];
  if (st === 'interrupted') return ['已中断', 'err'];
  const rel = x.release;
  if (subType(x) === 'movie' && rel && int(x.enabled) !== 0 && !rel.in_library) {
    if (rel.state === 'pending') return ['待上映', 'idle'];
    if (rel.state === 'window' && !['fail', 'error', 'timeout', 'infra', 'sourceerror'].includes(st)) return ['窗口期', 'warn'];
  }
  const c = x.completion;
  if (c && int(c.expected) > 0) {
    if (c.complete) {
      if (int(c.extra) > 0) return ['库内多 ' + int(c.extra) + ' 集', 'warn'];
      if (int(c.future) > 0) return ['待更 ' + int(c.future) + ' 集', 'ok'];
      return ['已完成', 'ok'];
    }
    if (st === 'noreuse') return ['无 123 哈希', 'warn'];
    if (st === 'noepisode') return ['未识别集号', 'warn'];
    if (st === 'nosource' || st === 'skip') return ['无源', 'warn'];
    if (st === 'infra') return ['环境异常', 'err'];
    if (st === 'sourceerror') return ['源站异常', 'warn'];
    if (st === 'fail' || st === 'error' || st === 'timeout') return ['异常', 'err'];
    return ['缺 ' + int(c.missing) + ' 集', 'warn'];
  }
  /* M-09：后端 meta 为只读缓存，未命中返回 {computing:true} 并后台计算；无 completion 时显示计算中 */
  if (x.computing === true && (!c || !int(c.expected))) return ['计算中…', 'idle'];
  if (st === 'fail' || st === 'error' || st === 'timeout') return ['异常', 'err'];
  if (st === 'noreuse') return ['无 123 哈希', 'warn'];
  if (st === 'noepisode') return ['未识别集号', 'warn'];
  if (st === 'nosource' || st === 'skip') return ['无源', 'warn'];
  if (st === 'infra') return ['环境异常', 'err'];
  if (st === 'sourceerror') return ['源站异常', 'warn'];
  if (x._metaPending && (!c || !int(c.expected))) return ['同步中', 'idle'];
  if (c && c.pending_air) return ['未开播 ' + c.pending_air, 'idle'];
  if (x._metaFailed) return ['状态未知', 'idle'];
  if (st === 'done' || st === 'ok' || st === 'uptodate' || st === 'completed') return ['正常', 'ok'];
  if (int(x.fail_count) > 0) return ['异常', 'err'];
  return ['待运行', 'idle'];
}
/* 卡片左下角状态：色点 + 悬停显示问题点 */
function subStatusInfo(x) {
  const [st, sc] = subStatus(x);
  const c = x.completion || {};
  const total = int(c.tmdb_total) || int(c.expected);
  const raw = normStatus(x.last_status);
  const nr = x.next_retry ? '，下次重试 ' + fmtTime(x.next_retry) : '';
  const dot = sc === 'err' ? 'err' : sc === 'warn' ? 'warn' : sc === 'ok' ? 'ok' : sc === 'run' ? 'run' : ((st === '同步中' || st === '计算中…') ? 'run' : 'idle');
  const rel = x.release || null;
  let tip;
  if ((st === '待上映' || st === '窗口期') && rel) {
    const src = rel.override
      ? ('手动覆盖 ' + rel.override)
      : (rel.release_date
        ? ((rel.release_label || '发行') + ' ' + rel.release_date + (rel.release_region ? '（' + rel.release_region + '）' : ''))
        : '发行日期未知');
    if (st === '待上映') {
      tip = '电影待上映：' + src + '，窗口起点 ' + (rel.release_at || '—') + '，此前休眠等待，不累计失败次数' + nr;
    } else {
      tip = '电影处于上映窗口期：' + src + '，窗口至 ' + (rel.window_end_at || '—') + '，窗口内加密轮询' + nr;
    }
  }
  else if (sc === 'run') tip = '正在执行订阅搜索…';
  else if (st === '同步中') tip = '正在读取 TMDB 与库内集数…';
  else if (st === '计算中…') tip = '正在后台统计集数，稍后自动刷新…';
  else if (st === '状态未知') tip = '暂时拿不到 TMDB / 库内状态，稍后会自动重试' + nr;
  else if (c.pending_air) tip = '第 ' + (int(c.season) || '?') + ' 季尚未开播，首播 ' + c.pending_air + '，开播前不计入缺集';
  else if (int(x.enabled) === 0) {
    if (c.complete && int(c.future) > 0) {
      tip = '已播 ' + int(c.existing) + '/' + (int(c.expected) || int(c.existing)) + ' 集齐全，另有 ' + int(c.future) + ' 集待更新；已停用，不会自动补全';
    } else {
      tip = (c.complete && int(c.expected))
        ? ('已完成 ' + int(c.existing) + '/' + total + ' 集' + (int(c.extra) > 0 ? '，但库内另多 ' + int(c.extra) + ' 集（可能为后续季按同季编号或 TMDB 未收录）' : '') + '，已自动停止补集（记录保留）')
        : (int(c.expected) === 0 ? '尚未开播 / 暂无应集，已停用' : '已停用：不会自动检查与补全');
    }
  }
  else if (sc === 'err') {
    if (raw === 'infra') tip = '本机下载 / 磁盘 / 权限等环境异常，未计入失败次数，已按短退避自动重试' + nr;
    else tip = '最近一次运行异常（' + (raw || 'error') + '）'
      + (int(x.fail_count) ? '，已连续失败 ' + int(x.fail_count) + ' 次' : '') + nr;
  } else if (sc === 'warn') {
    if (raw === 'noreuse') tip = '源文件缺少 123 秒传哈希，需要重新上传';
    else if (raw === 'noepisode') tip = '源文件名无法识别集号，无法自动归档';
    else if (raw === 'nosource' || raw === 'skip') tip = '本次未找到可用分享源' + (x.last_run ? '（检查于 ' + ago(x.last_run) + '）' : '');
    else if (raw === 'sourceerror') tip = '上游搜索源异常，已按短退避自动重试';
    else if (int(c.missing) > 0) tip = '缺少 ' + int(c.missing) + ' 集（已有 ' + int(c.existing) + '/' + total + '）';
    else tip = st;
    tip += nr;
  } else if (sc === 'ok') {
    if (c.complete && int(c.future) > 0) {
      tip = '已播 ' + int(c.existing) + '/' + (int(c.expected) || int(c.existing)) + ' 集齐全，另有 ' + int(c.future) + ' 集待更新';
    } else {
      tip = int(c.expected) ? '已完成：' + int(c.existing) + '/' + total + ' 集齐全' : '运行正常';
    }
  } else {
    tip = '待运行' + nr;
  }
  return { label: st, sc: sc, dot: dot, tip: tip };
}
function subPlanText(x) {
  const se = (int(x.season) > 0) ? (' · 第' + int(x.season) + '季') : (subType(x) === 'movie' ? '' : ' · 全部季');
  if (x.cron) return 'cron ' + x.cron + se;
  return '每 ' + (x.interval_hours || 3) + ' 小时' + se;
}
function subQuality(x) {
  const q = String(x.quality || '2160p');
  return q === '1080p' ? '1080p 优先' : (q === 'auto' ? '自动清晰度' : '2160p / 4K 优先');
}
function subNext(x) {
  if (x.next_retry) return '下次 ' + fmtTime(x.next_retry);
  if (x.last_run) return '上次 ' + ago(x.last_run);
  return '尚未运行';
}
function syncSeasonField() {
  const sel = $('#pmt');
  if (!sel) return;
  const isMovie = sel.value === 'movie';
  const f = $('#pseasonField');
  if (f) f.style.display = isMovie ? 'none' : '';
  const rf = $('#prelfield');
  if (rf) rf.style.display = isMovie ? '' : 'none';
}

function subType(x) {
  const c = x.completion || {};
  return c.media_type || x.media_type || 'tv';
}
function subSeasonTag(x) {
  const c = x.completion || {};
  const sn = parseInt(c.season || x.season || 0, 10) || 0;
  if (subType(x) !== 'tv' || sn <= 0) return '';
  return `<span class="mtag season">第${sn}季</span>`;
}
function subTypeTag(x) {
  const t = subType(x);
  return `<span class="mtag ${t === 'movie' ? 'movie' : 'tv'}">${t === 'movie' ? '电影' : '剧集'}</span>`;
}
function subSearchHit(x) {
  if (!SUBQ) return true;
  const q = SUBQ.toLowerCase();
  const hay = (String(x.name || '') + ' ' + String(x.keyword || '') + ' ' + String((x.tmdb && x.tmdb.id) || x.tmdb_id || '')).toLowerCase();
  return hay.includes(q);
}
function subFilterMatch(x) {
  /* 「已归档」视图同样吃搜索词：否则输入无反应，用户会以为搜索坏了 */
  if (SUBFILTER === 'archived') return int(x.archived) === 1 && subSearchHit(x);
  if (SUBFILTER === 'disabled') return int(x.enabled) === 0 && int(x.archived) !== 1 && subSearchHit(x);
  if (!subSearchHit(x)) return false;
  if (SUBFILTER === 'done') return !!(x.completion && x.completion.complete && !int(x.completion.future));
  if (SUBFILTER === 'attention') return ['err', 'warn'].includes(subStatus(x)[1]);
  if (SUBFILTER === 'tv' || SUBFILTER === 'movie') return subType(x) === SUBFILTER;
  return true;
}
/* 当前筛选 + 搜索下应显示的订阅（已归档视图取 SUBARCH，其余取 SUBS） */
function subVisibleList() {
  return (SUBFILTER === 'archived') ? SUBARCH.filter(subFilterMatch) : SUBS.filter(subFilterMatch);
}
function updateSubChips() {
  const box = $('#subchips'); if (!box) return;
  /* 计数口径与列表一致：「全部」只算非归档（列表即 SUBS），归档单列，故 剧集+电影=全部 */
  const cnt = {all: SUBS.length, tv: 0, movie: 0, attention: 0, done: 0, archived: SUBARCH.length, disabled: 0};
  SUBS.forEach(x => {
    if (subType(x) === 'movie') cnt.movie++; else cnt.tv++;
    if (['err', 'warn'].includes(subStatus(x)[1])) cnt.attention++;
    if (x.completion && x.completion.complete && !int(x.completion.future)) cnt.done++;
    if (int(x.enabled) === 0 && int(x.archived) !== 1) cnt.disabled++;
  });
  $$('#subchips .chip').forEach(ch => {
    const f = ch.dataset.f;
    if (!ch.dataset.label) ch.dataset.label = ch.textContent;
    ch.innerHTML = `${esc(ch.dataset.label)} <b class="${cnt[f] ? '' : 'z'}">${cnt[f] || 0}</b>`;
  });
}
function subCardHTML(x) {
  const c = x.completion || {};
  const i = subStatusInfo(x);
  const archived = int(x.archived) === 1;
  const disabled = int(x.enabled) === 0 && !archived;
  const total = int(c.tmdb_total) || int(c.expected) || 0;
  const pct = total ? Math.min(100, Math.round(int(c.existing) * 100 / total)) : 0;
  const hasProg = total > 0;
  const progCls = !hasProg ? 'none' : (int(c.extra) > 0 ? 'warn' : (int(c.missing) === 0 ? 'ok' : (int(c.existing) > 0 ? 'warn' : 'none')));
  const extraTxt = int(c.extra) > 0 ? `，库内另多 ${int(c.extra)} 集` : '';
  const computing = (x.computing === true) && !(total > 0);
  const progress = computing
    ? `<div class="scard-prog computing" title="正在后台统计集数，稍后自动刷新"><span class="scard-bar"><i></i></span><span class="scard-pct">计算中…</span></div>`
    : (hasProg ? `<div class="scard-prog" title="入库 ${int(c.existing)} / 总 ${total} 集${int(c.missing) ? '，缺 ' + int(c.missing) + ' 集' : ''}${extraTxt}"><span class="scard-bar ${progCls}" role="progressbar" aria-valuemin="0" aria-valuemax="100" aria-valuenow="${pct}"><i style="width:${pct}%"></i></span><span class="scard-pct">${int(c.existing)}/${total}${int(c.extra) > 0 ? ' +' + int(c.extra) : ''}</span></div>` : '');
  const pg = SUBPROG[int(x.id)];
  const liveProg = (pg && pg.running) ? `<span class="mlive"><span class="mlive-dot"></span>${esc(pgLabel(pg))}</span>` : '';
  // P3-55：卡片视图与列表一致——运行中禁用「执行」，避免确认后才收到 already running
  const _runNow = !!(pg && pg.running) || ['running', 'stopping'].includes(normStatus(x.last_status));
  const sel = `<label class="subsel" onclick="event.stopPropagation()"><input type="checkbox" aria-label="${esc('选择 ' + (x.name || '订阅'))}" ${SUBSEL.has(int(x.id)) ? 'checked' : ''} onchange="toggleSubSel(${int(x.id)},this.checked)"></label>`;
  const missN = int(c.missing);
  /* 读屏名称带上状态与缺集：否则逐张只听到「查看订阅 X」，必须逐个开详情才能判断 */
  const cardName = '查看订阅 ' + (x.name || '未命名') + '，' + i.label
    + (hasProg ? '，入库 ' + int(c.existing) + '/' + total + (missN > 0 ? '，缺 ' + missN + ' 集' : '') : '');
  const poster = x.poster
    ? `<img src="${attr(x.poster)}" alt="" loading="lazy" decoding="async">`
    : `<span class="scard-fallback" aria-hidden="true">${esc((x.name || '?').slice(0, 1))}</span>`;
  const flag = archived ? '<span class="scard-flag">已归档</span>' : (disabled && i.label.indexOf('停用') < 0 ? '<span class="scard-flag">已停用</span>' : '');
  const statusHtml = liveProg || `<span class="scard-state ${i.dot}" title="${esc(i.tip)}"><i class="sdot ${i.dot}"></i><span>${esc(i.label)}</span></span><span class="scard-next">${esc(subNext(x))}</span>`;
  const actions = archived
    ? `<button class="scard-act" onclick="event.stopPropagation();detailSub(${x.id})" title="查看详情">详情</button>`
    : `<button class="scard-act" onclick="event.stopPropagation();panPlan(${x.id},this)" title="预演">预演</button>${_runNow ? '<button class="scard-act" disabled title="运行中，稍候">运行中…</button>' : `<button class="scard-act primary" onclick="event.stopPropagation();runSub(${x.id},this)" title="执行">执行</button>`}`;
  return `<div class="subcard scard${disabled ? ' off' : ''}${archived ? ' arch' : ''}" data-id="${x.id}" tabindex="0" role="button" aria-label="${esc(cardName)}" onclick="detailSub(${x.id})" onkeydown="if(event.target===event.currentTarget&&(event.key==='Enter'||event.key===' ')){event.preventDefault();detailSub(${x.id});}">
    ${sel}
    <div class="scard-thumb${x.poster ? '' : ' noimg'}">${poster}</div>
    <div class="scard-body">
      <div class="scard-top"><div class="scard-title" title="${attr(x.name || '')}">${esc(x.name || '未命名')}</div>${flag}<button class="scard-menu" onclick="subMenu(event,${x.id})" aria-label="更多操作：${esc(x.name || '订阅')}" title="更多操作">⋮</button></div>
      <div class="scard-status">${statusHtml}</div>
      ${progress}
      <div class="scard-foot"><span class="scard-plan">${esc(subPlanText(x))}</span><span class="scard-actions">${actions}</span></div>
    </div>
  </div>`;
}
/* 当前模式下应出现在 #subcards 里的卡片 id 序列（分组视图跳过已折叠的分类）。
   纯函数：renderSubs 与 patchSubCards 用它判断「可见集合/顺序是否变了」。 */
function subDomSig(list) {
  const ids = [];
  if (SUBVIEW === 'card' && SUBCATGROUP) {
    const groups = {};
    list.forEach(x => { const c = x.category || '未分类'; (groups[c] = groups[c] || []).push(x); });
    Object.keys(groups).sort((a, b) => String(a).localeCompare(String(b), 'zh')).forEach(c => {
      if (!COLLAPSE.has(c)) groups[c].forEach(x => ids.push(String(x.id)));
    });
  } else {
    list.forEach(x => ids.push(String(x.id)));
  }
  return ids.join(',');
}
/* renderSubs 以外的手段改写了 #subcards（骨架屏 / 错误态）时调用：作废渲染记录与在途分帧绘制 */
function subInvalidatePaint() {
  SUB_PAINT++;
  SUB_PAINTING = false;
  SUB_CARD_HTML = {};
  SUB_DOM_SIG = '';
}
function paintSubCardsGrouped(box, list) {
  const groups = {};
  list.forEach(x => { const c = x.category || '未分类'; (groups[c] = groups[c] || []).push(x); });
  const cats = Object.keys(groups).sort((a, b) => String(a).localeCompare(String(b), 'zh'));
  let html = '';
  cats.forEach(c => {
    const col = COLLAPSE.has(c);
    html += `<div class="grp-card"><button type="button" class="grp-card-head" aria-expanded="${col ? 'false' : 'true'}" onclick="toggleCat('${attrJS(c)}')"><span class="grp-caret">${col ? '▸' : '▾'}</span> <span class="grp-name">${esc(c)}</span><span class="grp-count">${groups[c].length} 个</span></button>`;
    if (!col) html += `<div class="mgrid">${groups[c].map(x => { const h = subCardHTML(x); SUB_CARD_HTML[String(x.id)] = h; return h; }).join('')}</div>`;
    html += `</div>`;
  });
  box.innerHTML = html;
}
function renderSubSkeleton() {
  subInvalidatePaint();
  const cards = $('#subcards');
  if (cards && SUBVIEW === 'card') {
    cards.style.display = 'grid';
    cards.innerHTML = Array.from({length: 6}).map(() => `<div class="subcard scard skeleton" aria-hidden="true"><div class="scard-thumb sk"></div><div class="scard-body"><span class="sk-line sk-title"></span><span class="sk-line sk-meta"></span><span class="sk-line sk-foot"></span></div></div>`).join('');
  }
  if ($('#suball') && SUBVIEW === 'table') {
    $('#suball').innerHTML = Array.from({length: 6}).map(() => `<tr class="skeleton"><td colspan="5"><span class="sk-line"></span></td></tr>`).join('');
  }
  if ($('#subcount')) $('#subcount').textContent = '正在同步订阅状态…';
}
function renderSubError(msg) {
  subInvalidatePaint();
  const html = `<div class="empty" style="grid-column:1/-1">订阅加载失败：${esc(msg || '未知错误')} <button class="ghost" onclick="loadSubs()">重试</button></div>`;
  const cards = $('#subcards');
  if (cards) cards.innerHTML = html;
  const tbody = $('#suball');
  if (tbody) tbody.innerHTML = `<tr><td colspan="5" class="small">订阅加载失败：${esc(msg || '未知错误')} <button class="btn-mini" onclick="loadSubs()">重试</button></td></tr>`;
  if ($('#subcount')) $('#subcount').textContent = '加载失败';
}
function paintSubCards(box, list) {
  const my = ++SUB_PAINT;
  SUB_PAINTING = true;
  let i = 0;
  const chunk = 24;
  const draw = () => {
    if (my !== SUB_PAINT) return;   // 已被新一轮渲染（或骨架屏/错误态）取代
    const part = list.slice(i, i + chunk);
    const htmls = part.map(subCardHTML);
    part.forEach((x, k) => { SUB_CARD_HTML[String(x.id)] = htmls[k]; });
    box.insertAdjacentHTML('beforeend', htmls.join(''));
    i += chunk;
    if (i < list.length) requestAnimationFrame(draw);
    else if (my === SUB_PAINT) SUB_PAINTING = false;
  };
  draw();
}
/* meta 分块 / 重拉返回后调用：只替换 HTML 有变化的卡片，其余 DOM 原样保留。
   可见集合或顺序变了（筛选、排序、分组、折叠、容器被换、分帧绘制未完成）时回退整表渲染。 */
function patchSubCards(ids) {
  const cards = $('#subcards');
  if (!cards || SUBVIEW !== 'card' || SUB_PAINTING || cards !== SUB_DOM_EL || !ids || !ids.length) { renderSubs(); return; }
  const list = sortSubs(subVisibleList());
  if (!list.length || subDomSig(list) !== SUB_DOM_SIG) { renderSubs(); return; }
  const byId = {};
  list.forEach(x => { byId[String(x.id)] = x; });
  ids.forEach(id => {
    const key = String(id), x = byId[key];
    if (!x) return;
    const el = cards.querySelector('.subcard[data-id="' + key + '"]');
    if (!el) return;
    const html = subCardHTML(x);
    if (SUB_CARD_HTML[key] === html) return;
    el.outerHTML = html;
    SUB_CARD_HTML[key] = html;
  });
  if ($('#subcount')) $('#subcount').textContent = subCountText();
  updateSubChips();
}
function renderSubs() {
  const list = sortSubs(subVisibleList());
  if ($('#subcount')) $('#subcount').textContent = subCountText();
  updateSubChips();
  const cards = $('#subcards'), table = $('#subtableWrap');
  if (cards) cards.style.display = SUBVIEW === 'card' ? (SUBCATGROUP ? 'block' : 'grid') : 'none';
  if (table) table.style.display = SUBVIEW === 'table' ? 'block' : 'none';
  const svCard = $('#svwCard'), svList = $('#svwList');
  if (svCard) { svCard.classList.toggle('on', SUBVIEW === 'card'); svCard.setAttribute('aria-pressed', SUBVIEW === 'card' ? 'true' : 'false'); }
  if (svList) { svList.classList.toggle('on', SUBVIEW === 'table'); svList.setAttribute('aria-pressed', SUBVIEW === 'table' ? 'true' : 'false'); }
  const gb = $('#subCatGroupBtn');
  if (gb) { gb.classList.toggle('on', SUBCATGROUP); gb.setAttribute('aria-pressed', SUBCATGROUP ? 'true' : 'false'); }
  const bS = $('#subDenStd'), bC = $('#subDenCmp');
  if (bS) bS.classList.toggle('on', SUBDENS === 'std');
  if (bC) bC.classList.toggle('on', SUBDENS === 'compact');
  if (cards) {
    cards.classList.toggle('dense', SUBDENS === 'compact');
    cards.classList.toggle('grouped', SUBVIEW === 'card' && SUBCATGROUP);
    if (SUBVIEW !== 'card') {
      // 表格视图：不再构建隐藏的卡片 DOM（268 条约上万节点），清空并作废增量记录
      if (cards.firstChild) cards.innerHTML = '';
      subInvalidatePaint();
    } else {
      cards.innerHTML = '';
      // 整表重建：记录本次写入的容器、可见序列与各卡片 HTML，供 patchSubCards 增量比对
      SUB_DOM_EL = cards;
      SUB_DOM_SIG = subDomSig(list);
      SUB_CARD_HTML = {};
      SUB_PAINT++;            // 作废上一轮尚未完成的分帧绘制（否则它会把旧卡片追加进新内容）
      SUB_PAINTING = false;
      if (!list.length) cards.innerHTML = '<div class="empty" style="grid-column:1/-1">没有匹配的订阅</div>';
      else if (SUBCATGROUP) paintSubCardsGrouped(cards, list);
      else paintSubCards(cards, list);
    }
  }
  const tb = $('#suball');
  if (tb) {
    // 卡片视图：不再构建隐藏的表格行
    if (SUBVIEW === 'table') tb.innerHTML = list.length ? renderSubRows(list) : '<tr><td colspan="5" class="small">没有匹配的订阅</td></tr>';
    else if (tb.firstChild) tb.innerHTML = '';
  }
}

function closeSubMenu() {
  const el = $('#submenu');
  if (el) el.style.display = 'none';
}
function subMenu(ev, id) {
  try { ev.preventDefault(); ev.stopPropagation(); } catch (e) {}
  const x = SUBS.find(s => int(s.id) === int(id)) || SUBARCH.find(s => int(s.id) === int(id)) || {};
  const _run = ['running', 'stopping'].includes(String(x.last_status));
  const items = int(x.archived) === 1
    ? [['详情', `detailSub(${id})`],
       ['预演', `panPlan(${id},null)`],
       [FAV.has(int(id)) ? '取消收藏置顶' : '收藏置顶', `toggleFav(${id})`]]
    : [['详情', `detailSub(${id})`],
       ['预演', `panPlan(${id},null)`],
       ['执行', `runSub(${id},null)`],
       ...(_run ? [['停止', `stopSub(${id},null)`]] : []),
       [FAV.has(int(id)) ? '取消收藏置顶' : '收藏置顶', `toggleFav(${id})`],
       ['编辑转存设置', `editSub(${id})`]];
  const el = $('#submenu');
  if (!el) return;
  el.innerHTML = items.map(it => `<button class="${it[2] || ''}" onclick="closeSubMenu();${it[1]}">${it[0]}</button>`).join('');
  el.style.display = 'block';
  const r = (ev.currentTarget || ev.target).getBoundingClientRect();
  let left = Math.max(8, Math.min(r.right - 178, window.innerWidth - 186));
  let top = Math.min(r.bottom + 6, window.innerHeight - el.offsetHeight - 10);
  el.style.left = left + 'px';
  el.style.top = Math.max(8, top) + 'px';
}
document.addEventListener('click', () => closeSubMenu());

function renderAutoBar(auto) {
  /* T-02 自动调度状态摘要：开关仍在「设置」页维护，这里只读展示 */
  const el = $('#autobar');
  if (!el) return;
  const on = !!(auto && (auto.auto || auto.enabled));
  el.textContent = '自动调度：' + (on ? '已开启' : '已关闭');
  el.className = 'small autostate ' + (on ? 'on' : 'off');
}
function subCountText() {
  const pending = SUBS.some(x => x.computing === true);
  return `当前 ${SUBS.filter(x => int(x.enabled) === 1).length} 个启用订阅 / 共 ${SUBS.length + SUBARCH.length} 个 · 已归档 ${SUBARCH.length}${pending ? ' · 状态同步中' : ''}`;
}

/* 海报单独批量拉取：不依赖耗时较长的 123 目录完成度扫描，先让卡片出图 */
async function loadSubPosters() {
  // D5-P2：代次守卫——切页/重复进入时旧的海报请求结果不再覆写当前视图。
  const _gen = (window._posterGen = (window._posterGen || 0) + 1);
  const r = await api('/api/pan/subscriptions/posters', {timeout: 30000});
  if (_gen !== window._posterGen) return;
  const map = (r && r.posters) || {};
  let changed = false;
  SUBS.forEach(x => {
    const u = map[x.id] || map[String(x.id)];
    if (u && x.poster !== u) { x.poster = u; changed = true; }
  });
  if (!changed) return;
  document.querySelectorAll('#subcards .subcard[data-id]').forEach(card => {
    const u = map[card.dataset.id];
    const thumb = card.querySelector('.scard-thumb');
    if (!u || !thumb || thumb.querySelector('img')) return;
    const fb = thumb.querySelector('.scard-fallback');
    if (fb) fb.remove();
    thumb.classList.remove('noimg');
    const img = document.createElement('img');
    img.src = u;
    img.alt = '';
    img.loading = 'lazy';
    img.decoding = 'async';
    thumb.insertBefore(img, thumb.firstChild);
  });
}

/* 先渲染轻量列表，再在后台补 TMDB/网盘完成度；切页或重复进入会取消旧请求 */
/* M-09：把一块 meta=1 结果合并进 SUBS（显式刷新 computing 标志），
   返回 {ids: 本块涉及的订阅 id, computing: 该块是否仍有 computing 项} */
function _applyMetaChunk(arr) {
  const byId = {};
  (Array.isArray(arr) ? arr : []).forEach(x => { if (x && x.id != null) byId[x.id] = x; });
  const ids = Object.keys(byId);
  SUBS = SUBS.map(x => {
    const m = byId[x.id];
    if (!m) return x;
    const merged = Object.assign({}, x, m, {_metaPending: false, _metaFailed: false});
    merged.computing = (m.computing === true);
    return merged;
  });
  let hasComputing = false;
  SUBS.forEach(s => {
    if (byId[s.id] && s.computing === true && !(int((s.completion || {}).expected) > 0)) hasComputing = true;
  });
  return {ids: ids, computing: hasComputing};
}
/* P3-53：缓存写入移出渲染主流程（空闲回调），避免每次 loadSubs 同步序列化 268 条订阅卡住一帧 */
function _persistSubsCache() {
  const s = SUBS, a = SUBARCH;
  const go = () => { try { Cache.set('subs', s); Cache.set('subsArch', a); } catch (e) {} };
  if (typeof requestIdleCallback === 'function') requestIdleCallback(go, {timeout: 1500});
  else setTimeout(go, 200);
}
async function loadMpStatus() {
  const el = $('#mpSyncState'); if (!el) return;
  try {
    const r = await api('/api/mp/status', {timeout: 8000});
    if (!r || !r.configured) {
      el.textContent = 'MoviePilot 未配置（设置 → MoviePilot）';
      el.className = 'small autostate off';
      return;
    }
    if (r.syncing) {
      el.textContent = 'MoviePilot 同步中…';
      el.className = 'small autostate on';
      return;
    }
    if (r.last_ok === false) {
      el.textContent = 'MoviePilot 同步失败：' + (r.last_error || '未知错误');
      el.className = 'small autostate off';
      return;
    }
    if (r.last_ok === true) {
      el.textContent = 'MoviePilot 已同步 ' + (r.last_sync ? ago(r.last_sync) : '') + ' · ' + int(r.last_count) + ' 条';
      el.className = 'small autostate on';
      return;
    }
    el.textContent = 'MoviePilot 尚未同步';
    el.className = 'small autostate off';
  } catch (e) {
    el.textContent = 'MoviePilot 状态未知';
    el.className = 'small autostate off';
  }
}
async function syncMoviePilot(btn) {
  if (window._MP_SYNCING) { toast('MoviePilot 同步进行中，请稍候…', 'warn'); return; }
  window._MP_SYNCING = true;
  if (btn && btn.tagName === 'BUTTON') setBusy(btn, true, '同步中…');
  try {
    const r = await api('/api/mp/sync', {method: 'POST', timeout: 90000});
    toast(`MoviePilot 同步完成：拉取 ${int(r.fetched)} · 新增 ${int(r.created)} · 更新 ${int(r.updated)} · 归档 ${int(r.archived)}`, 'ok');
    await loadSubs();
    loadMpStatus();
  } catch (e) {
    toast('MoviePilot 同步失败：' + e.message, 'err');
    loadMpStatus();
  } finally {
    window._MP_SYNCING = false;
    if (btn && btn.tagName === 'BUTTON') setBusy(btn, false);
  }
}
async function loadSubs() {
  const my = ++SUB_REQ;
  // 缓存优先：先用上次数据秒开，再后台刷新
  let _cacheHit = false;
  try {
    const _cs = Cache.get('subs', 86400000), _ca = Cache.get('subsArch', 86400000);
    if (Array.isArray(_cs) && _cs.length) {
      SUBS = _cs.map(function(x){ return Object.assign({}, x, {_metaPending:false, _metaFailed:false}); }); if (Array.isArray(_ca)) SUBARCH = _ca;
      renderSubs(); _cacheHit = true;
    }
  } catch (e) {}
  if (SUB_CTRL) SUB_CTRL.abort();
  const ctrl = new AbortController();
  SUB_CTRL = ctrl;
  if (!_cacheHit) renderSubSkeleton();
  try {
    const [base, auto] = await Promise.all([
      api('/api/pan/subscriptions', {signal: ctrl.signal, timeout: 20000}),
      api('/api/auto', {signal: ctrl.signal, timeout: 8000}).catch(() => null)
    ]);
    if (my !== SUB_REQ) return;
    const _all = Array.isArray(base) ? base : [];
    SUBARCH = _all.filter(x => int(x.archived) === 1)
      .map(x => Object.assign({}, x, {_metaPending: false, _metaFailed: false}));
    SUBS = _all.filter(x => int(x.archived) !== 1)
      .map(x => Object.assign({}, x, {_metaPending: true, _metaFailed: false}));
    // 选择态与当前数据对齐：剔除已删除/移入归档的 id（U3-01）
    // R4-E P1-5：选择态对齐原先只按 SUBS（非归档）求存活集，归档区已勾选的 id 会被剔掉，
    // 导致「批量删除 / 批量启用」在归档区漏项。存活集必须覆盖 SUBS ∪ SUBARCH。
    try {
      const _alive = new Set(SUBS.map(x => int(x.id)).concat(SUBARCH.map(x => int(x.id))));
      [...SUBSEL].forEach(id => { if (!_alive.has(id)) SUBSEL.delete(id); });
    } catch (e) {}
    _persistSubsCache();
    renderAutoBar(auto);
    loadMpStatus();
    renderSubs();
    loadSubPosters().catch(() => {});
    loadArchivedMeta().catch(() => {});

    try {
      // M-09：meta 现为「只读缓存，未命中返回 {computing:true} 并后台计算」。
      // 分块拉取后，对仍含 computing 的块做有限次重拉，直到无 computing 或次数用尽。
      // 每块返回只增量替换有变化的卡片（patchSubCards），不再整表重绘。
      const CHUNK = SUB_META_CHUNK;
      const _computingOffsets = [];
      // P2-9：首屏 meta 分块并发池（限 5 路），替代原串行 await，降低首屏等待。
      const _offsets = [];
      for (let off = 0; off < SUBS.length; off += CHUNK) _offsets.push(off);
      const _POOL = 5;
      let _oidx = 0;
      const _worker = async () => {
        for (;;) {
          const k = _oidx++;
          if (k >= _offsets.length) return;
          if (my !== SUB_REQ) return;
          const off = _offsets[k];
          let full;
          try {
            full = await api(`/api/pan/subscriptions?meta=1&limit=${CHUNK}&offset=${off}`,
              {signal: ctrl.signal, timeout: 30000});
          } catch (e) {
            if (e.name === 'AbortError' || my !== SUB_REQ) return;
            throw e;
          }
          if (my !== SUB_REQ) return;
          const m = _applyMetaChunk(full);
          if (m.computing) _computingOffsets.push(off);
          patchSubCards(m.ids);
        }
      };
      const _workers = [];
      for (let w = 0; w < Math.min(_POOL, _offsets.length); w++) _workers.push(_worker());
      await Promise.all(_workers);
      if (my !== SUB_REQ) return;
      // 有限重拉：最多 6 次、间隔 2.5s；SUB_REQ 守卫防止切换/并发覆盖
      for (let attempt = 1; _computingOffsets.length && attempt <= 6; attempt++) {
        await new Promise(res => setTimeout(res, 2500));
        if (my !== SUB_REQ) return;
        let stillAny = false;
        for (const off of _computingOffsets) {
          const full = await api(`/api/pan/subscriptions?meta=1&limit=${CHUNK}&offset=${off}`,
            {signal: ctrl.signal, timeout: 30000});
          if (my !== SUB_REQ) return;
          const m = _applyMetaChunk(full);
          if (m.computing) stillAny = true;
          patchSubCards(m.ids);
        }
        if (!stillAny) break;
      }
    } catch (e) {
      if (e.name === 'AbortError') return;
      if (my !== SUB_REQ) return;
      SUBS = SUBS.map(x => Object.assign({}, x, {_metaPending: false, _metaFailed: true}));
      renderSubs();
      toast('TMDB / 网盘状态同步失败：' + e.message, 'err');
    }
  } catch (e) {
    if (e.name === 'AbortError') return;
    if (my !== SUB_REQ) return;
    if (_cacheHit && SUBS.length) {
      // 已有缓存快照：保留列表只提示刷新失败（与仪表盘一致），免得网络一抖就把正在浏览的列表换成错误面板
      toast('刷新失败，当前显示缓存数据：' + e.message, 'warn');
      return;
    }
    renderSubError(e.message);
    toast('订阅加载失败：' + e.message, 'err');
  }
}
/* 离开订阅页时调用（boot.js showPage）：中止在途 meta / 海报 / 归档请求并作废代次，
   避免离开后仍占用网络与主线程、在后台重绘。 */
function subLeave() {
  SUB_REQ++;
  if (SUB_CTRL) { try { SUB_CTRL.abort(); } catch (e) {} SUB_CTRL = null; }
  window._posterGen = (window._posterGen || 0) + 1;
  window._subarchGen = (window._subarchGen || 0) + 1;
  if (typeof detailStopPoll === 'function') detailStopPoll();
}
async function loadArchivedMeta() {
  if (!SUBARCH.length) return;
  // Phase5：代次守卫 + AbortController——归档列表被重新加载（loadSubs 替换 SUBARCH）后，
  // 旧的 meta 请求不能再用旧响应覆盖新列表，否则归档订阅永远停在「待运行」。
  const _gen = (window._subarchGen = (window._subarchGen || 0) + 1);
  const _idsAtStart = SUBARCH.map(x => int(x.id)).join(',');
  try {
    const CHUNK = SUB_META_CHUNK;
    for (let off = 0; off < SUBARCH.length; off += CHUNK) {
      if (_gen !== window._subarchGen) return;               // 已有更新的加载接管
      const full = await api(`/api/pan/subscriptions?meta=1&archived=1&limit=${CHUNK}&offset=${off}`, {timeout: 30000});
      if (_gen !== window._subarchGen) return;
      if (SUBARCH.map(x => int(x.id)).join(',') !== _idsAtStart) return;  // 归档集合已变，放弃本次合并
      const byId = {};
      (Array.isArray(full) ? full : []).forEach(x => { byId[x.id] = x; });
      SUBARCH = SUBARCH.map(x => byId[x.id] ? Object.assign({}, x, byId[x.id]) : x);
      if (SUBFILTER === 'archived') patchSubCards(Object.keys(byId));
    }
  } catch (e) {
    // Phase5：不再完全静默；保留旧数据但记录警示（仅在仍是当前代时提示）
    if (_gen === window._subarchGen) { try { console.warn('归档订阅状态同步失败：', e && e.message); } catch (_) {} }
  }
}

function subMissing(x) { const c = x.completion || {}; return int(c.missing); }
function sortSubs(list) {
  const arr = list.slice();
  if (SUBSORT === 'missing') arr.sort((a, b) => subMissing(b) - subMissing(a));
  else if (SUBSORT === 'progress') { const p = x => { const c = x.completion || {}; const t = int(c.tmdb_total) || int(c.expected) || 0; return t ? int(c.existing) / t : 1; }; arr.sort((a, b) => p(a) - p(b)); }
  else if (SUBSORT === 'recent') arr.sort((a, b) => String(b.last_run || '').localeCompare(String(a.last_run || '')));
  else if (SUBSORT === 'name') arr.sort((a, b) => String(a.name || '').localeCompare(String(b.name || ''), 'zh'));
  arr.sort((a, b) => (FAV.has(int(b.id)) ? 1 : 0) - (FAV.has(int(a.id)) ? 1 : 0));
  return arr;
}

function pgLabel(pg) {
  if (!pg) return '';
  const ph = pg.phase || '';
  const mp = { plan: '聚合候选中', move: '转存中', done: '完成', fail: '失败', error: '异常', skip: '跳过' };
  let t = mp[ph] || '执行中';
  if (ph === 'move' && pg.total) t = '转存中 ' + int(pg.moved) + '/' + int(pg.total);
  if (pg.msg) t += ' · ' + clip(pg.msg, 40);
  return t;
}

function subRowHTML(x) {
  const c2 = x.completion || {};
  const i = subStatusInfo(x);
  const archived = int(x.archived) === 1;
  const disabled = int(x.enabled) === 0 && !archived;
  const pg = SUBPROG[int(x.id)];
  const liveTxt = (pg && pg.running) ? `<div class="small live">${esc(pgLabel(pg))}</div>` : '';
  const running = String(x.last_status || '') === 'running' || (SUBPROG[int(x.id)] && SUBPROG[int(x.id)].running);
  const fav = FAV.has(int(x.id));
  const total = int(c2.tmdb_total) || int(c2.expected) || 0;
  const hasProg = total > 0;
  const pct = total ? Math.min(100, Math.round(int(c2.existing) * 100 / total)) : 0;
  const progCls = !hasProg ? 'none' : (int(c2.extra) > 0 ? 'warn' : (int(c2.missing) === 0 ? 'ok' : (int(c2.existing) > 0 ? 'warn' : 'none')));
  const progress = hasProg
    ? `<div class="row-prog" title="入库 ${int(c2.existing)} / 总 ${total} 集${int(c2.missing) ? '，缺 ' + int(c2.missing) + ' 集' : ''}"><span class="scard-bar ${progCls}"><i style="width:${pct}%"></i></span><span class="row-prog-num">${int(c2.existing)}/${total}${int(c2.extra) > 0 ? ' +' + int(c2.extra) : ''}</span></div>`
    : ((x.computing === true) ? '<div class="small">计算中…</div>' : '');
  const seasonN = int(c2.season) || int(x.season);
  const seasonTxt = (subType(x) !== 'movie' && seasonN > 0) ? '第 ' + seasonN + ' 季' : '';
  const q = String(x.quality || '2160p');
  const qTxt = q === '1080p' ? '1080p' : (q === 'auto' ? '自动' : '4K');
  const catMeta = [subType(x) === 'movie' ? '电影' : '剧集', seasonTxt, qTxt].filter(Boolean).join(' · ');
  const kwTxt = (x.keyword && x.keyword !== x.name) ? x.keyword : '';
  const flag = archived ? ' <span class="mtag arch">已归档</span>' : (disabled && i.label.indexOf('停用') < 0 ? ' <span class="mtag off">已停用</span>' : '');
  const actions = archived
    ? `<button class="btn-mini" onclick="detailSub(${x.id})">详情</button><button class="btn-mini" onclick="event.stopPropagation();subMenu(event,${x.id})" aria-label="更多操作">⋮</button>`
    : `<button class="btn-mini" onclick="detailSub(${x.id})">详情</button>${running ? '<button class="btn-mini" disabled>运行中…</button>' : '<button class="btn-mini" onclick="runSub(' + x.id + ',this)">执行</button>'}<button class="btn-mini" onclick="event.stopPropagation();subMenu(event,${x.id})" aria-label="更多操作">⋮</button>`;
  return `<tr>
    <td data-label="名称"><div class="row-name"><label class="subsel"><input type="checkbox" aria-label="${esc('选择 ' + (x.name || '订阅'))}" ${SUBSEL.has(int(x.id)) ? 'checked' : ''} onchange="toggleSubSel(${int(x.id)},this.checked)"></label><button class="starbtn ${fav ? 'on' : ''}" onclick="toggleFav(${int(x.id)})" aria-label="${esc((fav ? '取消收藏置顶 ' : '收藏置顶 ') + (x.name || '订阅'))}" title="收藏置顶">★</button><b>${esc(x.name || '未命名')}</b>${flag}</div>${kwTxt ? `<div class="small row-kw">${esc(kwTxt)}</div>` : ''}${liveTxt}</td>
    <td data-label="分类"><span class="tag">${esc(x.category || '未分类')}</span><div class="small row-catmeta">${esc(catMeta)}</div></td>
    <td data-label="计划" class="small"><div class="row-plan">${esc(subPlanText(x))}</div><div class="small row-next">${esc(subNext(x))}</div></td>
    <td data-label="状态"><span class="scard-state ${i.dot}" title="${esc(i.tip)}"><i class="sdot ${i.dot}"></i><span>${esc(i.label)}</span></span>${progress}</td>
    <td data-label="操作"><div class="table-actions">${actions}</div></td>
  </tr>`;
}
function renderSubRows(list) {
  if (!SUBCATGROUP) return list.map(subRowHTML).join('');
  const groups = {};
  list.forEach(x => { const c = x.category || '未分类'; (groups[c] = groups[c] || []).push(x); });
  const cats = Object.keys(groups).sort((a, b) => String(a).localeCompare(String(b), 'zh'));
  let html = '';
  cats.forEach(c => {
    const col = COLLAPSE.has(c);
    html += `<tr class="grp-row"><td colspan="5"><button type="button" class="grp-row-btn" aria-expanded="${col ? 'false' : 'true'}" onclick="toggleCat('${attrJS(c)}')"><span class="grp-caret">${col ? '▸' : '▾'}</span> ${esc(c)} <span class="small">${groups[c].length}</span></button></td></tr>`;
    if (!col) html += groups[c].map(subRowHTML).join('');
  });
  return html;
}

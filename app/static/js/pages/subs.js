/* subs.js — 订阅管理：状态、预演面板、批量操作 */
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
function subStatHTML(x) {
  const i = subStatusInfo(x);
  return `<span class="mstat ${i.dot}" title="${esc(i.tip)}"><i class="sdot ${i.dot}"></i><span class="mlabel">${esc(i.label)}</span></span>`;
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
    ? `<button class="scard-act primary" onclick="event.stopPropagation();archiveSub(${x.id},0,1)" title="恢复为启用订阅">恢复</button>`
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
function attrJS(s) {
  // 用于 onclick="fn('...')" 这类 JS 字符串参数：先做 JS 转义，再做 HTML 属性转义。
  // 不能直接用 esc/attr：HTML 解析器会把 &#39; 解码回 '，从而破坏 JS 字符串。
  return esc(String(s == null ? '' : s)
    .replace(/\\/g, '\\\\')
    .replace(/'/g, "\\'")
    .replace(/\r/g, '\\r')
    .replace(/\n/g, '\\n')
    .replace(/\u2028/g, '\\u2028')
    .replace(/\u2029/g, '\\u2029'));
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
    ? [['恢复订阅', `archiveSub(${id},0,1)`],
       ['取消归档', `archiveSub(${id},0,0)`],
       ['预演', `panPlan(${id},null)`],
       ['删除', `panDel(${id},'${attrJS(x.name)}')`, 'danger']]
    : [['详情', `detailSub(${id})`],
       ['预演', `panPlan(${id},null)`],
       ['执行', `runSub(${id},null)`],
       ...(_run ? [['停止', `stopSub(${id},null)`]] : []),
       [FAV.has(int(id)) ? '取消收藏置顶' : '收藏置顶', `toggleFav(${id})`],
       ['编辑订阅', `editSub(${id})`],
       ['归档', `archiveSub(${id},1)`],
       ['删除', `panDel(${id},'${attrJS(x.name)}')`, 'danger']];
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
  detailStopPoll();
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
async function archiveSub(id, on, enable) {
  // P2-11：加 in-flight 守卫（连点会重复 POST 同一订阅）+ 归档类操作二次确认，
  // 避免误归档以及重复提交。
  if (window._ARCH_INFLIGHT) { toast('操作进行中，请稍候', 'warn'); return; }
  if (on && !(await confirmDialog('归档订阅 #' + id + '？\n归档后不再自动调度（可从「已归档」恢复）。', {confirmText: '归档'}))) return;
  window._ARCH_INFLIGHT = true;
  try {
    const body = {archived: on ? 1 : 0};
    if (on) body.enabled = 0;
    else if (enable) body.enabled = 1;
    await api('/api/pan/subscriptions/' + id, {method: 'POST', body: JSON.stringify(body)});
    toast(on ? '已归档' : (enable ? '已恢复为启用订阅' : '已取消归档'), 'ok');
    loadSubs();
  } catch (e) { toast('归档失败：' + e.message, 'err'); }
  finally { window._ARCH_INFLIGHT = false; }
}
/* P3-46：必填校验绑定到字段——失败时 aria-invalid + 字段下错误文本（aria-describedby），
   并把焦点移到第一个错误字段；不再只弹一条 toast 让读屏用户逐个 Tab 排查。 */
function _subFieldError(id, msg) {
  const el = $('#' + id); if (!el) return;
  const err = $('#' + id + 'Err');
  if (msg) { el.setAttribute('aria-invalid', 'true'); if (err) { err.textContent = msg; err.hidden = false; } }
  else { el.removeAttribute('aria-invalid'); if (err) { err.textContent = ''; err.hidden = true; } }
}
function _subValidateRequired() {
  const nm = (($('#pn') || {}).value || '').trim();
  const kw = (($('#pk') || {}).value || '').trim();
  const ct = (($('#pc') || {}).value || '').trim();
  _subFieldError('pn', nm ? '' : '请填写名称');
  _subFieldError('pk', kw ? '' : '请填写搜索关键词');
  _subFieldError('pc', ct ? '' : '请选择分类（决定入库目录）');
  const first = !nm ? $('#pn') : (!kw ? $('#pk') : (!ct ? $('#pc') : null));
  if (first) { try { first.focus(); } catch (e) {} return false; }
  return true;
}
/* 新增订阅：类型由 TMDB 条目带出时，同步按条目信息自动识别分类；
   识别失败或用户已手选时保持原值，分类仍可修改。 */
let ADD_CAT_REQ = 0;
let ADD_CAT_T = 0;
async function autoPickCat(name, mediaType, tmdbId) {
  const pc = $('#pc');
  if (!pc) return;
  // 用户手选过分类就绝不覆盖；自动值可随名称/类型变化刷新。
  if (pc.value && pc.dataset.auto !== '1') return;
  const my = ++ADD_CAT_REQ;
  const hint = $('#pcHint');
  if (hint) { hint.hidden = false; hint.textContent = '正在自动识别分类…'; }
  const cat = await guessCat(name, mediaType, tmdbId);
  if (my !== ADD_CAT_REQ) return;
  const cur = $('#pc');
  if (!cur || cur !== pc || (cur.value && cur.dataset.auto !== '1')) {
    if (hint && (!cur || !cur.value)) { hint.textContent = ''; hint.hidden = true; }
    return;
  }
  if (cat) {
    cur.value = cat;
    cur.dataset.auto = '1';
    _subFieldError('pc', '');
    if (hint) { hint.textContent = '已按条目信息自动选择，可修改'; hint.hidden = false; }
  } else if (hint) {
    hint.textContent = '未能自动识别，请手动选择';
    hint.hidden = false;
  }
  syncSubPreview();
}
function autoPickCatFromForm() {
  clearTimeout(ADD_CAT_T);
  const raw = ((($('#pn') || {}).value || '').trim()) || ((($('#pk') || {}).value || '').trim());
  const name = raw.replace(/\s*[（(]\s*(?:19|20)\d{2}\s*[)）]\s*$/, '').trim() || raw;
  const mt = ($('#pmt') || {}).value || 'tv';
  const tid = int(($('#ptmdb') || {}).value) || 0;
  if (name) autoPickCat(name, mt, tid);
}
// 输入停顿即识别，不必等输入框失焦；用户手选过分类时不打扰。
function scheduleAutoPickCat() {
  clearTimeout(ADD_CAT_T);
  const pc = $('#pc');
  if (pc && pc.value && pc.dataset.auto !== '1') return;
  ADD_CAT_T = setTimeout(autoPickCatFromForm, 600);
}
function catTouched() {
  clearTimeout(ADD_CAT_T);
  ADD_CAT_REQ++;
  _subFieldError('pc', '');
  const pc = $('#pc'); if (pc) delete pc.dataset.auto;
  const h = $('#pcHint'); if (h) { h.hidden = true; h.textContent = ''; }
  syncSubPreview();
}

/* 订阅表单：类型分段控件与右侧实时预览（不写库，仅反映当前输入）。 */
function setSubMt(v) {
  const sel = $('#pmt');
  if (!sel) return;
  sel.value = v;
  if (typeof sel.onchange === 'function') sel.onchange();
  syncMtSeg();
  syncSubPreview();
}
function syncMtSeg() {
  const sel = $('#pmt');
  const v = sel ? sel.value : 'tv';
  $$('#subMtSeg .seg-btn').forEach(b => {
    const on = b.dataset.mt === v;
    b.classList.toggle('on', on);
    b.setAttribute('aria-pressed', on ? 'true' : 'false');
  });
}
function _subPrevText(id, v) { const e = $('#' + id); if (e) e.textContent = v; }
function syncSubPreview() {
  const pc = $('#pc');
  const cat = ((pc && pc.value) || '').trim();
  const auto = !!(pc && cat && pc.dataset.auto === '1');
  const nm = ((($('#pn') || {}).value || '').trim()) || ((($('#pk') || {}).value || '').trim());
  const movie = (($('#pmt') || {}).value) === 'movie';
  _subPrevText('subPrevName', nm || '未命名订阅');
  _subPrevText('subPrevPoster', (nm || '订').slice(0, 1));
  _subPrevText('subPrevType', movie ? '电影' : '剧集');
  const catEl = $('#subPrevCat');
  if (catEl) {
    catEl.textContent = cat ? (auto ? cat + ' · 自动' : cat) : '待识别';
    catEl.classList.toggle('accent', auto);
  }
  const badge = $('#pcAutoBadge'); if (badge) badge.hidden = !auto;
  const note = $('#subPrevNote');
  if (note) note.textContent = auto ? '已自动识别分类，可修改' : (cat ? '已手动指定分类' : '输入名称后自动识别分类，可随时修改');
  const seasonRow = $('#subPrevSeasonRow'); if (seasonRow) seasonRow.hidden = movie;
  const season = parseInt((($('#pseason') || {}).value) || '0', 10) || 0;
  _subPrevText('subPrevSeason', season > 0 ? '第 ' + season + ' 季' : '全部季');
  const q = (($('#pq') || {}).value) || '2160p';
  _subPrevText('subPrevQ', q === '1080p' ? '1080p 优先' : (q === 'auto' ? '自动' : '2160p / 4K 优先'));
  const iv = parseInt((($('#pi') || {}).value) || '12', 10) || 12;
  _subPrevText('subPrevI', iv + ' 小时');
  const cron = ((($('#pcron') || {}).value) || '').trim();
  _subPrevText('subPrevCron', cron || '跟随间隔');
}

function openAddSub() {
  _EDITING = 0;
  ADD_CAT_REQ++;
  clearTimeout(ADD_CAT_T);
  const pcOpts = '<option value="">请选择分类</option>' + CATS.map(c => `<option value="${attr(c)}">${esc(c)}</option>`).join('');
  openDrawer('新增订阅', `
    <div class="subsheet">
      <div class="subsheet-main">
        <div class="subsheet-sec">
          <div class="subsheet-sec-head"><b>基本信息</b><span>名称建议带年份（如：末路兼职 (2025)）；关键词用于搜索资源，分类决定入库目录</span></div>
          <div class="form-grid subgrid-2">
            <label class="field"><span>名称</span><input id="pn" required aria-required="true" aria-describedby="pnErr" placeholder="例如：末路兼职 (2025)" oninput="_subFieldError('pn','');scheduleAutoPickCat();syncSubPreview()" onblur="autoPickCatFromForm()"><span class="field-err" id="pnErr" role="alert" hidden></span></label>
            <label class="field"><span>搜索关键词</span><input id="pk" required aria-required="true" aria-describedby="pkErr" placeholder="剧名 / 关键词（建议不带年份）" oninput="_subFieldError('pk','');scheduleAutoPickCat();syncSubPreview()" onblur="autoPickCatFromForm()"><span class="field-err" id="pkErr" role="alert" hidden></span></label>
            <div class="field">
              <span>类型</span>
              <div class="seg" id="subMtSeg" role="group" aria-label="订阅类型">
                <button type="button" class="seg-btn on" data-mt="tv" aria-pressed="true" onclick="setSubMt('tv')">剧集</button>
                <button type="button" class="seg-btn" data-mt="movie" aria-pressed="false" onclick="setSubMt('movie')">电影</button>
              </div>
              <select id="pmt" style="display:none" tabindex="-1" aria-hidden="true"><option value="tv" selected>剧集</option><option value="movie">电影</option></select>
            </div>
            <label class="field"><span>分类<em class="auto-badge" id="pcAutoBadge" hidden>自动</em></span><select id="pc" required aria-required="true" aria-label="分类" aria-describedby="pcErr pcHint" onchange="catTouched()"></select><span class="field-err" id="pcErr" role="alert" hidden></span><span class="small" id="pcHint" hidden></span></label>
          </div>
        </div>
        <div class="subsheet-sec">
          <div class="subsheet-sec-head"><b>入库与调度</b><span>清晰度与抓取频率，保存后可随时调整</span></div>
          <div class="form-grid subgrid-3">
            <label class="field"><span>清晰度</span><select id="pq" onchange="syncSubPreview()"><option value="2160p" selected>2160p / 4K 优先</option><option value="1080p">1080p 优先</option><option value="auto">自动</option></select></label>
            <label class="field" id="pseasonField"><span>第几季（0=全部季）</span><input id="pseason" type="number" value="0" min="0" placeholder="例如：2" oninput="syncSubPreview()"></label>
            <label class="field"><span>间隔（小时）</span><input id="pi" type="number" value="12" min="1" oninput="syncSubPreview()"></label>
          </div>
        </div>
        <details class="adv subsheet-adv">
          <summary>高级选项<span class="small">cron 定时 · 重命名 · 剧集命名模板</span></summary>
          <div class="form-grid subgrid-2">
            <label class="field span2"><span>cron 表达式（可选）</span><input id="pcron" placeholder="分 时 日 月 周，例如 0 4 * * *" oninput="cronPreview('pcron','pcronPrev');syncSubPreview()"></label>
            <div class="field span2 cron-prev-wrap"><div class="cron-tpl">常用：<button type="button" class="chip" onclick="setCron('pcron',this,'0 4 * * *')">每天4点</button><button type="button" class="chip" onclick="setCron('pcron',this,'0 9 * * 1-5')">工作日9点</button><button type="button" class="chip" onclick="setCron('pcron',this,'0 */6 * * *')">每6小时</button><button type="button" class="chip" onclick="setCron('pcron',this,'0 20 * * 0')">每周日20点</button></div><div id="pcronPrev" class="cron-prev"></div></div>
            <label class="field"><span>重命名正则（可选）</span><input id="prgx" placeholder="对分享目录名做 re.sub"></label>
            <label class="field"><span>替换模板（可选）</span><input id="prp" placeholder="支持分组，如 $1"></label>
            <label class="field span2"><span>剧集命名模板（可选）</span><input id="pet" placeholder="留空默认：剧名 (年份) - SxxExx - 标题 [清晰度].ext；可用 {show}/{year}/{season}/{episode}/{title}/{quality}/{ext}"></label>
            <label class="field"><span>集号偏移（可选）</span><input id="poff" type="number" value="0" step="1" placeholder="如 -170；默认自动按 TMDB 季集数换算"></label>
            <label class="field"><span>季集数覆盖（可选）</span><input id="psmap" placeholder="如 1:28,2:10 或 JSON；优先于 TMDB 季结构"></label>
            <label class="field" id="prelfield" style="display:none"><span>上映日期覆盖（可选）</span><input id="prel" placeholder="YYYY-MM-DD；留空按 TMDB"></label>
            <div class="field span2">
              <div style="display:flex;gap:8px;align-items:center;flex-wrap:wrap">
                <button type="button" class="ghost" id="subRenamePreview" onclick="subRenamePreview(this)">命名预览</button>
                <span class="small" id="subRenamePreviewHint">编辑已保存订阅后，可用当前表单值预览重命名结果；模板键：{show}/{year}/{season}/{episode}/{title}/{quality}/{ext}</span>
              </div>
              <div id="subRenamePreviewBox" class="small" style="margin-top:8px"></div>
            </div>
            <input id="ptmdb" type="hidden" value="">
          </div>
        </details>
      </div>
      <aside class="subsheet-aside" aria-label="订阅预览">
        <div class="sub-preview">
          <div class="sub-preview-top">
            <div class="sub-preview-poster" id="subPrevPoster" aria-hidden="true">订</div>
            <div class="sub-preview-id">
              <div class="sub-preview-kicker">订阅预览</div>
              <div class="sub-preview-name" id="subPrevName">未命名订阅</div>
              <div class="sub-preview-tags"><span class="sub-ptag" id="subPrevType">剧集</span><span class="sub-ptag accent" id="subPrevCat">待识别</span></div>
            </div>
          </div>
          <div class="sub-preview-rows">
            <div class="sub-prow"><span>清晰度</span><b id="subPrevQ">2160p / 4K 优先</b></div>
            <div class="sub-prow" id="subPrevSeasonRow"><span>季</span><b id="subPrevSeason">全部季</b></div>
            <div class="sub-prow"><span>检查间隔</span><b id="subPrevI">12 小时</b></div>
            <div class="sub-prow"><span>定时</span><b id="subPrevCron">跟随间隔</b></div>
          </div>
          <div class="sub-preview-note" id="subPrevNote" aria-live="polite">输入名称后自动识别分类，可随时修改</div>
        </div>
        <div class="subsheet-tip">添加后可在列表中预演或执行，不会立即写入文件。</div>
      </aside>
    </div>`, {center: true, bodyClass: 'subsheet-body', sub: '名称和关键词必填，规则可留空', footer: '<span class="small" id="addSubHint">添加后可在列表中预演或执行。</span><span class="grow"></span><button class="ghost" onclick="closeDrawer()">取消</button><button class="act" id="addBtn" onclick="addPan(this)">添加订阅</button>'});
  const pc = $('#pc'); if (pc) pc.innerHTML = pcOpts;
  const pi = $('#pi'); if (pi) pi.value = '12';
  const pq = $('#pq'); if (pq) pq.value = '2160p';
  const ps = $('#pseason'); if (ps) ps.value = '0';
  const pmt = $('#pmt'); if (pmt) {
    pmt.onchange = function () {
      syncSeasonField();
      // 类型改变后，若分类是上次自动识别的，清空并按新类型重识别。
      const pc = $('#pc');
      if (pc && pc.dataset.auto === '1') { pc.value = ''; delete pc.dataset.auto; autoPickCatFromForm(); }
      syncSubPreview();
    };
  }
  syncSeasonField();
  syncMtSeg();
  syncSubPreview();
  setTimeout(() => { const e = $('#pn'); if (e) e.focus(); }, 50);
}

function closeAddSub() { closeDrawer(); }

/* v2.26.0 R1：订阅命名预览（只读；不写回表单、不落库） */
async function subRenamePreview(btn) {
  if (!_EDITING) { toast('请先保存订阅后再预览', 'warn'); return; }
  const box = $('#subRenamePreviewBox');
  const params = new URLSearchParams();
  const pet = (($('#pet') && $('#pet').value) || '').trim();
  const rgx = (($('#prgx') && $('#prgx').value) || '').trim();
  const rp = (($('#prp') && $('#prp').value) || '').trim();
  // task-71 约定：始终传三个参数（显式空串=清空该规则），后端据此覆盖未保存值
  params.set('ep_template', pet);
  params.set('rename_regex', rgx);
  params.set('rename_repl', rp);
  const qs = params.toString();
  if (btn) setBusy(btn, true, '预览中…');
  if (box) box.innerHTML = '<div class="small">预览中…</div>';
  try {
    const r = await api('/api/pan/subscriptions/' + _EDITING + '/rename_preview' + (qs ? '?' + qs : ''), {timeout: 30000});
    if (!r || r.ok === false) {
      const _em = (r && (r.error || r.msg)) || '未知错误';
      toast('预览失败：' + _em, 'err');
      // 失败时也展示后端 msg（转义），不显示空表
      if (box) box.innerHTML = '<div class="small" style="color:var(--err)">' + esc(_em) + '</div>';
      return;
    }
    const plans = Array.isArray(r.plans) ? r.plans : [];
    if (!plans.length) {
      // plans 为空时展示后端 msg，不渲染空表
      if (box) box.innerHTML = '<div class="small">' + esc(r.msg || '没有可预览的重命名项。') + '</div>';
      return;
    }
    const shown = plans.slice(0, 50);
    const rows = shown.map(p => {
      const err = p.err || p.error || (p.ok === false ? '失败' : '');
      const season = (p.season == null || p.season === '') ? '' : ('S' + p.season);
      return `<tr><td>${esc(p.old || '')}</td><td>${esc(p.new || '')}</td><td>${esc(season)}</td><td>${err ? '<span style="color:var(--err)">' + esc(err) + '</span>' : ''}</td></tr>`;
    }).join('');
    if (box) box.innerHTML = `<div class="small" style="margin-bottom:6px">${esc(r.msg || ('预览 ' + plans.length + ' 项'))}</div>`
      + `<div class="table-wrap"><table class="table"><thead><tr><th>旧名</th><th>新名</th><th>季</th><th>失败原因</th></tr></thead><tbody>${rows}</tbody></table></div>`
      + (plans.length > 50 ? '<div class="small">仅显示前 50 条（共 ' + plans.length + ' 条）</div>' : '');
  } catch (e) {
    toast('预览失败：' + e.message, 'err');
    if (box) box.innerHTML = '';
  } finally { if (btn) setBusy(btn, false); }
}

async function addPan(btn) {
  if (_EDITING) { return saveEdit(btn); }
  const name = ($('#pn').value || '').trim(), keyword = ($('#pk').value || '').trim();
  if (!_subValidateRequired()) return;
  const cat = ($('#pc').value || '').trim();
  setBusy(btn, true, '添加中…');
  try {
    await api('/api/pan/subscriptions', {method: 'POST', body: JSON.stringify({
      name, keyword, category: cat, media_type: ($('#pmt') ? $('#pmt').value : 'tv') || 'tv', season: parseInt(($('#pseason') ? $('#pseason').value : '0') || '0', 10) || 0,
      quality: $('#pq').value || '2160p',
      interval_hours: int($('#pi').value) || 3, rename_regex: $('#prgx').value.trim(),
      rename_repl: $('#prp').value.trim(), ep_template: $('#pet').value.trim(), cron: $('#pcron').value.trim(),
      tmdb_id: int(($('#ptmdb') ? $('#ptmdb').value : '0')) || 0,
      episode_offset: int(($('#poff') ? $('#poff').value : '0')) || 0,
      season_map: ($('#psmap') ? $('#psmap').value.trim() : ''),
      release_override: ($('#prel') ? $('#prel').value.trim() : '')
    })});
    toast('已添加订阅：' + name, 'ok');
    closeDrawer();
    ['pn', 'pk', 'prgx', 'prp', 'pet', 'pcron', 'ptmdb', 'psmap', 'prel'].forEach(id => { const e = $('#' + id); if (e) e.value = ''; });
    loadSubs();
  } catch (e) { toast('添加失败：' + e.message, 'err'); }
  finally { setBusy(btn, false); }
}
/* 筛选 / 搜索变化后，把选择集裁到「当前可见」范围：隐藏项若仍留在 SUBSEL，
   批量停用/删除会作用到用户看不见的订阅。 */
function subPruneSel() {
  if (SUBSEL.size) {
    const vis = new Set(subVisibleList().map(x => int(x.id)));
    [...SUBSEL].forEach(id => { if (!vis.has(id)) SUBSEL.delete(id); });
  }
  _selBtnSync();
}
function setSubFilter(f, el) {
  SUBFILTER = f;
  $$('#subs .chips .chip').forEach(x => { const on = x === el; x.classList.toggle('on', on); x.setAttribute('aria-pressed', on ? 'true' : 'false'); });
  subPruneSel();
  renderSubs();
}
let _planOwner = '';
let _subSearchT = null;
function onSubSearch(v) {
  SUBQ = (v || '').trim();
  clearTimeout(_subSearchT);
  _subSearchT = setTimeout(() => { subPruneSel(); renderSubs(); }, 200);
}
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
  const rows = all.filter(x => x && !x.err && !x.filtered && (x.title || x.shareCode || x.info_hash));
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
    if (int(x.seeders)) tags.push('种 ' + int(x.seeders));
    const parts = (x.reasons || []).slice(0, 4).map(esc).join(' · ');
    const score = x.score == null ? '' : Number(x.score).toFixed(1);
    return `<div class="plan-rank-row">
      <div><b>#${i + 1}</b> ${esc(x.title || x.shareCode || x.info_hash || '')}</div>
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
  else if (p.via !== 'magnet') html += '<div class="notice warn">未匹配到 TMDB 信息，无法按标准季集判断</div>';
  if (p.seasons && p.seasons.length) html += planSeasons(p);
  else if (ok || p.noreuse || p.no_reuse || ((p.noreuse == null && p.no_reuse == null) && p.still_missing)) {
    const miss = p.still_missing || [], ex = p.existing || [];
    html += `<div class="plan-summary"><div class="plan-box">已有集数<b>${ex.length}</b></div><div class="plan-box">本次可补<b>${cov.length}</b></div><div class="plan-box miss">仍缺<b>${miss.length}</b></div></div>`;
    html += `<div class="small">已有：</div>${epChips(ex)}<div class="small">可补：</div>${epChips(cov)}<div class="small">仍缺：</div>${epChips(miss, 'miss')}`;
  }
  if (p.via === 'magnet') html += `<div class="notice" style="margin-top:10px">来源：教父磁力（本机 qBittorrent → 转移目录 → CD2 → 123）</div>`;
  if (Array.isArray(p.magnet) && p.magnet.length) html += `<div class="small" style="margin-top:6px">磁力候选 ${p.magnet.length} 条</div>`;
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
function editRule(id) {
  const x = SUBS.find(s => int(s.id) === int(id));
  if (!x) return;
  const html = `<div class="form-grid" style="grid-template-columns:1fr 1fr">
    <label class="field"><span>名称</span><input id="er_name" value="${attr(x.name)}"></label>
    <label class="field"><span>关键词</span><input id="er_kw" value="${attr(x.keyword)}"></label>
    <label class="field"><span>分类</span><select id="er_cat">${(() => { const c0 = LEGACY_CATS[x.category] || x.category || ''; const opts = CATS.map(c => `<option value="${attr(c)}" ${c === c0 ? 'selected' : ''}>${esc(c)}</option>`).join(''); return CATS.includes(c0) ? opts : opts + `<option value="${attr(c0)}" selected>${esc(c0)}</option>`; })()}</select></label>
    <label class="field"><span>清晰度</span><select id="er_q"><option value="2160p" ${(x.quality || '2160p') === '2160p' ? 'selected' : ''}>2160p / 4K 优先</option><option value="1080p" ${x.quality === '1080p' ? 'selected' : ''}>1080p 优先</option><option value="auto" ${x.quality === 'auto' ? 'selected' : ''}>自动</option></select></label>
    <label class="field"><span>间隔（小时）</span><input id="er_iv" type="number" value="${int(x.interval_hours) || 3}"></label>
    ${subType(x) === 'movie' ? '' : `<label class="field"><span>第几季（0=全部季）</span><input id="er_season" type="number" min="0" value="${int(x.season) || 0}"></label>`}
    <label class="field span2"><span>cron（可选）</span><input id="er_cron" value="${attr(x.cron || '')}"></label>
    <label class="field"><span>重命名正则</span><input id="er_rgx" value="${attr(x.rename_regex || '')}"></label>
    <label class="field"><span>替换模板</span><input id="er_rp" value="${attr(x.rename_repl || '')}"></label>
    <label class="field span2"><span>剧集命名模板</span><input id="er_ep" value="${attr(x.ep_template || '')}"></label>
    <label class="field"><span>集号偏移（可选）</span><input id="er_off" type="number" step="1" value="${int(x.episode_offset) || 0}" placeholder="如 -170；默认自动换算"></label>
    <label class="field span2"><span>季集数覆盖（可选）</span><input id="er_smap" value="${attr(x.season_map || '')}" placeholder="如 1:28,2:10 或 JSON 对象；优先于 TMDB 季结构"></label>
  </div><div class="small" style="margin-top:10px">留空表示使用默认规则；修改后下次预演生效。媒体库改名与人工复核里的集号纠正会自动记住并复用。</div>`;
  openDrawer('编辑规则 · ' + (x.name || id), html, {footer: `<button class="ghost" data-close="1">取消</button><button class="act" id="ruleSave">保存</button>`});
  const _rsBtn = $('#ruleSave');
  if (!_rsBtn) return;
  _rsBtn.onclick = async e => {
    setBusy(e.target, true, '保存中…');
    try {
      await api('/api/pan/subscriptions/' + id, {method: 'POST', body: JSON.stringify({
        name: $('#er_name').value.trim(), keyword: $('#er_kw').value.trim(), category: $('#er_cat').value,
        quality: $('#er_q').value || '2160p',
        interval_hours: int($('#er_iv').value) || 3, cron: $('#er_cron').value.trim(),
        season: ($('#er_season') ? (int($('#er_season').value) || 0) : int(x.season) || 0),
        rename_regex: $('#er_rgx').value.trim(), rename_repl: $('#er_rp').value.trim(), ep_template: $('#er_ep').value.trim(),
        episode_offset: int($('#er_off').value) || 0,
        season_map: ($('#er_smap') ? $('#er_smap').value.trim() : '')
      })});
      toast('规则已保存', 'ok'); closeDrawer(); loadSubs();
    } catch (err) { toast('保存失败：' + err.message, 'err'); setBusy(e.target, false); }
  };
}
async function panDel(id, name) {
  if (!(await confirmDialog('删除订阅「' + (name || '#' + id) + '」？\n只删除订阅配置，不会删除已转存的文件。', {confirmText:'删除', danger:true}))) return;
  const snap = Object.assign({}, SUBS.find(s => int(s.id) === int(id)) || SUBARCH.find(s => int(s.id) === int(id)) || {});
  try { await api('/api/pan/subscriptions/' + id, {method: 'DELETE'}); toast('已删除', 'ok'); if (snap.id) offerUndo([snap], '已删除「' + (name || '#' + id) + '」'); loadSubs(); }
  catch (e) { toast('删除失败：' + e.message, 'err'); }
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

/* ==== 多选 / 排序 / 批量 / 实时进度（体验增强） ==== */
function toggleSubSel(id, on) { if (on) SUBSEL.add(int(id)); else SUBSEL.delete(int(id)); _selBtnSync(); }
function _selBtnSync() {
  const btn = document.getElementById('selModeBtn');
  if (btn) {
    btn.textContent = SELMODE ? ('退出选择' + (SUBSEL.size ? ' (' + SUBSEL.size + ')' : '')) : '选择';
    btn.classList.toggle('on', SELMODE);
  }
  const bar = document.getElementById('subBulkbar');
  if (bar) {
    const show = SELMODE || SUBSEL.size > 0;
    bar.classList.toggle('hidden', !show);
    const cntEl = document.getElementById('subBulkCount');
    if (cntEl) cntEl.textContent = SUBSEL.size ? ('已选 ' + SUBSEL.size + ' 项') : '未选择订阅';
  }
  // 「全选」勾选态跟随实际选择：批量操作 / 筛选裁剪后不会停在旧状态
  const all = document.getElementById('subSelAll');
  if (all) {
    const list = subVisibleList();
    all.checked = list.length > 0 && list.every(x => SUBSEL.has(int(x.id)));
  }
}
function setSelMode(on) {
  SELMODE = !!on;
  document.body.classList.toggle('subsel-mode', SELMODE);
  if (!SELMODE) SUBSEL.clear();
  _selBtnSync();
  try { renderSubs(); } catch (e) {}
}
function toggleSelMode() { setSelMode(!SELMODE); }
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
function selectAllSubs(on) {
  const list = subVisibleList();
  if (on) setSelMode(true);
  list.forEach(x => { if (on) SUBSEL.add(int(x.id)); else SUBSEL.delete(int(x.id)); });
  if (!on && SUBSEL.size === 0) setSelMode(false);
  _selBtnSync();
  renderSubs();
}
function subSortChange(v) { SUBSORT = v; renderSubs(); }
function pgLabel(pg) {
  if (!pg) return '';
  const ph = pg.phase || '';
  const mp = { plan: '聚合候选中', move: '转存中', done: '完成', fail: '失败', error: '异常', skip: '跳过' };
  let t = mp[ph] || '执行中';
  if (ph === 'move' && pg.total) t = '转存中 ' + int(pg.moved) + '/' + int(pg.total);
  if (pg.msg) t += ' · ' + clip(pg.msg, 40);
  return t;
}
let SUBPROG_RUNNING = new Set();
function _applyProg(prog, allowRender) {
  SUBPROG = prog || {};
  const nowRun = new Set(Object.keys(SUBPROG).filter(k => SUBPROG[k] && SUBPROG[k].running));
  /* M-06：检测 running true→false 的订阅，回写 last_status 并触发一次订阅重载，避免卡片永久显示运行中 */
  const _prev = SUBPROG_RUNNING;
  const _ended = [];
  _prev.forEach(k => { if (!nowRun.has(k)) _ended.push(k); });
  let changed = nowRun.size !== SUBPROG_RUNNING.size;
  if (!changed) { for (const k of nowRun) { if (!SUBPROG_RUNNING.has(k)) { changed = true; break; } } }
  SUBPROG_RUNNING = nowRun;
  if (_ended.length) {
    _ended.forEach(k => { const x = SUBS.find(s => int(s.id) === int(k)); if (x && normStatus(x.last_status) === 'running') x.last_status = ''; });
    if (typeof _currentPage === 'undefined' || _currentPage === 'subs') {
      clearTimeout(window.__m06T);
      window.__m06T = setTimeout(function () { try { loadSubs(true); } catch (e) {} }, 500);
    }
  }
  // P3-52：非订阅页不再每 1.5s 遍历 268 张卡片（运行态仍在上方更新，回页后首次渲染即校正）
  if (typeof _currentPage !== 'undefined' && _currentPage !== 'subs') return;
  if (changed && allowRender) {
    renderSubs();
    return;
  }
  document.querySelectorAll('#subcards .subcard[data-id]').forEach(card => {
    const pg = SUBPROG[card.dataset.id];
    const el = card.querySelector('.mlive');
    if (el && pg && pg.running) el.innerHTML = '<span class="mlive-dot"></span>' + esc(pgLabel(pg));
  });
}
function loadSubProgress() {
  /* Phase B：优先读运行态中枢快照 window.__RUNTIME.progress；无快照按空处理，不再单独轮询 /api/pan/progress。 */
  const rt = (typeof window !== 'undefined') ? window.__RUNTIME : null;
  _applyProg((rt && rt.progress) || {}, true);
}
document.addEventListener('subhub:runtime', function (e) {
  const snap = (e && e.detail) || ((typeof window !== 'undefined') ? window.__RUNTIME : null) || {};
  _applyProg(snap.progress || {}, true);
});
async function subBatch(path, enabled, btn, label) {
  const ids = [...SUBSEL];
  if (!ids.length) { toast('请先选择订阅', 'err'); return; }
  setBusy(btn, true, '处理中…');
  try {
    const body = path === 'delete' ? { ids } : { ids, enabled };
    const r = await api('/api/pan/subscriptions/batch/' + path, {method: 'POST', body: JSON.stringify(body)});
    if (r && r.ok === false) { toast('操作失败：' + (r.error || '未知错误'), 'err'); return r; }
    toast(label + ' ' + (r.updated != null ? r.updated : (r.deleted || 0)) + ' 个', 'ok');
    SUBSEL.clear(); _selBtnSync(); loadSubs();
    return r;
  } catch (e) { toast('操作失败：' + e.message, 'err'); return null; }
  finally { setBusy(btn, false); }
}
async function batchEnable(btn) { await subBatch('enable', 1, btn, '已启用'); }
async function batchDisable(btn) { await subBatch('enable', 0, btn, '已停用'); }
async function batchDelete(btn) {
  if (!SUBSEL.size) { toast('请先选择订阅', 'err'); return; }
  if (!(await confirmDialog('删除选中的 ' + SUBSEL.size + ' 个订阅？只删配置，不删已转存文件。', {confirmText: '删除', danger: true}))) return;
  // P2-14：snaps 需覆盖「已归档」列表（SUBARCH），否则归档项批量删除后无撤销数据
  const snaps = SUBS.filter(x => SUBSEL.has(int(x.id))).map(x => Object.assign({}, x));
  const snapsArch = SUBARCH.filter(x => SUBSEL.has(int(x.id)) && !snaps.some(s => int(s.id) === int(x.id)))
    .map(x => Object.assign({}, x));
  const _allSnaps = snaps.concat(snapsArch);
  const _r = await subBatch('delete', 0, btn, '已删除');
  // E-4：仅在后端确认全部删除成功时提供撤销；响应只给删除计数（事务式），
  // 若 deleted 少于选中数说明部分 id 本不存在，此时不整体撤销以避免把未删项重建为重复。
  if (_r && _r.ok !== false && _allSnaps.length && Number(_r.deleted || 0) >= _allSnaps.length) {
    offerUndo(_allSnaps, '已删除 ' + _allSnaps.length + ' 个订阅');
  }
}

/* ── v2.14.0 体验增强：订阅详情 / 完整编辑 / 导入导出 / cron 预览 ── */
let _EDITING = 0;

const LEGACY_CATS = {'电影': '外语电影', '电影/华语电影': '华语电影', '电影/外语电影': '外语电影', '电影/动画电影': '动画电影'};

function setCatSelect(sel, raw) {
  const pc = $(sel); if (!pc) return;
  let v = (raw == null ? '' : String(raw)).trim();
  if (LEGACY_CATS[v]) v = LEGACY_CATS[v];
  if (v && !CATS.includes(v)) {
    const o = document.createElement('option');
    o.value = v; o.textContent = v + '（历史分类）';
    pc.appendChild(o);
  }
  pc.value = v || '';
}

function editSub(id) {
  /* 归档项只存在于 SUBARCH：详情抽屉的「编辑」也要能改规则，不必先恢复订阅 */
  const x = SUBS.find(s => int(s.id) === int(id)) || SUBARCH.find(s => int(s.id) === int(id)) || null;
  if (!x) { toast('未找到订阅', 'err'); return; }
  openAddSub();
  _EDITING = int(id);
  const _rph = $('#subRenamePreviewHint'); if (_rph) _rph.textContent = '使用当前表单值预览（不保存）';
  const T = $('#drawerTitle'); if (T) T.textContent = '编辑订阅 · ' + (x.name || '');
  const ab = $('#addBtn'); if (ab) ab.textContent = '保存修改';
  const hint = $('#addSubHint'); if (hint) hint.textContent = '修改后保存即可生效（不改变归档 / 停用状态）。';
  const set = (sel, v) => { const e = $(sel); if (e) e.value = (v == null ? '' : v); };
  set('#pn', x.name); set('#pk', x.keyword); set('#pmt', x.media_type || 'tv'); setCatSelect('#pc', x.category);
  set('#pq', x.quality || '2160p'); set('#pseason', int(x.season) || 0); set('#pi', (x.interval_hours == null ? 3 : int(x.interval_hours)));
  set('#pcron', x.cron || ''); set('#prgx', x.rename_regex || ''); set('#prp', x.rename_repl || ''); set('#pet', x.ep_template || '');
  set('#ptmdb', int(x.tmdb_id) || 0);
  set('#poff', int(x.episode_offset) || 0);
  set('#psmap', x.season_map || '');
  set('#prel', (x.release && x.release.override) || '');
  syncSeasonField(); cronPreview('pcron', 'pcronPrev');
  syncMtSeg(); syncSubPreview();
}

async function saveEdit(btn) {
  const id = _EDITING; if (!id) return;
  const name = ($('#pn').value || '').trim(), keyword = ($('#pk').value || '').trim();
  if (!_subValidateRequired()) return;
  const cat = ($('#pc').value || '').trim();
  setBusy(btn, true, '保存中…');
  try {
    await api('/api/pan/subscriptions/' + id, {method: 'POST', body: JSON.stringify({
      name, keyword, category: cat, media_type: ($('#pmt') ? $('#pmt').value : 'tv') || 'tv',
      season: parseInt(($('#pseason') ? $('#pseason').value : '0') || '0', 10) || 0,
      quality: $('#pq').value || '2160p', interval_hours: (isNaN(parseInt($('#pi').value, 10)) ? 3 : parseInt($('#pi').value, 10)),
      cron: $('#pcron').value.trim(), rename_regex: $('#prgx').value.trim(), rename_repl: $('#prp').value.trim(),
      ep_template: $('#pet').value.trim(), tmdb_id: int($('#ptmdb').value) || 0,
      episode_offset: int(($('#poff') ? $('#poff').value : '0')) || 0,
      season_map: ($('#psmap') ? $('#psmap').value.trim() : ''),
      release_override: ($('#prel') ? $('#prel').value.trim() : '')
    })});
    toast('已保存', 'ok'); _EDITING = 0; closeAddSub(); loadSubs();
  } catch (e) { toast('保存失败：' + e.message, 'err'); setBusy(btn, false); }
}

/* M-22：订阅详情「计算中」自动轮询刷新（无需手动点重新加载） */
let _DETAIL_TIMER = null, _DETAIL_ID = null;
function detailStopPoll() { if (_DETAIL_TIMER) { clearTimeout(_DETAIL_TIMER); _DETAIL_TIMER = null; } }
function detailAutoRefresh(id, _n) {
  detailStopPoll();
  _DETAIL_ID = id;
  const n = (typeof _n === 'number' ? _n : 0);
  // D5-P2：限制最大自动刷新次数（20 次 ≈ 1 分钟），避免后端长期 computing 时无限轮询。
  if (n >= 20) return;
  _DETAIL_TIMER = setTimeout(async () => {
    const mark = document.querySelector('#drawerMask [data-detail-id]');
    if (!mark || mark.getAttribute('data-detail-id') !== String(id)) { detailStopPoll(); return; }
    try {
      const r = await api('/api/pan/subscriptions/' + id + '/detail', {timeout: 15000});
      if (r && r.ok && !r.computing) { detailSub(id); return; }
    } catch (e) {}
    if (_DETAIL_ID === id) detailAutoRefresh(id, n + 1);
  }, 3000);
}
async function detailSub(id) {
  detailStopPoll();
  try {
    const r = await api('/api/pan/subscriptions/' + id + '/detail', {timeout: 15000});
    if (!r || !r.ok) { toast('加载详情失败', 'err'); return; }
    const x = r.sub || {}, c = r.completion || {}, jobs = r.jobs || [];
    const rel = r.release || x.release || null;
    if (r.computing) {
      openDrawer('订阅详情 · ' + (x.name || ('#' + id)),
        '<div class="empty" data-detail-id="' + id + '">正在统计集数（后台计算中，稍后自动刷新）…</div>',
        {footer: `<button class="ghost" data-close="1">关闭</button><button class="act" onclick="detailSub(${id})">立即刷新</button>`});
      detailAutoRefresh(id);
      return;
    }
    const total = int(c.expected) || int(c.tmdb_total) || 0, ex = int(c.existing), miss = int(c.missing), extra = int(c.extra);
    const pct = total ? Math.min(100, Math.round(ex * 100 / total)) : 0;
    const poster = x.poster ? `<img src="${attr(x.poster)}" alt="">` : `${esc((x.name || '?').slice(0, 1))}`;
    let relRows = '';
    if (subType(x) === 'movie' && rel) {
      const rd = [];
      if (rel.release_date) {
        rd.push(esc(rel.release_label || '发行') + ' ' + esc(rel.release_date)
          + (rel.release_region ? '（' + esc(rel.release_region) + '）' : ''));
      } else if (rel.error) {
        rd.push(esc(rel.error));
      } else {
        rd.push('发行日期未知');
      }
      if (rel.override && rel.release_label !== '手动覆盖') rd.push('手动覆盖');
      if (rel.in_library) rd.push('已入库');
      const stLabel = rel.state === 'pending' ? '待上映'
        : (rel.state === 'window' ? '窗口期'
          : (rel.state === 'released' ? '已发行' : '未知'));
      let winTxt = stLabel;
      if (rel.state === 'pending' && rel.release_at) winTxt += ' · 休眠至 ' + esc(rel.release_at);
      else if (rel.state === 'window' && rel.window_end_at) winTxt += ' · 窗口至 ' + esc(rel.window_end_at);
      else if (rel.state === 'released' && rel.window_end_at) winTxt += ' · 结束于 ' + esc(rel.window_end_at);
      relRows = `<span class="k">上映</span><span>${rd.join(' · ')}</span>
        <span class="k">发行窗口</span><span>${winTxt}</span>`;
    }
    let html = `<div class="detail-head"><div class="detail-poster">${poster}</div><div style="min-width:0;flex:1">
      <div style="font-size:16px;font-weight:800">${esc(x.name || '未命名')}</div>
      <div class="detail-meta" style="margin-top:8px">
        <span class="k">关键词</span><span>${esc(x.keyword || '—')}</span>
        <span class="k">分类</span><span>${esc(x.category || '未分类')} · ${esc(subQuality(x))}</span>
        <span class="k">类型</span><span>${subTypeTag(x)}${subSeasonTag(x)}</span>
        <span class="k">计划</span><span>${esc(subPlanText(x))}</span>
        <span class="k">上次运行</span><span>${esc(fmtTime(x.last_run) || '—')}</span>
        <span class="k">下次</span><span>${esc(subNext(x))}</span>
        <span class="k">TMDB</span><span>${int(x.tmdb_id) ? ('#' + int(x.tmdb_id)) : '未绑定'}</span>
        ${relRows}
      </div></div></div>`;
    html += `<div class="detail-stats"><div class="ds"><b>${ex}</b><span>已有</span></div><div class="ds"><b>${miss}</b><span>缺集</span></div><div class="ds"><b>${total || '—'}</b><span>总集数</span></div><div class="ds"><b>${extra}</b><span>多余</span></div></div>`;
    if (total) html += `<div class="small">完成度 ${pct}%</div><div class="mpbar" style="margin-top:6px"><i style="width:${pct}%"></i></div>`;
    html += `<div class="small" style="margin-top:14px;font-weight:600">最近运行</div>`;
    // P3-43：状态用与任务页一致的中文徽标，不再直接显示 done/fail 等英文码
    if (jobs.length) html += '<div class="detail-jobs">' + jobs.map(j => `<div class="detail-job"><span class="jt">${esc(fmtTime(j.ts) || '')}</span><span>${badge(j.status)} · ${esc(clip(j.message || '', 120))}</span></div>`).join('') + '</div>';
    else html += '<div class="empty">暂无运行记录</div>';
    const _running = ['running', 'stopping'].includes(String(x.last_status));
    openDrawer('订阅详情 · ' + (x.name || ('#' + id)), html, {sub: '只读概览', footer: `<button class="ghost" data-close="1">关闭</button>${_running ? `<button class="ghost" onclick="stopSub(${id},this)">停止</button>` : ''}<button class="ghost" onclick="closeDrawer();editSub(${id})">编辑</button><button class="ghost" onclick="closeDrawer();runSub(${id},null)">执行</button>${miss > 0 ? `<button class="act" onclick="closeDrawer();panPlan(${id},null)">补缺 ${miss}</button>` : ''}`});
  } catch (e) { toast('详情加载失败：' + e.message, 'err'); }
}

async function exportSubs() {
  try {
    const r = await api('/api/pan/subscriptions/export', {timeout: 20000});
    const data = JSON.stringify(r.items || [], null, 2);
    const blob = new Blob([data], {type: 'application/json'});
    const a = document.createElement('a'); a.href = URL.createObjectURL(blob);
    a.download = 'subhub-subs-' + new Date().toISOString().slice(0, 10) + '.json';
    document.body.appendChild(a); a.click(); a.remove(); URL.revokeObjectURL(a.href);
    toast('已导出 ' + (r.count || 0) + ' 条订阅', 'ok');
  } catch (e) { toast('导出失败：' + e.message, 'err'); }
}
function importSubs(btn) { const f = $('#subImportFile'); if (f) f.click(); }
async function importSubsFile(inp) {
  const file = inp.files && inp.files[0]; if (!file) return;
  try {
    // P2-16：超大文件直接读入内存会卡死页面，导入属批量写操作，需二次确认。
    if (file.size > 5 * 1024 * 1024) { toast('文件过大（>' + (5) + 'MB），请拆分后导入', 'err'); return; }
    const txt = await file.text();
    let items = []; try { const j = JSON.parse(txt); items = Array.isArray(j) ? j : (j.items || []); } catch (e) { toast('JSON 解析失败', 'err'); return; }
    if (!items.length) { toast('文件内无订阅项', 'err'); return; }
    if (!(await confirmDialog('导入 ' + items.length + ' 条订阅？将写入订阅列表。', {confirmText: '导入'}))) return;
    const r = await api('/api/pan/subscriptions/import', {method: 'POST', body: JSON.stringify({items})});
    toast(`已导入 ${r.created || 0} 条${(r.errors && r.errors.length) ? '，' + r.errors.length + ' 条失败' : ''}`, (r.errors && r.errors.length) ? 'warn' : 'ok');
    loadSubs();
  } catch (e) { toast('导入失败：' + e.message, 'err'); }
  finally { inp.value = ''; }
}

let _cronT = null;
function cronPreview(inputId, prevId) {
  const el = $('#' + inputId), pv = $('#' + prevId); if (!el || !pv) return;
  const v = el.value.trim();
  if (_cronT) clearTimeout(_cronT);
  if (!v) { pv.innerHTML = ''; return; }
  _cronT = setTimeout(async () => {
    try {
      const r = await api('/api/cron/preview', {method: 'POST', body: JSON.stringify({cron: v, count: 5})});
      if (!r.valid) { pv.innerHTML = '<span class="warn">cron 语法无效（5 段：分 时 日 月 周）</span>'; return; }
      const runs = r.runs || [];
      // M-20：无匹配时间时展示后端 note 兜底，避免空白
      if (!runs.length) { pv.innerHTML = '<span class="small">' + esc(r.note || '该表达式近期无匹配时间') + '</span>'; return; }
      pv.innerHTML = '未来运行：<b>' + runs.map(esc).join('</b> · <b>') + '</b>';
    } catch (e) { pv.innerHTML = ''; }
  }, 300);
}
function setCron(inputId, btn, val) { const el = $('#' + inputId); if (el) { el.value = val; cronPreview(inputId, 'pcronPrev'); if (typeof syncSubPreview === 'function') syncSubPreview(); } }

/* ── v2.17.0 UX：收藏置顶 / 分类折叠 / 删除撤销 ── */
function saveFav() { try { localStorage.setItem('subhub.favs', JSON.stringify([...FAV])); } catch (e) {} }
function toggleFav(id) { id = int(id); if (FAV.has(id)) FAV.delete(id); else FAV.add(id); saveFav(); renderSubs(); }
function toggleCat(c) { if (COLLAPSE.has(c)) COLLAPSE.delete(c); else COLLAPSE.add(c); try { localStorage.setItem('subhub.collapseCats', JSON.stringify([...COLLAPSE])); } catch (e) {} renderSubs(); }
function toggleCatGroup(btn) {
  SUBCATGROUP = !SUBCATGROUP; try { localStorage.setItem('subhub.catgroup', SUBCATGROUP ? '1' : '0'); } catch (e) {}
  const b = btn || $('#subCatGroupBtn');
  if (b) { b.classList.toggle('on', SUBCATGROUP); b.setAttribute('aria-pressed', SUBCATGROUP ? 'true' : 'false'); }
  renderSubs();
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
    ? `<button class="btn-mini" onclick="detailSub(${x.id})">详情</button><button class="btn-mini" onclick="archiveSub(${x.id},0,1)">恢复</button><button class="btn-mini" onclick="event.stopPropagation();subMenu(event,${x.id})" aria-label="更多操作">⋮</button>`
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
let _UNDO_DATA = null, _UNDO_T = null;
function offerUndo(subs, label) {
  const bar = $('#undoBar'); if (!bar) return;
  _UNDO_DATA = subs;
  bar.innerHTML = '<span>' + esc(label) + '</span> <button class="btn-mini" onclick="doUndo()">撤销</button>';
  bar.classList.remove('hidden');
  clearTimeout(_UNDO_T); _UNDO_T = setTimeout(function () { bar.classList.add('hidden'); _UNDO_DATA = null; }, 6000);
}
function undoPayload(s) { return { name: s.name, keyword: s.keyword, category: s.category, media_type: s.media_type, interval_hours: s.interval_hours, rename_regex: s.rename_regex, rename_repl: s.rename_repl, ep_template: s.ep_template, cron: s.cron, quality: s.quality, max_episodes_per_run: s.max_episodes_per_run, season: s.season, tmdb_id: s.tmdb_id, episode_offset: s.episode_offset, season_map: s.season_map, release_override: s.release_override || (s.release && s.release.override) || '', archived: s.archived, enabled: s.enabled }; }
async function doUndo() {
  const subs = _UNDO_DATA; if (!subs || !subs.length) return;
  const bar = $('#undoBar'); if (bar) bar.classList.add('hidden'); _UNDO_DATA = null; clearTimeout(_UNDO_T);
  let ok = 0, fail = 0;
  for (const s of subs) { try { await api('/api/pan/subscriptions', { method: 'POST', body: JSON.stringify(undoPayload(s)) }); ok++; } catch (e) { fail++; } }
  toast('已恢复 ' + ok + ' 个订阅' + (fail ? ('，' + fail + ' 个失败') : ''), ok ? 'ok' : 'err'); loadSubs();
}

function setSubDensity(d) {
  SUBDENS = d === 'compact' ? 'compact' : 'std';
  try { localStorage.setItem('subhub.density', SUBDENS); } catch (e) {}
  const cards = $('#subcards');
  if (cards) cards.classList.toggle('dense', SUBDENS === 'compact');
  const bS = $('#subDenStd'), bC = $('#subDenCmp');
  if (bS) bS.classList.toggle('on', SUBDENS === 'std');
  if (bC) bC.classList.toggle('on', SUBDENS === 'compact');
}

/* v2.19.12 「更多」菜单：点外部/点菜单项后自动收起 */
document.addEventListener('click', function (e) {
  document.querySelectorAll('.sub-toolbar .more-wrap[open]').forEach(function (d) {
    if (!d.contains(e.target)) d.removeAttribute('open');
  });
  var b = e.target.closest && e.target.closest('.sub-toolbar .more-menu button');
  if (b) { var w = b.closest('.more-wrap'); if (w) w.removeAttribute('open'); }
});

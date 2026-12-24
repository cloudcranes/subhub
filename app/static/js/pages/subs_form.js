/* subs_form.js — 订阅页表单与详情：必填校验、命名预览、详情抽屉、完整编辑、导出、cron 预览（依赖 subs.js） */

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
function catTouched() {
  clearTimeout(ADD_CAT_T);
  ADD_CAT_REQ++;
  _subFieldError('pc', '');
  const pc = $('#pc'); if (pc) delete pc.dataset.auto;
  const h = $('#pcHint'); if (h) { h.hidden = true; h.textContent = ''; }
  syncSubPreview();
}

/* 订阅表单：类型分段控件与右侧实时预览（不写库，仅反映当前输入）。 */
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

function openSubEditForm() {
  _EDITING = 0;
  ADD_CAT_REQ++;
  clearTimeout(ADD_CAT_T);
  const pcOpts = '<option value="">请选择分类</option>' + CATS.map(c => `<option value="${attr(c)}">${esc(c)}</option>`).join('');
  openDrawer('编辑转存设置', `
    <div class="subsheet">
      <div class="subsheet-main">
        <div class="subsheet-sec">
          <div class="subsheet-sec-head"><b>转存设置</b><span>名称 / 类型 / 季由 MoviePilot 管理；关键词用于搜索 123 资源，分类决定入库目录</span></div>
          <div class="form-grid subgrid-2">
            <label class="field"><span>名称（MoviePilot）</span><input id="pn" readonly aria-describedby="pnErr" placeholder="由 MoviePilot 同步"><span class="field-err" id="pnErr" role="alert" hidden></span></label>
            <label class="field"><span>搜索关键词</span><input id="pk" aria-describedby="pkErr" placeholder="剧名 / 关键词（建议不带年份）" oninput="_subFieldError('pk','');syncSubPreview()"><span class="field-err" id="pkErr" role="alert" hidden></span></label>
            <div class="field">
              <span>类型（MoviePilot）</span>
              <div class="seg" id="subMtSeg" role="group" aria-label="订阅类型" style="display:none">
                <button type="button" class="seg-btn on" data-mt="tv" aria-pressed="true" disabled>剧集</button>
                <button type="button" class="seg-btn" data-mt="movie" aria-pressed="false" disabled>电影</button>
              </div>
              <div id="subMtInfo" class="small">剧集</div>
              <select id="pmt" style="display:none" tabindex="-1" aria-hidden="true"><option value="tv" selected>剧集</option><option value="movie">电影</option></select>
            </div>
            <label class="field"><span>分类<em class="auto-badge" id="pcAutoBadge" hidden>自动</em></span><select id="pc" required aria-required="true" aria-label="分类" aria-describedby="pcErr pcHint" onchange="catTouched()"></select><span class="field-err" id="pcErr" role="alert" hidden></span><span class="small" id="pcHint" hidden></span></label>
          </div>
        </div>
        <div class="subsheet-sec">
          <div class="subsheet-sec-head"><b>入库与调度</b><span>清晰度与抓取频率，保存后可随时调整</span></div>
          <div class="form-grid subgrid-3">
            <label class="field"><span>清晰度</span><select id="pq" onchange="syncSubPreview()"><option value="2160p" selected>2160p / 4K 优先</option><option value="1080p">1080p 优先</option><option value="auto">自动</option></select></label>
            <label class="field" id="pseasonField"><span>第几季（MoviePilot）</span><input id="pseason" type="number" value="0" min="0" disabled></label>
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
        <div class="subsheet-tip">仅修改网盘转存设置，不会立即写入文件；订阅本身请在 MoviePilot 中管理。</div>
      </aside>
    </div>`, {center: true, bodyClass: 'subsheet-body', sub: '名称/类型/季/状态来自 MoviePilot，其余转存规则可调整', footer: '<span class="small" id="addSubHint">保存后仅更新网盘转存设置。</span><span class="grow"></span><button class="ghost" onclick="closeDrawer()">取消</button><button class="act" id="addBtn" onclick="saveEdit(this)">保存修改</button>'});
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
  setTimeout(() => { const e = $('#pk'); if (e) e.focus(); }, 50);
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
  /* 归档项只存在于 SUBARCH：详情抽屉的「编辑」也要能改转存设置 */
  const x = SUBS.find(s => int(s.id) === int(id)) || SUBARCH.find(s => int(s.id) === int(id)) || null;
  if (!x) { toast('未找到订阅', 'err'); return; }
  openSubEditForm();
  _EDITING = int(id);
  const _rph = $('#subRenamePreviewHint'); if (_rph) _rph.textContent = '使用当前表单值预览（不保存）';
  const T = $('#drawerTitle'); if (T) T.textContent = '编辑转存设置 · ' + (x.name || '');
  const ab = $('#addBtn'); if (ab) ab.textContent = '保存修改';
  const hint = $('#addSubHint'); if (hint) hint.textContent = '仅保存网盘转存设置；名称 / 类型 / 季 / 状态由 MoviePilot 管理。';
  const set = (sel, v) => { const e = $(sel); if (e) e.value = (v == null ? '' : v); };
  set('#pn', x.name); set('#pk', x.keyword); set('#pmt', x.media_type || 'tv'); setCatSelect('#pc', x.category);
  set('#pq', x.quality || '2160p'); set('#pseason', int(x.season) || 0); set('#pi', (x.interval_hours == null ? 3 : int(x.interval_hours)));
  set('#pcron', x.cron || ''); set('#prgx', x.rename_regex || ''); set('#prp', x.rename_repl || ''); set('#pet', x.ep_template || '');
  set('#ptmdb', int(x.tmdb_id) || 0);
  set('#poff', int(x.episode_offset) || 0);
  set('#psmap', x.season_map || '');
  set('#prel', (x.release && x.release.override) || '');
  const _pn = $('#pn'); if (_pn) _pn.readOnly = true;
  const _pmt = $('#pmt'); if (_pmt) _pmt.disabled = true;
  const _pse = $('#pseason'); if (_pse) _pse.disabled = true;
  const _mti = $('#subMtInfo');
  if (_mti) _mti.textContent = subType(x) === 'movie' ? '电影' : ('剧集' + ((int(x.season) || 0) > 0 ? (' · 第 ' + int(x.season) + ' 季') : ' · 全部季'));
  syncSeasonField(); cronPreview('pcron', 'pcronPrev');
  syncMtSeg(); syncSubPreview();
}

async function saveEdit(btn) {
  const id = _EDITING; if (!id) return;
  const keyword = ($('#pk').value || '').trim();
  const cat = ($('#pc').value || '').trim();
  if (!_subValidateRequired()) return;
  setBusy(btn, true, '保存中…');
  try {
    await api('/api/pan/subscriptions/' + id, {method: 'POST', body: JSON.stringify({
      keyword, category: cat,
      quality: $('#pq').value || '2160p', interval_hours: (isNaN(parseInt($('#pi').value, 10)) ? 3 : parseInt($('#pi').value, 10)),
      cron: $('#pcron').value.trim(), rename_regex: $('#prgx').value.trim(), rename_repl: $('#prp').value.trim(),
      ep_template: $('#pet').value.trim(),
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

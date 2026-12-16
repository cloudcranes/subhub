/* settings.js — 用户友好的设置页：常用项在前，工程参数折叠 */
const SET_META = {
  PAN123_USER:     {label:'123 云盘账号', desc:'手机号或登录账号，用于直连 123 转存', ph:'手机号 / 账号'},
  PAN123_PASS:     {label:'123 云盘密码', desc:'仅保存在本机 .env，不会上传', type:'password'},
  CLOUDSAVER_USER: {label:'CloudSaver 登录账号', desc:'CloudSaver 自身的登录账号，仅用于搜索接口（不是 123 账号）', ph:'账号'},
  CLOUDSAVER_PASS: {label:'CloudSaver 登录密码', desc:'CloudSaver 自身登录密码，仅保存在本机 .env', type:'password'},
  JIAOFU_USER:     {label:'教父资源站账号', desc:'用于搜索站内 123 网盘资源；仅保存在本机 .env', ph:'账号'},
  JIAOFU_PASS:     {label:'教父资源站密码', desc:'仅保存在本机 .env，不会上传', type:'password'},
  PAN_PREF:        {label:'清晰度偏好', desc:'自动选源时的排序偏好', type:'select', options:[['quality','清晰度优先'],['size','文件大小优先'],['completeness','完整度优先']]},
  PANSOU_BASE:     {label:'PanSou 搜索服务地址', desc:'订阅资源搜索接口'},
  PANSOU_EXCLUDE_SOURCES: {label:'PanSou 排除源', desc:'逗号分隔，按结果 source 匹配（如 dy4k,kkv）；留空表示不排除', ph:'dy4k,kkv'},
  PANSOU_HEALTH_TTL: {label:'PanSou 健康度缓存（秒）', desc:'/api/health 摘要缓存时间，0 表示每次刷新', ph:'60'},
  CLOUDSAVER_BASE: {label:'CloudSaver 服务地址', desc:'CloudSaver 搜索接口地址（仅搜索用）'},
  SMARTSTRM_BASE:  {label:'SmartStrm 服务地址', desc:'strm 生成与 webhook 服务'},
  SMARTSTRM_USER:  {label:'SmartStrm 账号', desc:'SmartStrm 登录账号'},
  SMARTSTRM_PASS:  {label:'SmartStrm 密码', desc:'SmartStrm 登录密码', type:'password'},
  MAGNET_SEARCH_ENABLED: {label:'磁力搜索', desc:'资源页显示磁力搜索；关闭后仍可手动粘贴 magnet 链接', type:'select', options:[['1','开启'],['0','关闭']]},
  MAGNET_SEARCH_SOURCES: {label:'教父', desc:'仅使用教父站内磁力搜索；逗号分隔留空表示默认教父', ph:'jiaofu'},
  MAGNET_MOVED_TTL_H: {label:'转移后等待入库（小时）', desc:'磁力下载移入转移目录后，等待 CD2 上传 123 的冷却时间；超时仍未入库才允许重新下载（1–720）', ph:'12'},
  QBT_LOCAL_ENABLED: {label:'本机 qBittorrent 磁力下载', desc:'开启后磁力交 NAS 本机 qBittorrent 下载，完成后移入转移专用目录，由 CD2 上传 123；关闭时提交磁力会直接报错，不回退其它链路', type:'select', options:[['0','关闭'],['1','开启']]},
  QBT_LOCAL_URL: {label:'qBittorrent WebUI 地址', desc:'NAS 本机 qBittorrent WebUI 基址，需以 http:// 或 https:// 开头；仅本机回环可改（SSRF 防护）', ph:'http://192.168.1.170:8079'},
  QBT_LOCAL_USER: {label:'qBittorrent 用户名', desc:'WebUI 登录用户名；留空表示匿名访问', ph:'admin'},
  QBT_LOCAL_PASS: {label:'qBittorrent 密码', desc:'WebUI 登录密码；只从 .env 读取，页面不回显明文', type:'password'},
  QBT_LOCAL_SAVE_DIR: {label:'qBittorrent 容器内保存根目录', desc:'qBittorrent 侧看到的下载根目录，需与下方宿主机读取根目录对应', ph:'/downloads'},
  QBT_LOCAL_DOWNLOAD_DIR: {label:'宿主机下载目录（临时）', desc:'SubHub 读取已下载文件的宿主机路径，每个任务用 job_<id> 子目录；仅本机回环可改', ph:'/vol2/1000/data/subhub_downloads/qb2'},
  QBT_LOCAL_TRANSFER_DIR: {label:'转移专用目录', desc:'下载完成后文件移入此目录，由 CD2 监视并上传 123；启用磁力时必填；仅本机回环可改', ph:'/vol2/1000/data/transfer'},
  QBT_LOCAL_TIMEOUT: {label:'下载总超时（秒）', desc:'单个磁力任务的最长下载时间（60–604800）', ph:'21600'},
  QBT_LOCAL_STALL: {label:'停滞超时（秒）', desc:'速度持续为 0 超过此时长判定停滞失败（60–604800）', ph:'1800'},
  QBT_LOCAL_POLL: {label:'轮询间隔（秒）', desc:'查询 qBittorrent 下载进度的间隔（2–300）', ph:'5'},
  SUBHUB_ENABLE_LEGACY_DOWNLOADER: {label:'旧直链下载器', desc:'旧直链下载器，默认关闭；关闭时 /api/downloads 等旧接口返回 403', type:'select', options:[['0','关闭（推荐）'],['1','开启']]},
  SUBHUB_BATCH_PLAN_WAIT: {label:'批量预演同步等待（秒）', desc:'批量预演同步兜底最多等待多久，超时项返回 preparing（3–10）', ph:'8'},
  SUBHUB_META_WARM_INTERVAL: {label:'元数据预热周期（秒）', desc:'后台预热订阅元数据的轮询周期（60–86400）', ph:'600'},
  STRM_WAIT_TIMEOUT: {label:'strm 生成等待超时（秒）', desc:'触发 SmartStrm 后等待其完成的最长时间（30–3600）', ph:'300'},
  SUBHUB_SOCK_TIMEOUT: {label:'HTTP 连接超时（秒）', desc:'HTTP 服务单连接读写超时，避免慢请求长期占用线程（5–300）', ph:'30'},
  SUBHUB_BIND: {label:'监听地址', desc:'默认 127.0.0.1 仅本机；局域网访问改为 0.0.0.0，保存后需重启应用', ph:'127.0.0.1'},
  TMDB_API_KEY: {label:'TMDB API Key', desc:'用于搜索/详情/榜单；仅保存在本机 .env', type:'password'},
  TMDB_API_BASE: {label:'TMDB API 地址', desc:'默认 https://api.themoviedb.org/3；出站 HTTPS 不稳时可临时改为 http://api.themoviedb.org/3', ph:'https://api.themoviedb.org/3'},
  JIAOFU_COOKIE_FILE: {label:'教父 Cookie 文件', desc:'登录态统一保存到这一个文件，多进程/多环境共用，避免重复登录；留空默认用 .env 同目录的 jiaofu_cookies.json', ph:'/vol1/@appcenter/subhub/jiaofu_cookies.json'},
  JIAOFU_LOGIN_MIN_INTERVAL: {label:'教父登录最小间隔（秒）', desc:'两次真实登录之间的最小间隔；冷却期内 Cookie 失效会直接报错而不是继续登录，避免后台登录设备堆积（0 = 不限制）', ph:'900'},
  JIAOFU_LOGIN_DISABLED: {label:'禁止重新登录教父', desc:'开启后只复用现有 Cookie，Cookie 失效即报错，绝不发起新登录', type:'select', options:[['0','允许按冷却策略登录'],['1','禁止登录（只复用 Cookie）']]},
};
const NOTIFY_TYPES = [
  ['ok','转存完成'], ['magnet','磁力下载'], ['partial','部分完成'],
  ['fail','转存失败'], ['error','运行异常'], ['timeout','运行超时'],
  ['stopped','已停止'], ['skip','跳过'], ['pending','等待入库'],
  ['infra','环境异常'], ['sourceerror','源异常'], ['renew','自动续订'], ['movie','电影上映'], ['inspection','智能巡检'], ['archive','已归档'],
  ['heartbeat','心跳异常'],
];
const COMMON_ACCOUNT = ['PAN123_USER','PAN123_PASS','CLOUDSAVER_USER','CLOUDSAVER_PASS','JIAOFU_USER','JIAOFU_PASS'];
const COMMON_OPTIONS = ['PAN_PREF'];
const ADV_CONNECT = ['PANSOU_BASE','PANSOU_EXCLUDE_SOURCES','PANSOU_HEALTH_TTL','CLOUDSAVER_BASE','SMARTSTRM_BASE','SMARTSTRM_USER','SMARTSTRM_PASS','JIAOFU_BASE','TMDB_API_KEY','TMDB_API_BASE','JIAOFU_COOKIE_FILE','JIAOFU_LOGIN_MIN_INTERVAL','JIAOFU_LOGIN_DISABLED'];
const MAGNET_SEARCH_KEYS = ['MAGNET_SEARCH_ENABLED','MAGNET_SEARCH_SOURCES','MAGNET_MOVED_TTL_H'];
const QBT_LOCAL_KEYS = ['QBT_LOCAL_ENABLED','QBT_LOCAL_URL','QBT_LOCAL_USER','QBT_LOCAL_PASS','QBT_LOCAL_SAVE_DIR','QBT_LOCAL_DOWNLOAD_DIR','QBT_LOCAL_TRANSFER_DIR','QBT_LOCAL_TIMEOUT','QBT_LOCAL_STALL','QBT_LOCAL_POLL'];
const RUN_KEYS = ['SUBHUB_BATCH_PLAN_WAIT','SUBHUB_META_WARM_INTERVAL','STRM_WAIT_TIMEOUT','SUBHUB_SOCK_TIMEOUT','SUBHUB_BIND'];
const DL_KEYS = ['SUBHUB_ENABLE_LEGACY_DOWNLOADER'];
const HIDDEN_KEYS = ['PAN_TOP_K','PAN_SCAN_N','PAN_SCAN_SINGLE','PAN_SOURCES','SPACE_MIN_FREE_GB','TMP_TTL_MIN','STRM_WAIT','SCHED_MAX_WORKERS','PAN_XL','PAN_XL_N','PAN_XL_TIMEOUT','PAN_ALI','PAN_ALI_N','PAN_ALI_ROOT','PAN_ALI_SAVE_TIMEOUT','PAN_ALI_TIMEOUT','ALIYUN_REFRESH_TOKEN','ALIYUN_DRIVE_ID','PAN_QUARK_N','PAN_QUARK_TIMEOUT','CD2_BASE','CD2_TOKEN','EMBY_CID','PORT','STRM_ROOT','CATEGORY_CID'];

function setInput(k, s) {
  const m = SET_META[k] || {label: k, desc: ''};
  const raw = s[k], masked = raw === '***';
  const val = masked ? '' : esc(String(raw == null ? '' : raw));
  if (m.type === 'select') {
    const opts = (m.options || []).map(([v, t]) => `<option value="${esc(v)}" ${String(raw) === v ? 'selected' : ''}>${esc(t)}</option>`).join('');
    return `<label class="setfield"><span>${esc(m.label)}</span><select data-key="${esc(k)}">${opts}</select>${m.desc ? `<small>${esc(m.desc)}</small>` : ''}</label>`;
  }
  const type = m.type === 'password' ? 'password' : 'text';
  const ph = masked ? '已保存 · 留空不修改' : (m.ph || (m.type === 'password' ? '输入新值' : ''));
  return `<label class="setfield"><span>${esc(m.label)}</span><input data-key="${esc(k)}" type="${type}" value="${val}" placeholder="${esc(ph)}" ${m.type === 'password' ? 'autocomplete="new-password"' : ''}>${m.desc ? `<small>${esc(m.desc)}</small>` : ''}</label>`;
}
function setFields(keys, s) { return keys.filter(k => k in s).map(k => setInput(k, s)).join(''); }
function notifyTypeChecks(s) {
  const raw = String(s.NOTIFY_TASK_TYPES || '').trim().toLowerCase();
  const off = raw === 'none';
  const allow = (raw && !off) ? new Set(raw.split(/[,;\s]+/).filter(Boolean)) : null;
  return NOTIFY_TYPES.map(([k, t]) => {
    const on = !off && (!allow || allow.has(k));
    return `<label class="setcheck"><input type="checkbox" data-notify-type="${k}" ${on ? 'checked' : ''}>${esc(t)}</label>`;
  }).join('');
}

let _SET_GEN = 0;
async function loadSet() {
  // P2-27：saveSet 成功后再次 loadSet 会重建 #setbody；上一轮在途的子加载器（loadSources
  // 等）返回后写的是已脱离 DOM 的旧节点，新卡片会永久停在「加载中…」。用代次丢弃旧轮次。
  const _gen = ++_SET_GEN;
  try {
    const s = await api('/api/settings'); window.__SET = s;
    if (_gen !== _SET_GEN) return;
    $('#setbody').innerHTML = `
      <div class="section-head"><div><p class="small">常用账号与开关在前；服务地址和内部参数收在高级设置</p></div></div>
      <div class="set-anchors"><a href="#set-update" onclick="setAnchor(event,'set-update')">更新</a><a href="#set-cat" onclick="setAnchor(event,'set-cat')">分类</a><a href="#set-magnet" onclick="setAnchor(event,'set-magnet')">磁力</a><a href="#set-renew" onclick="setAnchor(event,'set-renew')">续订</a><a href="#set-common" onclick="setAnchor(event,'set-common')">常用</a><a href="#set-notify" onclick="setAnchor(event,'set-notify')">通知</a><a href="#set-account" onclick="setAnchor(event,'set-account')">账号</a><a href="#set-advanced" onclick="setAnchor(event,'set-advanced')">高级</a></div>
      <div class="card"><div class="card-head"><h3>网盘登录状态</h3><button class="ghost" onclick="loadCloudStatus()">重新检测</button></div><div id="statusbody" class="small">检测中…</div></div>
      <div class="card"><div class="card-head"><h3>资源站源</h3></div><p class="small">教父资源站用于搜索站点内的 123 网盘资源。</p><div id="srcbody" class="small">加载中…</div></div>
      <div class="card"><div class="card-head"><h3>局域网访问</h3><button class="ghost" id="showTokBtn" onclick="loadToken()">显示令牌</button></div>
        <div class="setrow" style="grid-column:1/-1"><div><b>要求访问令牌</b><div class="small">开启后局域网其它设备需输入令牌；关闭时默认免认证，局域网内可直接访问</div></div><button id="authbtn" class="ghost" onclick="toggleAuth()">加载中…</button></div>
        <p class="small" id="authhint">加载中…</p>
        <div id="tokbody" class="small">点击「显示令牌」查看当前访问令牌。</div></div>
      <div class="card" id="set-update"><div class="card-head"><h3>应用更新</h3><span class="small" id="updcur">当前版本读取中…</span><button class="ghost" onclick="checkUpdate(this)">检查更新</button></div>
        <p class="small">从 GitHub Release 获取自动构建的飞牛安装包，可在应用内直接升级；升级会短暂重启应用，失败会自动回滚。</p>
        <div id="updbody" class="small">正在读取版本…</div></div>
      <div class="card" id="set-cat"><div class="card-head"><h3>分类设置</h3><button class="ghost" onclick="loadCats()">重新加载</button></div>
        <p class="small">为 10 个分类指定 123 云盘目标位置（需位于 /123云盘/EMBY 下）。新增订阅、手动转存和补集都按这里的位置入库。</p>
        <div id="catbody" class="small">加载中…</div>
        <div class="form-actions"><button class="act" onclick="saveCats(this)">保存分类位置</button></div></div>
      <div class="card" id="set-magnet"><div class="card-head"><h3>磁力下载 / 本机 qBittorrent</h3></div>
        <p class="small">磁力搜索与手动粘贴的 magnet 统一交给 NAS 本机 qBittorrent：下载到临时目录，完成后停种并按「分类相对路径 / 剧名 (年份)」移入「转移专用目录」（该目录对应 123 的 /123云盘/EMBY 根），由 CD2 监视并上传 123 云盘，成功后自动规范化并生成 strm。磁力只有 qBittorrent 一条链路，失败直接报错，<b>不回退</b>其它后端；凭据只从 .env 读取。</p>
        <div class="card-head" style="margin-top:14px"><h3 style="font-size:14px">磁力搜索开关</h3></div>
        <p class="small">磁力搜索结果与手动粘贴的 magnet 都走下方本机 qBittorrent 链路。</p>
        <div class="setgrid">${setFields(MAGNET_SEARCH_KEYS, s)}</div>
        <div class="card-head" style="margin-top:14px"><h3 style="font-size:14px">本机 qBittorrent</h3></div>
        <p class="small">默认关闭：未配置时启动、设置页与定时清理都不报错，只有提交磁力才返回可读错误。启用前需补齐 qBittorrent 地址、两侧下载目录与转移专用目录；地址与目录仅本机回环可改。</p>
        <div class="setgrid">${setFields(QBT_LOCAL_KEYS, s)}</div></div>
      <div class="card" id="set-renew" data-local-save="1"><div class="card-head"><h3>上下季自动续订</h3><button class="ghost" id="renewSave" onclick="saveRenewSettings(this)">保存设置</button></div>
        <p class="small">当前季补齐后按 TMDB 季表判断后续季：有下一季且尚未订阅时，复制本订阅配置自动创建下一季订阅；剧集仍在连载或存在未开播季时暂不自动归档，避免提前停更。</p>
        <div class="setgrid">
          <label class="setcheck"><input type="checkbox" id="renewenabled">启用上下季自动续订</label>
          <label class="setcheck"><input type="checkbox" id="renewauto">自动创建下一季订阅</label>
          <label class="setcheck"><input type="checkbox" id="renewprevent">防止提前归档（等待下一季或完结）</label>
        </div>
        <div class="small" id="renewhint" style="margin-top:8px">加载中…</div></div>
      <div class="card" id="set-common"><div class="card-head"><h3>常用设置</h3></div><div class="setgrid">
        <div class="setrow" style="grid-column:1/-1"><div><b>自动调度</b><div class="small">按订阅设定的周期自动搜索并转存</div></div><button id="autobtn" class="ghost" onclick="toggleAutoSetting()">加载中…</button></div>
        <div class="setrow" style="grid-column:1/-1"><div><b>订阅周期（小时）</b><div class="small">自动调度按此周期运行全部订阅；保存后会立即更新现有订阅</div></div><div style="display:flex;align-items:center;gap:8px;flex:0 0 auto"><input id="subcycle" type="number" min="1" max="168" step="1" style="width:86px" aria-label="订阅周期小时"><button class="ghost" onclick="saveCycle(this)">保存周期</button></div></div>
        ${setFields(COMMON_OPTIONS, s)}
      </div></div>
      <div class="card" id="set-notify"><div class="card-head"><h3>通知类型</h3></div>
        <p class="small">选择要推送的任务通知类型；推送渠道仍在 .env 配置。全选=全部通知；全不选=关闭任务通知。</p>
        <div class="setgrid" id="notifytypes">${notifyTypeChecks(s)}</div></div>
      <div class="card" id="set-account"><div class="card-head"><h3>账号与密码</h3></div><p class="small">敏感信息显示「已保存 · 留空不修改」；输入新值才会更新。CloudSaver 只用于搜索，其内置的 123 账号无需配置；转存使用上方 123 直连账号。</p><div class="setgrid">${setFields(COMMON_ACCOUNT, s)}</div></div>
      <details class="adv" id="set-advanced"><summary>高级设置 <span class="small">（服务地址、令牌与内部参数）</span></summary>
        <div class="card"><div class="card-head"><h3>服务连接</h3></div><div class="setgrid">${setFields(ADV_CONNECT, s)}</div></div>
        <div class="card"><div class="card-head"><h3>内部参数</h3></div><p class="small">EMBY 分类目录可在「分类设置」中自定义；端口由部署时确定。其它内部参数不在常规界面展示。</p>
          <div class="card-head" style="margin-top:10px"><h3 style="font-size:14px">运行 / 性能</h3></div>
          <p class="small">这些参数此前只能改 .env，现在可直接保存；越界或格式非法会被拒绝并提示原因。</p>
          <div class="setgrid">${setFields(RUN_KEYS, s)}</div>
          <div class="card-head" style="margin-top:14px"><h3 style="font-size:14px">下载</h3></div>
          <div class="setgrid">${setFields(DL_KEYS, s)}</div>
          <div class="form-actions"><button class="ghost" onclick="restartApp()">重启应用（端口变更后需要）</button></div></div>
      </details>
      <div class="sticky-save"><button class="act" id="setSaveBtn" onclick="saveSet(this)">保存修改</button><span class="small">保存后立即生效，只有端口变更需要重启</span><span class="small dirty-flag hidden" id="setDirty">● 未保存更改</span></div>`;
    loadSources(); loadCloudStatus(); loadAuto(); loadCycle(); loadRenew(); loadAuth(); loadCats(); loadUpdate();
    initSetDirty();
  } catch (e) { if (_gen === _SET_GEN) $('#setbody').innerHTML = `<div class="notice warn">设置加载失败：${esc(e.message)}</div>`; }
}
async function saveSet(btn) {
  const s = window.__SET || {}, body = {};
  document.querySelectorAll('#setbody [data-key]').forEach(el => {
    const k = el.dataset.key, orig = s[k], val = el.value;
    if (orig === '***') { if (val !== '') body[k] = val; }
    else if (val !== String(orig == null ? '' : orig)) body[k] = val;
  });
  const boxes = [...document.querySelectorAll('#setbody [data-notify-type]')];
  if (boxes.length) {
    const vals = boxes.filter(b => b.checked).map(b => b.dataset.notifyType);
    const v = vals.length === boxes.length ? '' : (vals.length ? vals.join(',') : 'none');
    if (v !== String(s.NOTIFY_TASK_TYPES || '')) body.NOTIFY_TASK_TYPES = v;
  }
  if (!Object.keys(body).length) { toast('没有修改'); return; }
  if (btn) setBusy(btn, true, '保存中…');
  try {
    const r = await api('/api/settings', {method: 'POST', body: JSON.stringify(body)});
    toast('已保存 ' + (r.updated || []).length + ' 项' + (r.restart_required ? '，重启后生效' : '，已即时生效'), 'ok');
    setDirtyFlag(false);
    loadSet();
  } catch (e) { toast('保存失败：' + e.message, 'err'); if (btn) setBusy(btn, false); }
}
async function restartApp() {
  if (!(await confirmDialog('重启应用？约 5~8 秒后恢复，期间页面会短暂断开。', {confirmText:'重启', danger:true}))) return;
  try { await api('/api/app/restart', {method: 'POST'}); toast('正在重启，稍候刷新页面'); }
  catch (e) { toast('重启失败：' + e.message, 'err'); }
}
async function loadAuto() {
  const b = $('#autobtn'); if (!b) return;
  try { const r = await api('/api/auto'); const on = !!(r && r.auto); b.textContent = on ? '已开启' : '已关闭'; b.className = on ? 'ghost' : 'act'; b.dataset.on = on ? '1' : '0'; }
  catch (e) { b.textContent = '读取失败'; }
}
async function loadCycle() {
  const el = $('#subcycle'); if (!el) return;
  try { const r = await api('/api/settings/sub_cycle'); if (r && r.hours) el.value = r.hours; }
  catch (e) { /* 周期读取失败不影响其它设置 */ }
}
async function saveCycle(btn) {
  const el = $('#subcycle'); if (!el) return;
  const hours = parseInt(el.value, 10);
  if (!(hours >= 1 && hours <= 168)) { toast('请输入 1-168 小时', 'err'); return; }
  if (btn) setBusy(btn, true, '保存中…');
  try {
    const r = await api('/api/settings/sub_cycle', {method: 'POST', body: JSON.stringify({hours})});
    if (!r || !r.ok) throw new Error((r && r.error) || '保存失败');
    toast('订阅周期已设为 ' + r.hours + ' 小时，已更新 ' + r.updated + ' 个订阅', 'ok');
    el.value = r.hours;
  } catch (e) { toast('保存失败：' + e.message, 'err'); }
  finally { if (btn) setBusy(btn, false); }
}
async function loadRenew() {
  const hint = $('#renewhint');
  try {
    const r = await api('/api/season_renew/settings');
    const s = (r && r.settings) || {};
    const set = (id, v) => { const el = $('#' + id); if (el) el.checked = !!v; };
    set('renewenabled', s.enabled);
    set('renewauto', s.auto_create_next);
    set('renewprevent', s.prevent_early_archive);
    if (hint) hint.textContent = s.enabled ? '已启用；设置保存后立即生效。' : '当前未启用。';
  } catch (e) { if (hint) hint.textContent = '加载失败：' + (e.message || e); }
}
async function saveRenewSettings(btn) {
  const chk = id => { const el = $('#' + id); return !!(el && el.checked); };
  const body = {
    enabled: chk('renewenabled'),
    auto_create_next: chk('renewauto'),
    prevent_early_archive: chk('renewprevent'),
  };
  if (btn) setBusy(btn, true, '保存中…');
  try {
    const r = await api('/api/season_renew/settings', {method: 'POST', body: JSON.stringify(body)});
    if (!r || !r.ok) throw new Error((r && r.error) || '保存失败');
    const s = r.settings || body;
    const set = (id, v) => { const el = $('#' + id); if (el) el.checked = !!v; };
    set('renewenabled', s.enabled);
    set('renewauto', s.auto_create_next);
    set('renewprevent', s.prevent_early_archive);
    const hint = $('#renewhint');
    if (hint) hint.textContent = s.enabled ? '已启用；设置保存后立即生效。' : '当前未启用。';
    toast('续订设置已保存', 'ok');
  } catch (e) { toast('保存失败：' + (e.message || e), 'err'); }
  finally { if (btn) setBusy(btn, false); }
}
async function toggleAutoSetting() {
  // P2-27：in-flight 守卫，避免 dataset.on 尚未刷新时连点重复 POST
  if (window._autoSetBusy) { toast('正在切换，请稍候', 'warn'); return; }
  const b = $('#autobtn'), on = b && b.dataset.on === '1';
  window._autoSetBusy = true;
  try { const r = await api('/api/auto', {method: 'POST', body: JSON.stringify({enabled: !on})}); toast('自动调度已' + (r.auto ? '开启' : '关闭'), 'ok'); loadAuto(); }
  catch (e) { toast('切换失败：' + e.message, 'err'); }
  finally { window._autoSetBusy = false; }
}
async function loadSources() {
  const b = $('#srcbody'); if (!b) return;
  try {
    const r = await api('/api/sources');
    const on = !!r.jiaofu;
    b.innerHTML = `<div class="setrow"><div><b>教父资源站</b><div class="small">${on ? '已启用：搜索站内 123 网盘资源' : '已关闭'}</div></div><button class="${on ? 'ghost' : 'act'}" onclick="toggleSource('jiaofu',${on ? 0 : 1})">${on ? '关闭' : '启用'}</button></div>`;
  } catch (e) { b.textContent = '加载失败：' + e.message; }
}
async function toggleSource(k, v) {
  // P2-27：in-flight 守卫，避免按钮值渲染时固定、连点重复 POST
  if (window._srcBusy) { toast('正在切换，请稍候', 'warn'); return; }
  window._srcBusy = true;
  try { await api('/api/sources', {method: 'POST', body: JSON.stringify({[k]: v})}); toast('教父资源站源' + (v ? '已启用' : '已关闭'), 'ok'); loadSources(); }
  catch (e) { toast('切换失败：' + e.message, 'err'); }
  finally { window._srcBusy = false; }
}
async function loadCloudStatus() {
  const b = $('#statusbody'); if (!b) return;
  try {
    const r = await api('/api/cloudstatus');
    const row = k => { const x = r[k] || {}, ok = !!x.ok; return `<div class="statline"><span class="dot" style="background:${ok ? 'var(--ok)' : 'var(--err)'}"></span><b>${esc(x.name || k)}</b><span class="small">${esc(x.detail || '')}${x.account ? ' · ' + esc(x.account) : ''}</span><span style="margin-left:auto;color:${ok ? 'var(--ok)' : 'var(--err)'};font-size:12px">${ok ? '正常' : '未配置/异常'}</span></div>`; };
    b.innerHTML = row('p123') + row('jiaofu');
  } catch (e) { b.textContent = '检测失败：' + e.message; }
}

async function loadCats() {
  const b = $('#catbody'); if (!b) return;
  try {
    const r = await api('/api/settings/categories');
    const rows = (r.categories || []).map(c => `<label class="setfield"><span>${esc(c.name)}</span><input data-cat="${attr(c.name)}" value="${attr(c.path)}" placeholder="${attr(c.default)}">${c.path !== c.default ? `<small>默认：${esc(c.default)}</small>` : ''}</label>`).join('');
    b.innerHTML = `<div class="setgrid">${rows}</div>`;
    // P2-27：loadCats 在 initSetDirty 之后异步返回，新注入的 #catbody 输入框需补绑脏标记
    wireSetDirty(b);
  } catch (e) { b.innerHTML = `<div class="notice warn">分类位置加载失败：${esc(e.message)}</div>`; }
}
async function saveCats(btn) {
  const paths = {};
  document.querySelectorAll('#catbody [data-cat]').forEach(el => { paths[el.dataset.cat] = el.value.trim(); });
  if (btn) setBusy(btn, true, '保存中…');
  try {
    const r = await api('/api/settings/categories', {method: 'POST', body: JSON.stringify({paths})});
    if (!r || !r.ok) { toast((r && r.error) || '保存失败', 'err'); return; }
    toast('分类位置已保存', 'ok');
    loadCats();
  } catch (e) { toast('保存失败：' + e.message, 'err'); }
  finally { if (btn) setBusy(btn, false); }
}
async function loadToken() {
  const b = $('#tokbody'); if (!b) return;
  b.textContent = '读取中…';
  try {
    const r = await api('/api/settings/access_token');
    if (!r || !r.ok) { b.innerHTML = `<div class="notice warn">${esc((r && r.error) || '读取失败')}</div>`; return; }
    const envLocked = r.source === 'env';
    // R5E-07：SUBHUB_TOKEN_DISCLOSURE=masked 时后端只回 masked（如 ****abcd）+ masked_only，
    // 旧前端只读 r.token → 令牌行空白、复制/重置全部不可用。这里显式支持掩码模式。
    const maskedOnly = !!r.masked_only || (!r.token && !!r.masked);
    const shown = r.token || r.masked || '';
    b.innerHTML = `<div class="setrow" style="grid-column:1/-1"><div style="min-width:0">
        <b>访问令牌</b> <span class="small">${envLocked ? '（由 .env SUBHUB_TOKEN 固定，界面不可重置）' : (maskedOnly ? '（当前为掩码模式 SUBHUB_TOKEN_DISCLOSURE=masked，仅显示末四位）' : '（保存在应用目录 access_token.txt）')}</span>
        <div class="small" id="tokval" style="font-family:ui-monospace,Menlo,monospace;font-size:13px;word-break:break-all;margin-top:4px">${esc(shown)}</div>
      </div>
      <div style="display:flex;gap:8px;flex:0 0 auto">
        ${maskedOnly ? '' : '<button class="ghost" onclick="copyToken()">复制</button>'}
        ${(envLocked || maskedOnly) ? '' : '<button class="ghost" style="color:var(--err)" onclick="resetToken()">重置</button>'}
      </div></div>
      ${maskedOnly ? '<div class="notice warn" style="grid-column:1/-1">掩码模式下无法复制或重置令牌；如需明文请在本机回环直连访问，或把 .env 的 SUBHUB_TOKEN_DISCLOSURE 改为 local 后重启。</div>' : ''}
      <p class="small" style="grid-column:1/-1">局域网访问地址形如 http://本机IP:8788/ ，首次输入令牌即可，浏览器会记住 30 天。</p>`;
    window.__TOKEN = r.token || '';
  } catch (e) {
    const m = String((e && e.message) || '');
    if (/local only/.test(m)) {
      b.innerHTML = '<div class="notice warn">令牌仅允许本机回环直连读取（http://127.0.0.1:8788/）。'
        + '经飞牛网关访问时不显示；如需在网关下显示，请在 .env 设 SUBHUB_TOKEN_DISCLOSURE=local '
        + '（注意：任何已登录飞牛账号都能看到令牌）。</div>';
    } else {
      b.innerHTML = `<div class="notice warn">读取失败：${esc(m || '未知错误')}</div>`;
    }
  }
}
async function copyToken() {
  const t = window.__TOKEN || '';
  if (!t) { toast('请先点「显示令牌」', 'err'); return; }
  try {
    if (navigator.clipboard && navigator.clipboard.writeText) { await navigator.clipboard.writeText(t); }
    else { const ta = document.createElement('textarea'); ta.value = t; document.body.appendChild(ta); ta.select(); document.execCommand('copy'); ta.remove(); }
    toast('令牌已复制', 'ok');
  } catch (e) { toast('复制失败，请手动选择文本', 'err'); }
}
async function resetToken() {
  if (!(await confirmDialog('重置访问令牌？所有已登录的局域网设备将失效，需要用新令牌重新登录；本机不受影响。', {confirmText:'重置', danger:true}))) return;
  try {
    const r = await api('/api/settings/access_token/reset', {
      method: 'POST',
      headers: {'X-SubHub-Token': window.__TOKEN || ''},
    });
    if (!r || !r.ok) { toast((r && r.error) || '重置失败', 'err'); return; }
    window.__TOKEN = r.token || '';
    toast('已生成新令牌', 'ok');
    loadToken();
  } catch (e) { toast('重置失败：' + e.message, 'err'); }
}

async function loadAuth() {
  const b = $('#authbtn'); if (!b) return;
  try {
    const r = await api('/api/settings/auth');
    const on = !!(r && r.required);
    b.textContent = on ? '已开启' : '已关闭';
    b.className = on ? 'ghost' : 'act';
    b.dataset.on = on ? '1' : '0';
    const hint = $('#authhint'), body = $('#tokbody'), showBtn = $('#showTokBtn');
    if (hint) hint.innerHTML = on ? '已开启：局域网访问需输入令牌。重置令牌后已登录的局域网设备需重新登录。' : '当前默认免认证，局域网内可直接访问。';
    if (body) body.style.display = on ? '' : 'none';
    if (showBtn) showBtn.style.display = on ? '' : 'none';
  } catch (e) { b.textContent = '读取失败'; }
}
async function toggleAuth() {
  // Phase5：切换访问令牌是安全降级（关闭后局域网免认证），关闭前需二次确认；
  // 并加 in-flight 守卫，避免 dataset.on 异步填充期间读改写 TOCTOU 触发重复切换。
  if (window._authBusy) { toast('正在切换，请稍候', 'warn'); return; }
  const b = $('#authbtn');
  if (!b || b.dataset.on == null || b.dataset.on === '') { toast('状态尚未就绪，请稍候再试', 'warn'); return; }
  const on = b.dataset.on === '1';
  if (on) {
    const ok = await confirmDialog('关闭访问令牌要求后，局域网内任何设备都能免认证访问本程序（含写入/删除）。确定关闭？', {
      title: '关闭访问令牌', confirmText: '关闭认证', danger: true
    });
    if (!ok) return;
  }
  if (window._authBusy) { toast('正在切换，请稍候', 'warn'); return; }
  window._authBusy = true;
  try {
    const r = await api('/api/settings/auth', {method: 'POST', body: JSON.stringify({enabled: !on})});
    toast('访问令牌要求已' + (r.required ? '开启' : '关闭'), 'ok');
    if (!r.required) { const body = $('#tokbody'); if (body) body.innerHTML = '点击「显示令牌」查看当前访问令牌。'; }
    loadAuth();
  } catch (e) { toast('切换失败：' + e.message, 'err'); }
  finally { window._authBusy = false; }
}

/* 应用更新：检查 GitHub Release → 下载并安装 → 轮询状态 */
let _UPD_POLL = null, _UPD_LATEST = null;
function updLabel(st) {
  const v = st && st.version ? ' v' + st.version : '';
  switch (st && st.state) {
    case 'downloading': return '正在下载' + v + '…';
    case 'extracting': return '正在校验并解包' + v + '…';
    case 'installing': return '正在替换文件' + v + '…';
    case 'restarting': return '正在启动' + v + '…';
    case 'rolling_back': return '安装失败，正在回滚…';
    case 'success': return '已更新到' + v;
    case 'failed': return '更新失败';
    default: return '更新状态未知';
  }
}
function renderUpdateInstall(st) {
  const b = $('#updbody'); if (!b || !st) return;
  const active = ['downloading','extracting','installing','restarting','rolling_back'].includes(st.state);
  const color = st.state === 'failed' ? 'var(--err)' : (st.state === 'success' ? 'var(--ok)' : 'var(--gold)');
  b.innerHTML = `<div class="notice ${st.state === 'failed' ? 'warn' : ''}">
    <div class="statline"><span class="dot" style="background:${color}"></span><b>${esc(updLabel(st))}</b>
    <span class="small">${esc(st.message || '')}</span></div>
    ${active ? '<p class="small" style="margin:8px 0 0">更新期间页面会短暂断开，完成后自动刷新；请勿关闭本页。</p>' : ''}
    ${st.state === 'failed' ? '<p class="small" style="margin:8px 0 0">可重新点击「检查更新」重试；若服务异常，请查看应用数据目录下的 self-update.log。</p>' : ''}</div>`;
}
async function loadUpdate() {
  const b = $('#updbody'); if (!b) return;
  try {
    const st = await api('/api/update/status');
    const cur = $('#updcur');
    if (cur) cur.textContent = '当前版本 ' + (st.current || '未知');
    if (st.install) {
      renderUpdateInstall(st.install);
      if (['downloading','extracting','installing','restarting','rolling_back'].includes(st.install.state)) { pollUpdate(); return; }
      if (st.install.state === 'failed') return;
    }
    checkUpdate(null, true);
  } catch (e) {
    b.innerHTML = `<div class="notice warn">读取更新状态失败：${esc(e.message)}</div>`;
  }
}
async function checkUpdate(btn, quiet) {
  const b = $('#updbody'); if (!b) return;
  if (btn) setBusy(btn, true, '检查中…');
  if (!quiet) b.innerHTML = '<span class="small">正在检查 GitHub Release…</span>';
  try {
    const r = await api('/api/update/check' + (quiet ? '' : '?force=1'));
    if (!r || !r.ok) throw new Error((r && r.error) || '检查失败');
    const cur = $('#updcur');
    if (cur) cur.textContent = '当前版本 ' + (r.current || '未知');
    const when = r.checked_at ? new Date(Number(r.checked_at) * 1000).toLocaleTimeString() : '';
    const whenText = when ? ' · 检查于 ' + esc(when) : '';
    if (!r.update_available) {
      _UPD_LATEST = null;
      b.innerHTML = `<div class="statline"><span class="dot" style="background:var(--ok)"></span><b>已是最新版本</b><span class="small">${esc(r.current || '')}${r.cached ? ' · 缓存结果' : ''}${whenText}</span></div>`;
      return;
    }
    _UPD_LATEST = r.latest;
    const notes = String(r.notes || '').replace(/^[0-9][0-9.]*\s*/, '') || '（无更新说明）';
    b.innerHTML = `<div class="notice" style="border-color:var(--gold)">
      <div class="statline"><span class="dot" style="background:var(--gold)"></span><b>发现新版本 ${esc(r.latest)}</b><span class="small">当前 ${esc(r.current || '')}${whenText}</span></div>
      <div class="small" style="white-space:pre-wrap;margin:8px 0">${esc(notes)}</div>
      <button class="act" onclick="installUpdate(this)">下载并安装 ${esc(r.latest)}</button></div>`;
  } catch (e) {
    b.innerHTML = `<div class="notice warn">检查更新失败：${esc(e.message)}</div>`;
  } finally { if (btn) setBusy(btn, false); }
}
async function installUpdate(btn) {
  if (!_UPD_LATEST) { toast('请先检查更新', 'warn'); return; }
  if (!(await confirmDialog('更新到 v' + _UPD_LATEST + '？应用会短暂重启，期间页面断开；失败会自动回滚。', {
    title: '应用更新', confirmText: '立即更新', danger: true
  }))) return;
  if (btn) setBusy(btn, true, '提交中…');
  try {
    const r = await api('/api/update/install', {method: 'POST', body: JSON.stringify({version: _UPD_LATEST})});
    if (!r || !r.ok) throw new Error((r && r.error) || '提交失败');
    toast('已开始下载 v' + _UPD_LATEST + '，完成后自动刷新', 'ok');
    pollUpdate();
  } catch (e) {
    toast('更新失败：' + e.message, 'err');
    if (btn) setBusy(btn, false);
  }
}
function pollUpdate() {
  if (_UPD_POLL) clearInterval(_UPD_POLL);
  let failures = 0;
  _UPD_POLL = setInterval(async () => {
    try {
      const st = await api('/api/update/status');
      failures = 0;
      if (!st.install) return;
      renderUpdateInstall(st.install);
      if (st.install.state === 'success') {
        clearInterval(_UPD_POLL); _UPD_POLL = null;
        toast('已更新到 v' + (st.install.version || ''), 'ok');
        setTimeout(() => location.reload(), 2000);
      } else if (st.install.state === 'failed') {
        clearInterval(_UPD_POLL); _UPD_POLL = null;
      }
    } catch (e) {
      failures++;
      if (failures > 120) {
        clearInterval(_UPD_POLL); _UPD_POLL = null;
        const b = $('#updbody');
        if (b) b.innerHTML = '<div class="notice warn">更新期间长时间无法连接服务，请刷新页面或查看 self-update.log。</div>';
      }
    }
  }, 3000);
}

/* T-03：设置页 dirty 提示 + 分组锚点 */
function setDirtyFlag(on) {
  const el = document.getElementById('setDirty');
  if (el) el.classList.toggle('hidden', !on);
}
function initSetDirty() {
  setDirtyFlag(false);
  const body = document.getElementById('setbody');
  if (!body) return;
  wireSetDirty(body);
}
// P2-27：抽成可复用的绑定，loadCats 等异步子加载器重建的输入框也要绑上，
// 否则分类路径输入框永远不触发「● 未保存更改」。
function wireSetDirty(root) {
  if (!root) return;
  root.querySelectorAll('input,select').forEach(el => {
    if (el._dirtyWired || (el.closest && el.closest('[data-local-save]'))) return; el._dirtyWired = true;
    el.addEventListener('change', () => setDirtyFlag(true));
  });
  root.querySelectorAll('input').forEach(el => {
    if (el._dirtyInputWired || (el.closest && el.closest('[data-local-save]'))) return; el._dirtyInputWired = true;
    el.addEventListener('input', () => setDirtyFlag(true));
  });
}
function setAnchor(e, id) {
  if (e && e.preventDefault) e.preventDefault();
  const el = document.getElementById(id);
  if (el) el.scrollIntoView({ behavior: 'smooth', block: 'start' });
}

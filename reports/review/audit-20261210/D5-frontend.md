# D5 前端逻辑与安全只读审查（audit-20261210）

- 审查对象：`/vol3/1000/code/movies/fpk/app/static`（`index.html` 307 行、`js/{api,ui,boot,cache}.js`、`js/pages/{dash,subs,search,media,organize,tasks,reap,settings}.js`，JS 合计约 4567 行）
- 方式：**只读**。仅使用 read / grep / glob 与只读命令；未修改任何源码或配置，未重启或停止任何服务，未对 live 服务发送写请求。
- 证据口径：每条给出 `绝对路径:行号` + 触发条件 + 影响。**未实际运行验证的结论显式标注「未实测」**；其余为源码事实或与后端源码交叉核对的结果。
- 已知已修复项（本次不重复报告）：`subs.js` 的 `attrJS` 转义、`organize.js`/`media.js` 的 JS 字符串参数安全写法、`organize.js:4-8 orgExport()` 改用 `BASE`、`static/index.html` 改用 `onclick`、`boot.js:249` fanart 改用 `BASE + '/api/discover...'`、`settings.js:318` reset 请求发 `X-SubHub-Token`。
- **结论：P0 × 0，P1 × 12，P2 × 27，合计 39 条。**

---

## 一、P1（功能缺陷 / 竞态 / 资源泄漏 / 破坏性操作缺保护）

### P1-01 通知 id 被 `int()` 归零 → 点任意派生通知触发后端「全量已读」，桌面通知永不触发
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/boot.js:102`（`const maxid = NOTIFS.length ? int(NOTIFS[0].id) : 0;`）、`boot.js:105`（`NOTIFS.filter(x => int(x.id) > _NOTIF_MAXID)`）、`boot.js:122-123`（`id = int(id); NOTIFS = NOTIFS.map(x => int(x.id) === id ? …)`）、`boot.js:127`（`body: JSON.stringify({id: id})`）、`boot.js:146`（`onclick="notifReadOne(' + int(n.id) + ')"`）；`/vol3/1000/code/movies/fpk/app/static/js/api.js:85-88`（`int()` = `parseInt` + `isFinite` 兜底 0）；后端 `/vol3/1000/code/movies/fpk/app/api/subs_notify.py:64`（`"id": "j%d" % jid`，派生通知 id 为字符串）、`subs_notify.py:175-191`（`raw in (None, "", 0)` → 回退 query → `_nid = 0` → `db.mark_notifs_read()` 全量已读）、`subs_notify.py:178-181`（后端其实支持 `"j<job>"` 形式的 `_mark_derived_read`，前端从不发送）。
- 触发条件：通知中心里存在**派生通知**（近期失败 job 派生，`id` 形如 `"j12"`），用户点击其中任意一条。
- 影响：`int("j12")` → `parseInt` 得 NaN → `int()` 返回 0。① 前端 `boot.js:123` 把**所有**派生通知（int id 全为 0）一次性标记已读；② `boot.js:127` POST `{id: 0}`，后端 `subs_notify.py:175` 判定为「未提供 id」→ `subs_notify.py:190-191` 执行 `db.mark_notifs_read()`，**把全部持久化通知也标为已读**，红点清零且不可恢复；③ `boot.js:102/105` 同样归零，只要列表首条是派生通知，`maxid` 恒为 0，`maxid > _NOTIF_MAXID` 永假 → **桌面通知与提示音永不触发**（`boot.js:105`）。
- 状态：源码 + 后端交叉核对，未实机点击验证（「未实测」仅指未在浏览器中复现）。

### P1-02 `loadDash()` 无请求代次守卫，失败静默
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/dash.js:9-24`（先渲染 `Cache.get('dash',600000)` / `Cache.get('metrics')`，再 `await api('/api/dashboard')` + `await api('/api/metrics')`，全程无 `++REQ` 代次比较、无 AbortController）；`dash.js:18-23`（刷新失败时若有缓存则不提示）；驱动源 `/vol3/1000/code/movies/fpk/app/static/js/boot.js:77-80`（15s `setInterval` 调 `loadDash()`，无 in-flight 守卫）与 `ui.js:14`（`LOADERS.dash = () => loadDash()`，每次进入仪表盘再触发一次）。
- 触发条件：15s 定时器与 `goPage('dash')`/hashchange 同时在途，或后端 `/api/dashboard` 响应慢于 15s。
- 影响：慢响应覆盖新响应，KPI/趋势显示过期数据；只要本地有缓存，刷新失败**完全静默**，界面继续显示旧数据且无任何错误提示，用户无法判断数据是否新鲜。

### P1-03 `loadArchivedMeta()` 无代次守卫且失败全静默
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:455-467`（无 `SUB_REQ` 比较、无 AbortController，在 `subs.js:392` 以 fire-and-forget 触发；`subs.js:463` 覆盖 `SUBARCH`、`subs.js:464` 调 `renderSubs()`；`subs.js:466` `catch (e) {}`）。
- 触发条件：连续两次 `loadSubs()`（如筛选切换、`loadSubs(true)` 刷新）期间归档 meta 请求交错返回。
- 影响：旧一轮归档响应覆盖 `subs.js:382-383` 刚写入的 `SUBARCH` 并重绘当前页；任何失败被 `catch (e) {}` 吞掉，归档订阅永远停在无 completion 的「待运行」状态且无提示。

### P1-04 `panPlan()` 无 in-flight 守卫，旧 job 轮询覆盖新抽屉
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:597-660`（无 setBusy / 无 in-flight 标志；`subs.js:629` 每次调用都往 `#drawerMask` 追加 click 监听；`subs.js:632` 停止条件仅 `if (!$('#ppHint')) return;`；`subs.js:646` `renderPlan(id, plan)`；`subs.js:634` 超时与 `subs.js:650` `status==='error'` 两条路径只 toast）。
- 触发条件：对两个不同订阅先后点「预演」，第二个抽屉打开后第一个 job 的轮询仍在跑。
- 影响：第二个抽屉同样含 `#ppHint`，旧轮询不会停，命中 done 后用**旧 job 的结果覆盖新抽屉**；超时/错误路径不改抽屉，抽屉永久停在 loading。（注：`#drawerMask` 整体被 `ui.js:42/71-72` 移除，故 `subs.js:629` 的监听随元素回收，**不构成监听器泄漏**；叠加在同一 mask 上的多次 `stop()` 仅为 P2 级瑕疵。）

### P1-05 `jobStartPoll()` 会用旧 job 数据覆盖新打开的抽屉
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/tasks.js:489-508`（`setInterval(...,2500)`；`tasks.js:493` 停止条件仅 `if (!mask || _JOB_DETAIL_ID !== id)`；`tasks.js:501-504` 写 `parts.body`/`parts.footer`；`tasks.js:496` `if (!r || !r.ok) return;`、`tasks.js:507` `catch (e) {}`）；对照 `/vol3/1000/code/movies/fpk/app/static/js/ui.js:40-52`（`openDrawer` 遇已有抽屉会 `closeDrawer(true)` 换新 mask）与 `tasks.js:484`（只有 `openJobDetail` 会 `jobStopPoll()`）。
- 触发条件：从任务抽屉点「进入复核」（`tasks.js:664` `openReviewEditor`）或任何其它 `openDrawer`，或关闭抽屉后 2.5s 内再开任意抽屉。
- 影响：`_JOB_DETAIL_ID` 未变且新 mask 存在 → 下一次 tick 把**旧 job 的 body/footer 写进新抽屉**，复核表单被任务详情覆盖；`tasks.js:496/507` 全静默且无失败计数，后端持续异常时无限轮询。

### P1-06 `taskMore()` 无代次守卫，与 runtime 刷新交错导致分页错位
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/tasks.js:265-280`（无 `TASK_REQ` 比较、无 AbortController；`tasks.js:274` `TASKS.push(j)`；`tasks.js:275-276` 覆盖 `TASK_CURSOR`/`TASK_HAS_MORE`）；对照 `tasks.js:324-350`（`loadTasks` 有 `my = ++TASK_REQ` + `TASK_CTRL.abort()`，成功时 `tasks.js:336-338` 用首页 50 条**整体替换** `TASKS` 并重置游标）与 `tasks.js:11-21`（`subhub:runtime` 事件触发 `loadTasks(true)`）。
- 触发条件：用户点「加载更多」的同时 `subhub:runtime` 快照变化触发 `loadTasks`。
- 影响：在途的 `taskMore` 把**旧分页**条目追加到新首页上，并用旧页末 id / 旧 `add.length` 覆盖 `TASK_CURSOR`/`TASK_HAS_MORE` → 列表缺项或重复、游标错位，后续「加载更多」取到错误区间。

### P1-07 `reapApply()` / `reapPurge()` 确认后无 setBusy / 无 in-flight → 本地文件可被重复删除
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/reap.js:90-94`（`confirmDialog` 后直接 `await reapAsync('/api/reap/apply', p, …)`）、`reap.js:95-98`（`reapAsync('/api/reap/trash', {confirm:true, older_days:7}, …)`），两处**均无 `setBusy`、无 in-flight 标志**；按钮静态渲染于 `/vol3/1000/code/movies/fpk/app/static/index.html:279`；`reap.js:52-67` 的轮询最长 20 分钟（`reap.js:57` 上限 600 次）。
- 触发条件：点「执行清理」→ 确认 → 遮罩 160ms 后移除（`ui.js:110`），`reapAsync` 的 POST + 轮询在途期间按钮仍可点 → 再次确认。
- 影响：第二次 `/api/reap/apply` 提交，**本地文件被重复删除且不可恢复**；同理 `/api/reap/trash` 可重复清空回收站。
- 说明：`ui.js:92` + `app.css:268` + `tokens.css:122` 的 `.dialog-mask`（`position:fixed;inset:0;z-index:120`）在对话框打开期间确实拦截整屏点击，且 `ui.js:85` 保证不会有两个未决对话框；因此**「`await confirmDialog()` 之后紧跟 `setBusy(btn,true)`」的路径是安全的**（`subs.js:719-742 runSub`、`search.js:183-197 transShare`、`settings.js:251-264`、`tasks.js:648-661`）。本条与以下同类条目均属「confirm 之后**完全没有** setBusy/in-flight」。

### P1-08 `orgApply()` 无 in-flight 守卫 → 两个并发 123 库整理任务
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/organize.js:168-184`（`confirmDialog` 后直接 `POST /api/library/audit/apply`，body `{item_ids, dry_run:false, confirm:true}`，timeout 30s，无 setBusy / 无 in-flight）；`organize.js:89-90`（`orgRenderBar` 的「执行选中」按钮只按 `ORG.sel.size` 置 `disabled`）。
- 触发条件：确认后在 30s 请求窗口内再次点击「执行选中」并确认。
- 影响：并发两个 `apply` 任务同时对同一批 123 目录执行移动/改名/文件整理，`/vol3/1000/code/movies/fpk/app/services/library_apply.py:341-471` 无跨请求互斥，属破坏性且非幂等操作。

### P1-09 `orgPollApply()` 的定时器是局部变量，切页后持续轮询且可叠加
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/organize.js:186-200`（`organize.js:188` `const timer = setInterval(..., 3000)` 为**局部变量**，既不写入 `ORG.timer` 也不在任何切页/卸载路径清理；`organize.js:190` 每 tick `await api(..., {timeout:12000})` **无 in-flight 守卫**；`organize.js:195-197` 终态无条件 `ORG.audit = null; ORG.sel.clear(); await loadOrganize(false); loadOrgManifests();`）。
- 触发条件：执行一次整理后切到其它页面；或因 P1-08 的重复点击叠出多个 interval。
- 影响：离开库整理页后仍每 3s 轮询 `/api/jobs/<id>`；timeout 12s > 间隔 3s 时请求叠加；终态回调无条件清空当前页状态并触发与当前页面无关的 `loadOrganize`/`loadOrgManifests`。

### P1-10 `cloudDel()` 确认后无 setBusy / 无 in-flight → 同一路径可被删除两次
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/media.js:224-232`（`confirmDialog(danger)` 后直接 `POST /api/cloud/delete`，timeout 30s，无 setBusy / 无 in-flight）；行内「删除」按钮由 `media.js:174 cloudRow` 静态渲染，`CLOUD_ITEMS` 要等 `media.js:230 loadCloud()` 才刷新。
- 触发条件：确认后 30s 窗口内再次点击同一行的「删除」并确认。
- 影响：同一 123 路径被提交两次删除（进 123 回收站），且列表在 `loadCloud()` 返回前不反映已删除状态。

### P1-11 `toggleAuth()` 关闭访问令牌无需确认、无 in-flight，且存在读改写 TOCTOU
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/settings.js:341-349`（无 `confirmDialog`、无 `setBusy`、无 in-flight；按 `b.dataset.on` 取反后 POST）；`settings.js:327-340`（`loadAuth` 异步填充 `dataset.on`）；`settings.js:106`（按钮初始文案「加载中…」）。
- 触发条件：① 在 `loadAuth` 返回前点击（`dataset.on` 未定义 → `on=false` → 动作变成「开启」）；② 两次快速点击都读到同一 `dataset.on`。
- 影响：把「要求访问令牌」从开启切到关闭（局域网免认证的**安全降级**）只需一次误点，无任何二次确认；并发点击会发出两个同值 POST，最终状态与界面显示可能不一致。

### P1-12 `showPreview()` / `orgPreview()` 在长请求前抓取 DOM 节点，结果写入已脱离 DOM 的节点
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/ui.js:142-190`（`ui.js:149` `const body = $('#drawerMask .drawer-body')`、`ui.js:150` `const act = $('#pvact')` 均在 `ui.js:152` `await api(..., {timeout: 60000})` **之前**抓取；`ui.js:176-185` 的 `act.onclick` 闭包同样捕获旧 `body`/`act`；`ui.js:188` `if (body) body.innerHTML = …`）；同型 `/vol3/1000/code/movies/fpk/app/static/js/pages/organize.js:146-166`（`organize.js:150` 抓 `body`，`organize.js:152` `await api(..., {timeout: 60000})`）。
- 触发条件：点「预览」后在 60s 内关闭抽屉或打开另一个抽屉。
- 影响：解析结果写进已脱离 DOM 的死节点，用户看到的新抽屉永远停在「解析中…（文件夹会临时转存后列举）」/「生成预览…」，且 `#pvact` 永不启用；失败时 `ui.js:187-189` 只写死节点，**无任何错误提示**（请求失败被完全静默）。

---

## 二、P2（可维护性 / 局部缺陷 / 体验与一致性）

### P2-01 boot.js 三条轮询均无 in-flight 守卫
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/boot.js:77-80`（15s `loadDash`）、`boot.js:164`（20s `loadNotif(true)`，请求 timeout 10s）、`boot.js:308-318`（1.5s `setRuntimePoll`，`boot.js:311` timeout **4000ms > 间隔 1500ms**）。
- 触发条件：后端响应慢于轮询间隔。
- 影响：`setRuntimePoll` 最多叠约 3 个并发 `/api/runtime`；每次 `_applyRuntime`（`boot.js:292-307`）都 `dispatchEvent('subhub:runtime')`，叠加快照会额外触发 `tasks.js:11-21` 的 `loadTasks(true)`，造成任务列表抖动。`boot.js:109` 与 `boot.js:313-315` 的 `catch` 全静默。

### P2-02 fanart 背景 URL 未转义，且该 fetch 无超时无取消
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/boot.js:247`（`setProperty('--fan','url("'+u+'")')`，`u` 为 `/api/discover?kind=trending` 返回的 `backdrop`，**未转义**）；`boot.js:249-255`（裸 `fetch`，无 timeout / 无 AbortController，`boot.js:255` `.catch(function(){})` 静默）。
- 触发条件：`backdrop` 含 `"` 或 `)`。
- 影响：可向 `--fan` 自定义属性注入额外 CSS 声明（无法逃出属性边界，仅能改变背景图 URL）；请求挂起时无超时，长期占用连接；失败完全静默。对照 `/vol3/1000/code/movies/fpk/app/static/js/api.js:73-78`（`esc` 会转义单引号，故 `search.js:511` 的 `url(\'' + attr(bg) + '\')` 是安全的）。

### P2-03 导航按钮 onclick 覆盖与 async loader 未捕获 rejection
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/boot.js:34-36`（`document.querySelectorAll('nav button')` 统一覆盖 `onclick`；`/vol3/1000/code/movies/fpk/app/static/index.html:290-296` 的 `#mobileNav` 同样是 `<nav>`，其内联 `onclick` 会被覆盖）；`boot.js:16-17`（`const fn = LOADERS[t]; if (fn) { try { fn(); } catch (e) { console.error(e); } }`）。
- 触发条件：① 某导航按钮缺 `data-t` → `goPage(undefined)` → `location.hash = '#/undefined'` → `showPage` 回落到 `dash`（「未实测」）；② `loadMedia`/`loadOrganize`/`loadReap`/`loadSet` 等 async loader 抛出未被内部捕获的 rejection。
- 影响：① 导航静默跳回仪表盘；② `try/catch` 只捕获同步异常，Promise rejection 变成 unhandledrejection，仅控制台可见。

### P2-04 401 无专门处理；`setBusy` 非幂等
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/api.js:57-60`（`if (!res.ok) { … throw new Error(msg); }`，对 401 无分支）；`api.js:153-167`（`btn._html = btn.innerHTML` 在 `busy` 时无条件覆盖）。
- 触发条件：① Cookie 失效或令牌被重置后任意请求返回 401；② 同一按钮连续两次 `setBusy(btn, true)`。
- 影响：① 界面只弹出原始 `unauthorized` 文案，不跳转 `/__auth` 登录页、不提示重新登录，用户无恢复路径（后端 `/vol3/1000/code/movies/fpk/app/app.py:482-507` 提供 `/__auth` + Cookie 流程，前端未接入）；② 第二次 `setBusy(true)` 会把 loading 文案存进 `_html`，复位后按钮永久显示 loading 文案。

### P2-05 缓存层：版本前缀不清理、配额满静默丢弃、无 TTL 默认值
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/cache.js:12`（`const PFX = 'subhub:c:' + V + ':'`，`V` 取自脚本 `?v=` 或 `window.V`，见 `/vol3/1000/code/movies/fpk/app/static/index.html:13,19`）；`cache.js:26-31`（`set` 配额满时 `prune()` 后重试一次，仍失败则静默丢弃）；`cache.js:15-25`（`if (maxAgeMs && …)` → `maxAgeMs` 为 0/未传时**永不过期**）；`cache.js:33-45`（`prune` 只在 `set` 失败时调用，且只删当前前缀）。
- 触发条件：版本升级后旧前缀条目残留；localStorage 接近 5MB；调用方不传 `maxAgeMs`。
- 影响：旧版本缓存永不清理、长期占用配额；配额满后 `Cache.set` 静默失败（`ok` 仍为 true），首屏加速失效且无提示；`/vol3/1000/code/movies/fpk/app/static/js/pages/dash.js:9-10` 的 `Cache.get('metrics')` **无 TTL**，顶栏/仪表盘指标可能长期显示旧值。

### P2-06 ui.js：同页重复全量加载、焦点陷阱忽略 fixed 元素、未决对话框被强制取消
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/ui.js:9-12`（`goPage` 在 hash 相同也直接 `showPage(t)`，`showPage` 每次都调 `LOADERS[t]()`，无去重）；`ui.js:18-21`（`focusables` 用 `x.offsetParent !== null` 过滤）；`ui.js:85`（`if (_dialog) { try { _dialog.close(null); } catch (e) {} }`）。
- 触发条件：① 重复点击当前页导航；② 抽屉/对话框内存在 `position:fixed` 的可聚焦元素（「未实测」）；③ 确认框未决时触发任何其它 `confirmDialog`（例如 `/vol3/1000/code/movies/fpk/app/static/js/boot.js:207` 的 cmdk「执行 · …」→ `runSub`）。
- 影响：① 重复全量请求；② fixed 元素被焦点陷阱忽略，Tab 可跳出对话框；③ 当前确认框被**静默取消**（resolve(false)），操作无提示地失败。

### P2-07 dash.js 三处细节
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/dash.js:2-8`（`kpi()` 的 `act` 原样拼进 `onclick="…"` 与 `onkeydown="…${act}"`，未转义；当前调用方 `dash.js:33-36,46` 全为硬编码常量）；`dash.js:71`（`<title>' + x.label + ' 新增 '` 未转义，而同函数 `dash.js:73` 用了 `esc(String(x.label))`）；`dash.js:79-86`（`_drillTasks/_drillSubs` 在 `setTimeout(...,0)` 里找 chip，未命中时传 `null`）。
- 触发条件 / 影响：① 未来若 `act` 改为动态值即成注入点；② 后端 `/vol3/1000/code/movies/fpk/app/api/dashboard.py:143` 的 `label` 为 `_dd.strftime("%m-%d")`，**当前不可利用**，仅缺防御性转义；③ `null` 传入 `setSubFilter`（`subs.js:591-595`）会清掉全部 chip 的 `on` 状态（「未实测」）。

### P2-08 reap.js：扫描/预演无守卫，轮询空转且切页不清理
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/reap.js:33-50`（`reapRun`/`reapScan`/`reapPreview` 无 setBusy、无 in-flight）；`reap.js:52-67`（`setInterval(...,2000)` + `reap.js:59` `await api(..., {timeout:8000})` 无 in-flight 守卫；`reap.js:60` `if (!j || !j.ok) return;` 在后端持续 `ok:false` 时空转；`reap.js:64` `catch (e) {}` 静默；interval 不在切页时清理）。
- 影响：连点可并发两次 `/api/reap/scan` 或 `/api/reap/preview`，两路响应交替写 `#reapout`/`#reapstats`；慢于 2s 时请求叠加；离开页面后轮询继续（靠 `reap.js:13` 的 `if (o)` 兜底不报错）。

### P2-09 subs.js 渲染与缓存一致性
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:420`（每个 meta chunk 返回都调 `renderSubs()`，而 `subs.js:231-257` 在 `subs.js:249` 清空 `#subcards` 后走 `paintSubCards`（`subs.js:219-230`，`++SUB_PAINT` + rAF 每 24 张一批））；`subs.js:388`（`Cache.set('subs', SUBS)` 缓存的是 meta **之前**的轻量列表）+ `subs.js:365-368`（命中缓存即渲染并把 `_metaPending` 强制置 false）；`subs.js:448-453`（外层 catch 无条件 `renderSubError(e.message)`）；`subs.js:350-351`（`_applyMetaChunk` 强制 `merged.computing = (m.computing === true)`）。
- 影响：5 路并发（`subs.js:397-402`，CHUNK=8 / `_POOL=5`）下 N 个 chunk 触发 N 次全量清空重绘，订阅多时明显卡顿并打断 hover/展开状态；冷启动先显示「待运行」再被 chunk 修正；`subs.js:368` 已用缓存秒开成功后，一次瞬时网络失败仍会把缓存列表整体替换成错误面板；meta 响应缺 `computing` 字段会清掉真实的 computing 标志。

### P2-10 `loadSubPosters()` 无代次守卫，`img.src` 未校验协议
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:317-340`（无代次比较；在 `subs.js:391` 以 `.catch(() => {})` 触发；`subs.js:321-324` 直接改 `SUBS` 的 poster；`subs.js:326-339` 按 `card.dataset.id` 手工 patch DOM；`subs.js:334` `img.src = u` 未校验协议）。
- 影响：较旧的响应可能把过期海报写到新一轮 `loadSubs()` 之后的卡片上；失败完全静默。

### P2-11 `archiveSub()` / `toggleAuto()` 无确认无守卫，后者为读改写 TOCTOU
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:468-477`（无二次确认、无 in-flight，连点可重复 POST `/api/pan/subscriptions/<id>`）；`subs.js:478-485`（先 GET `/api/auto` 再 POST 取反值，无 setBusy）。
- 影响：归档/恢复可重复提交；两次快速点击都读到旧值，最终状态与界面不一致。

### P2-12 `runSub()` / `stopSub()` / `ruleSave` 细节
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:719-742`（`subs.js:726` 用 `'/api/pan/subscriptions/' + id + '/run?apply=1'`，**符合后端 query 契约**；但 `subs.js:733` 先 `renderSubs()` 重建卡片，`subs.js:735` 才 `btn.disabled = true`，该 btn 已脱离 DOM，新卡片的「执行」按钮仍可点）；`subs.js:743-754`（无二次确认；成功路径不调 `setBusy(btn,false)`，靠 `subs.js:749` `setTimeout(() => loadSubs(true), 800)` 重绘恢复，`loadSubs` 忽略该 `true` 参数，失败则按钮永久禁用）；`subs.js:771`（`$('#ruleSave').onclick = …` 未判空）。
- 影响：执行成功后新卡片立即可再次点击；停止订阅无确认；抽屉未打开时 `subs.js:771` 抛 TypeError。

### P2-13 `batchPlan()` 旧 tick 写入新抽屉并重新挂定时器
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:791-852`（`subs.js:809` `_bpStop()` 只清待触发 timer；已在 `subs.js:824` await 中的旧 `tick` 返回后仍会在 `subs.js:827/829` 写新抽屉的 `#bpBody`/`#bpProg`，并在 `subs.js:837` 重新挂 `_bpTimer`；`subs.js:848` 同样向 `#drawerMask` 追加监听；`subs.js:851` 有 `finally { setBusy(btn,false); }`，正确）。
- 影响：两个轮询循环同时写同一抽屉，进度与正文互相覆盖。

### P2-14 撤销能力缺口
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:979-985`（`batchDelete` 的 `snaps` 只从 `SUBS` 取，不覆盖 `SUBARCH`；「已归档」筛选下批量删除后无撤销数据，`subs.js:984` 在 `snaps.length` 为 0 时跳过 `offerUndo`）；`subs.js:1174-1181`（`undoPayload` 不含 `enabled`，被删除的「已停用」订阅恢复后会变成启用；`subs.js:1179` 逐条串行 POST 且无 in-flight 守卫）。
- 影响：归档项删除不可撤销；撤销会改变订阅启用状态；撤销过程可重复触发。

### P2-15 `detailAutoRefresh()` 无限轮询且失败静默
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:1040-1054`（每 3s 重拉 `/api/pan/subscriptions/<id>/detail`，无次数上限，只靠 `subs.js:1047` 的 `[data-detail-id]` DOM 检测收口；`subs.js:1051` `catch (e) {}`）。
- 影响：抽屉开着就持续轮询；失败完全静默。

### P2-16 导入导出细节
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:1092-1102`（`subs.js:1099` 在 `a.click()` 之后立刻 `URL.revokeObjectURL(a.href)`）；`subs.js:1104-1115`（批量导入无二次确认、无文件大小上限；`finally { inp.value = ''; }` 正确）。
- 影响：部分浏览器可能中断下载（「未实测」）；导入误操作不可拦截，超大文件直接读入内存。

### P2-17 `cronPreview()` 未转义拼接
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:1130`（`pv.innerHTML = '未来运行：<b>' + runs.join('</b> · <b>') + '</b>'`，`runs` 来自 `/api/cron/preview` 的字符串数组，未转义；同函数 `subs.js:1129` 的 `r.note` 走了 `esc()`）。
- 影响：当前值为服务端生成的时间串，风险低，但属未转义 innerHTML 拼接。

### P2-18 批量执行与单条执行的 `apply` 契约不一致
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:853-874`（`subs.js:859` 在 JSON body 传 `{ids, apply: true}`）对比 `subs.js:726`（单条 `/run?apply=1` 走 query）。
- 影响：若后端 batch 端点也只认 query `?apply=1`，批量执行会退化为预演（不转存）且界面仍提示已执行（「未实测」，需后端确认 batch 端点参数位置）。

### P2-19 tasks.js 列表语义：签名过粗、丢弃分页、深链失效
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/tasks.js:214`（内容签名 `sig` 只含 `TASKFILTER`/`TASKS.length`/`TASK_CURSOR`/`TASK_HAS_MORE` 与每条 `id:status:message.length`，**不含 `detail`、`review`、`ts`**）；`tasks.js:336`（每次 runtime 事件都把 `TASKS` 重置为首页 50 条）；`tasks.js:301-322`（`gotoTask` 只取首页并设置 `_TASK_PAGE`，但 `renderTasks` 在 `tasks.js:217` `const shown = list;` 根本不用它）；`tasks.js:180-193` + `tasks.js:163-178`（`renderTaskStats`/`taskSummary` 只统计已加载页）。
- 影响：`jobStartPoll` 只更新 `t.detail` 时 `renderTasks()` 在 `tasks.js:215` 早退，行内指标/条形/排行不刷新，`review` 标记变化同理；用户「加载更多」出来的后续页被静默丢弃；深链任务（>50 条）永远走 `tasks.js:309/319` 的「暂不在任务列表」提示；chip 上的数字在加载更多前会误导。

### P2-20 tasks.js 行渲染与轮询副作用
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/tasks.js:588-593`（`_paintJobRow` 只重写 `.jright` 为 `badge + jtime`，丢掉 `tasks.js:261` 渲染的 `.jdur`）；`tasks.js:498`（轮询里对不在 `TASKS` 的 job 执行 `TASKS.unshift(t)` 伪造记录，`sid: 0`）；`tasks.js:510-529`（`jobRetry` 为反查 sid 拉全量 `/api/pan/subscriptions`（`tasks.js:516`）后按 `name` 匹配（`tasks.js:518`））。
- 影响：轮询刷新后时长列消失；伪造记录混入列表但不参与 `TASK_CURSOR`/`TASK_HAS_MORE` 语义；同名订阅会误命中并执行错误的订阅。

### P2-21 tasks.js 破坏性/提交类操作确认后无 setBusy
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/tasks.js:610-622`（`jobStop`）、`tasks.js:625-645`（`jobPanTransferStop`）、`tasks.js:683-699`（`submitReview`）、`tasks.js:700-707`（`dismissReview`）——`confirmDialog` 之后均无 setBusy / 无 in-flight 标志，`submitReview`/`dismissReview` 全程无按钮禁用。
- 影响：在途期间可再次点击 → 第二次确认 → 第二次 POST（停止任务、取消转存、提交/驳回复核均可重复）。

### P2-22 `loadDiscover()` 只有布尔互斥，无请求代次
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/search.js:440-470`（仅 `DISC_LOADING` 布尔，`search.js:442/455/469`；`search.js:426-439` 的 `setDiscoverMedia`/`setDiscoverKind` 先清空 `#discoverGrid` 再调 `loadDiscover()`；缓存键 `_ck` 在 `search.js:444` await 之前算好）。
- 触发条件：上一次请求仍在飞时切换 kind/media。
- 影响：`search.js:442` 直接 return → 网格被清空且不再发请求，页面空白需用户再点一次；老响应返回后在 `search.js:460-464` 把**旧 kind 的条目**写进新 kind 的 `DISC_ITEMS` 并渲染到新 tab 下；缓存写的是旧 key（`search.js:463`）。

### P2-23 search.js 其它
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/search.js:367-371`（`manualShare` 的 `onAction` 是 async 回调，内部 `api('/api/pan/transfer', …)` 无 try/catch）；`search.js:325-335`（`stopTransferJob` 无二次确认）；`search.js:401-409`（`hlTitle` 先 `esc(t)` 再用 `esc(kw)` 构造正则替换，kw 含 `&`/`<` 时会在已转义文本的实体内部匹配）；`search.js:232-246`（`searchMagnet` 有 `MAGNET_REQ` 守卫但无 AbortController）；`search.js:86-102`（`doSearch` 的 TMDB 查询无代次守卫，仅靠 `setBusy` 单按钮防重）；`search.js:483-496`（`openDiscDetail` 无代次，靠 `search.js:490` `if (!w) return;` 收口）。
- 影响：转存失败时 Promise 未捕获、无 toast；停止转存无确认；高亮错位（无 XSS）；旧请求仍占连接；快速切换时旧响应可能覆盖新结果。

### P2-24 media.js 写操作与缓存键
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/media.js:212-223`（`cloudRename` promptDialog 后 POST，无 setBusy / 无 in-flight）；`media.js:204-211`（`cloudMkdir` 无 confirmDialog、无 setBusy、无 in-flight）；`media.js:85-96`（`Cache.get('media', 3600000)` / `Cache.set('media', {items, total})`（`media.js:87/108`）**不区分 `FEINIU_LIB.guid` 也不含搜索词 `q`**，`q` 在 `media.js:98` 才读取；`media.js:108` 只在 `!more` 时写缓存）；`media.js:52`（每次 `loadFeiniuLibs()` 都 `openFeiniuLib('all','全部',…)`）；`media.js:12-25`（`setMediaMode` 切模式时不 abort 另一侧，`LIB_CTRL`/`CLOUD_CTRL` 互不取消）。
- 影响：重命名可重复提交，连点 `cloudMkdir` 会建两个同名文件夹；`openFeiniuLib`（`media.js:63`）清空 `FEINIU_ITEMS` 后 `loadFeiniuItems(false)` 命中 `!FEINIU_ITEMS.length` → 先把**上一个媒体库/上一次搜索**的条目渲染出来再整体替换；「加载更多」的页永不进缓存；用户选中的库被重置；两路请求可同时在途（各自写独立容器，无串台）。

### P2-25 media.js 插值与全局 `event`
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/media.js:142`（`x.number_of_seasons`）、`media.js:151`（`d.number_of_seasons`）、`media.js:157`（`s.episode_count`）以裸值插进 innerHTML，而同行 `int(x.number_of_episodes)` 反而做了强制转换；`media.js:138` / `media.js:153`（`src="${esc(x.poster)}"` / `src="${esc(d.poster)}"`，未做协议白名单）；`media.js:233-242`（`strmRun` 在 `media.js:234` 依赖非标准全局 `event`，`media.js:235/241` 仅在 `btn.tagName === 'BUTTON'` 时 setBusy）；`media.js:157-158`（`s.episodes.map(...)` 未判空）。
- 影响：数值字段依赖后端返回数值类型（「未实测」后端字段类型）；img src 不执行 `javascript:`（`esc` 已转义引号），仅缺协议白名单；`strmRun` 跨浏览器行为不确定（「未实测」）；`s.episodes` 缺失时抛 TypeError，但被 `media.js:165` 捕获并 toast，不会白屏。

### P2-26 organize.js 轮询、缓存与选中集
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/organize.js:119-135`（`orgPoll` 在 `organize.js:120` 清旧 `ORG.timer` 后新建，但上一轮仍在 await 中的 tick 返回后会在 `organize.js:129` `clearInterval(ORG.timer)` **停掉新一轮轮询**，并用旧响应执行 `organize.js:131-132`；`organize.js:126` timeout 12000 vs 间隔 3000，无 in-flight 守卫）；`organize.js:99-117`（`loadOrganize` 无代次守卫，`organize.js:110` `ORG.audit = r || {}` 可被较旧响应覆盖；`organize.js:100` 缓存无 TTL）；`organize.js:137-144`（`orgSelectAll(true)` 把 `orgFiltered()` 并入 `ORG.sel`，而 `orgSetCat`/`orgSearch`/`orgSetIssues` 只重绘不清理 `ORG.sel`）；`organize.js:161`（`x.plans.slice(0, 80)` 静默截断）；`organize.js:225-234`（`orgOverride` 无 confirmDialog、无 setBusy、无 in-flight）；`organize.js:250-260`（`orgRollback` 有 confirmDialog 但无 setBusy / 无 in-flight）。
- 影响：新一轮轮询被旧 tick 停掉、状态被旧响应覆盖；「已选 N 条」（`organize.js:86`）包含当前筛选下**不可见**的条目，`orgApply`/`orgPreview` 会对用户看不到的条目执行；预演结果截断到 80 行无提示；覆盖与回滚可重复提交。

### P2-27 settings.js 加载与写操作
- 证据：`/vol3/1000/code/movies/fpk/app/static/js/pages/settings.js:97-148`（`settings.js:145` 并发触发 8 个子加载器，**无代次守卫**；各子加载器在开头抓 `const b = $('#srcbody')` 等节点（`settings.js:199/211/220/239/266/286/328`））；`settings.js:145-146`（`loadCats()` 在 `initSetDirty()`（`settings.js:356-362`）之前调用但异步返回，其注入 `#catbody` 的 `data-cat` 输入框（`settings.js:269`）在 `initSetDirty` 跑完之后才出现）；`settings.js:149-164`（`saveSet` 在 `settings.js:157` setBusy 后于 `settings.js:162` 调 `loadSet()` 重建 DOM，`#setSaveBtn`（`settings.js:144`）被换成新的未禁用按钮）；`settings.js:165-169`（`restartApp` 有 confirmDialog 但无 setBusy / 无 in-flight）；`settings.js:193-197` / `settings.js:206-209`（`toggleAutoSetting` / `toggleSource` 无 confirmDialog、无 setBusy、无 in-flight；`toggleSource` 的按钮由 `settings.js:203` 内联渲染，值在渲染时固定）；`settings.js:313-325`（`resetToken` 依赖 `window.__TOKEN`，该变量只由 `loadToken()`（`settings.js:301`）在用户点过「显示令牌」后填充）；`settings.js:74`（`ADV_CONNECT` 含 `JIAOFU_BASE`，而 `SET_META`（`settings.js:2-71`）无该键）。
- 影响：保存后再次 `loadSet()` 时，在途加载器写入已脱离 DOM 的旧节点，新卡片永久停在「加载中…」；分类路径输入框**永远不触发「● 未保存更改」标记**（`settings.js:352-355`）；保存成功后可立即再次点击；重启可重复提交；开关类操作可重复 POST；未点过「显示令牌」时 reset 发空令牌头（后端 `/vol3/1000/code/movies/fpk/app/api/settings.py:348-356` 会 403）；界面直接显示裸键名 `JIAOFU_BASE`。

---

## 三、已确认无问题的模块 / 路径

- **转义与 XSS（除上文列出的条目外）**：`/vol3/1000/code/movies/fpk/app/static/js/api.js:73-78` 的 `esc`/`attr` 同时转义 `& < > " '` 且对数字安全（`String()` 转换）；`api.js:104-115 badge()`、`api.js:140-151 jobsTable()`（`Number(j.id)` + 全字段 `esc`）、`ui.js:200-227 stateView()`（全部 `esc`）、`ui.js:47-50 openDrawer`（标题 `esc`，body 由调用方负责且各调用方均已转义）、`ui.js:93-98 openDialog`（标题/消息/按钮/输入值全 `esc`）、`boot.js:130-148 renderNotif`（`esc` + `int`）、`boot.js:216-218 renderCmdk`（`esc`）、`subs.js:160/175/180/181/182/194`（`attr`/`esc`/`attrJS`）、`subs.js:661-718`（`epChips`/`planTmdbInfo`/`planSeasons`/`renderPlan` 全 `esc`/`attr`）、`subs.js:929-955`（`.mlive` patch 走 `esc(pgLabel(pg))`）、`subs.js:1166-1173 offerUndo`（label `esc`）、`tasks.js:219-263` 行渲染（`esc`/`Number`，`tasks.js:226/230/236/253`）、`tasks.js:359-416`（`metricCards`/`barChart`/`rankTable`/`missingChips`/`chanTable`/`rawBlock` 全 `esc`，`tasks.js:201/371` 的 `b.color` 来自静态表或常量兜底）、`tasks.js:465`（`j.target` 有 `/^(https?:|magnet:|ed2k:|thunder:)/i` 白名单）、`tasks.js:473`（`_dest` 取自固定集合）、`search.js:20-23/24/28-30/68-79/208-220/473-482/497-522`（文本字段全 `esc`/`attr`）、`search.js:275/284-286/379-382`（表单值 `attr`/`esc`）、`search.js:305-317`（jobId 经 `Number()`）、`search.js:511`（`url(\'' + attr(bg) + '\')`，`attr` 已转义单引号）、`media.js:50-51/137/139/141/142/174/194`（`esc`/`attr`/`attrJS`/`fmtSize`/`int`）、`organize.js:63-76/156-162/207-222`（全 `esc`/`attr`/`Number`/`attrJS`）、`organize.js:257`（`r.errors.join('; ')` 传给 `toast()`，`api.js:67` 用 `textContent`）、`reap.js:14/31`（`reapStat` 的 label/value 均 `esc`）、`settings.js:83-94 setInput`（label/desc/value/placeholder/data-key/option 全 `esc`）、`settings.js:214/224-234/246-248/269/292-300`（动态字段全 `esc`/`attr`/`Number`）、`settings.js:147`（失败提示 `esc(e.message)`）、`settings.js:245`（`threshold_gb`/`interval_h` 未转义，但后端 `/vol3/1000/code/movies/fpk/app/services/xunlei_trash.py:179-180` 已 `_cfg_int` 强制 int，**无 XSS**）、`dash.js:71`（`label` 后端为 `strftime("%m-%d")`，**当前不可利用**）。
- **请求代次与取消（做得好）**：`/vol3/1000/code/movies/fpk/app/static/js/pages/subs.js:360-454 loadSubs()`（`my = ++SUB_REQ`，在 `subs.js:380/408/415/418/426/430/435/443/450` 全程判代次，旧请求 `subs.js:371` `SUB_CTRL.abort()`；meta 分块 CHUNK=8 / `_POOL=5`，`subs.js:404-422` worker，`subs.js:428-440` 最多 6 次×2.5s 重拉）；`/vol3/1000/code/movies/fpk/app/static/js/pages/media.js:9-10/32-59/75-124/176-197`（`LIB_REQ`/`ITEM_REQ`/`CLOUD_REQ` 三套独立代次 + AbortController，`media.js:46/55/102/120/186/193` 守卫，`media.js:54/119/192` 的 `AbortError` 早退不会吞掉超时提示——`api.js:37` 超时抛 `Error`、`api.js:38` 外部取消才抛 `AbortError`）；`/vol3/1000/code/movies/fpk/app/static/js/pages/tasks.js:324-350 loadTasks()`（`my = ++TASK_REQ` + `tasks.js:330` `TASK_CTRL.abort()`）；`/vol3/1000/code/movies/fpk/app/static/js/pages/search.js:232-246 searchMagnet`（`MAGNET_REQ` 守卫）。
- **抽屉/对话框生命周期**：`/vol3/1000/code/movies/fpk/app/static/js/ui.js:40-66` / `ui.js:67-78`（mask 元素整体 `remove()`，`ui.js:71-72` 220ms 定时器带 `d.parentNode` 判空；`ui.js:56-60` 的 `_drawerKey` 在 `ui.js:75` 正确 `removeEventListener`）→ **`subs.js:629`、`subs.js:848`、`organize.js` 等往 `#drawerMask` 追加的监听随元素回收，不构成监听器泄漏**；`ui.js:82-130 openDialog`（`ui.js:104-116` `done` 幂等 + key 监听移除 + `appWasInert` 还原 + 焦点恢复，`ui.js:117-120` Escape 与 Tab 焦点陷阱，`ui.js:85` 保证不会有两个未决对话框）；`ui.js:30-35 setAppInert`（mask 是 `body` 直接子元素，不在 `.app` 内，inert 生效正确）。
- **路径前缀**：`/vol3/1000/code/movies/fpk/app/static/js/api.js:6`（`BASE` 由 `location.pathname.startsWith('/app/')` 推导）与 `/vol3/1000/code/movies/fpk/app/static/index.html:10`（`window.__P`）口径一致；`boot.js:249`、`organize.js:4-8 orgExport` 均已用 `BASE`；未发现硬编码绝对/根相对路径。
- **鉴权链路**：`api.js:16-62 api()` 不注入令牌头是正确的——后端 `/vol3/1000/code/movies/fpk/app/app.py:482-507` 走 `/__auth` + `Set-Cookie` 流程，浏览器请求凭 Cookie 鉴权；`settings.js:318` 的 `X-SubHub-Token` 与后端 `/vol3/1000/code/movies/fpk/app/api/settings.py:351-352` 一致。
- **后端契约（已核对一致）**：单条执行 `subs.js:726` 用 query `?apply=1`（与已知契约一致）；`subs.js:859` 批量走 body（见 P2-18，未实测）；审计条目 `id` 为字符串（`/vol3/1000/code/movies/fpk/app/services/library_audit.py:89-90,265` 的 sha1 hex），故 `organize.js:67/78` 的 `ORG.sel`（Set）与 `ck.dataset.id` 类型一致、勾选不会失效，后端 `/vol3/1000/code/movies/fpk/app/services/library_apply.py:101-103` 与 `/vol3/1000/code/movies/fpk/app/api/library.py:104` 均有 `str()` 兜底；通知 id 的双形态（int / `"j<job>"`）见 P1-01。
- **一次性全局监听（无泄漏）**：`subs.js:301`（`closeSubMenu`）、`subs.js:1194-1200`（`.more-wrap`）、`subs.js:961-964`（`subhub:runtime`）、`boot.js:37-40`（侧栏）、`boot.js:160-163`（通知面板）、`boot.js:191`（主题媒体查询）、`boot.js:235-238`（⌘K）均为页面生命周期内注册一次，未重复注册。
- **定时器有上限/有清理**：`reap.js:57`（600 次上限后 `clearInterval` + reject）、`subs.js:851` / `tasks.js` 相关 `finally` 复位、`settings.js:180-192 saveCycle`（1–168 校验 + `finally` 复位）、`api.js:69-70`（`toast` 单一定时器 `clearTimeout`）、`api.js:41-44`（`finally` 清 timeout + 移除外部 abort 监听）。
- **确认与撤销（做得好）**：`subs.js:785-790 panDel`（`confirmDialog` + 删除前 `snap` 快照 + `offerUndo`）、`subs.js:853-874 batchRun`（`confirmDialog` + setBusy）、`tasks.js:648-661 stopAllTransfer`（confirm 后 setBusy + `finally` 复位）、`media.js:226`（danger 确认）、`subs.js:1104-1115 importSubsFile`（`finally { inp.value = ''; }`）、`subs.js:156`（`if (!Object.keys(body).length) { toast('没有修改'); return; }`）。
- **输入校验**：`reap.js:8-10`（三参数均 `int()`）、`settings.js:180-192`（1–168）、`media.js:198-203`（`if (!x || !x.isDir) return` + `a.join('/') || '/123云盘/EMBY'` 兜底）、`media.js:219-220`（区分 `r.strm === 'failed'` 降级 warn toast）、`media.js:187`（`if (!r.success) throw new Error(r.error || '列目录失败')`）、`reap.js:74`（`if (r && r.ok === false)` 判业务失败）、`reap.js:87`（非 done 终态有 toast）。

---

## 四、说明与限制

- 全部结论基于源码静态阅读与前后端交叉核对；标注「未实测」的条目未在浏览器或真机中复现。
- 未执行任何写操作、未重启或停止服务、未调用任何 live 写接口；本次唯一写入的文件即本报告。
- 报告未包含纯风格问题；已知已修复项未重复列出。

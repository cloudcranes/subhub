# SubHub R4 审查 · 维度 R4-E：前端（app/static/js/** + app/static/index.html）

## 0. 能力选择与方法

- 能力选择（已执行，非「无匹配」）：`skill` 加载 `ov-experience-memory`；`mcp__openviking__find`（target `viking://~/memories/experiences`）+ `read` 两份经验 `viking://user/Alanmaster/memories/experiences/前端缺陷定级条件核对.md`、`viking://user/Alanmaster/memories/experiences/前端静态代码审查.md`。落实为两条硬约束：① XSS/类型类嫌疑必须先读后端生产端确认字段类型再定级；② 每个 `setInterval`/`setTimeout` 核对停止条件、代次/AbortController、句柄清理，有完整代次+abort+finally 的实现列入「已确认无问题」。
- 方法：只读。全量通读 `index.html`(307) 与 12 个 JS（`api.js` 178 / `boot.js` 349 / `ui.js` 233 / `cache.js` 56 / `pages/{dash 95, media 259, organize 278, reap 116, search 552, settings 417, subs 1271, tasks 742}`）；后端契约抽查 `app/api/{reap,library,settings,feiniu,xunlei,cloud,tasks,runtime,dashboard,subs,subs_run}.py`、`app/services/xunlei_trash.py`、`app/core/db.py`。
- 语法校验（只读）：`node --check` 对全部 12 个 JS 均 OK。
- **基线限制**：`/vol3/1000/code/movies/fpk` 不是 git 仓库（`git log` → `fatal: not a git repository`，无 `.git`），无法用 git 核对基线 `8fbefbf` 与 R3 修复区间 `8ba1cb5..8fbefbf`；R3 修复项按源码现状 + 后端单测（`app/tests/test_frontend_v2231.py`）交叉判定。
- 未做：未起浏览器/服务、未构建、未改任何文件、未动 live、未做 git 写操作。
- 证据等级：`[已核实]` = 本轮亲自读码/后端回包/grep 确认；`[静态推断]` = 未运行验证。

## 1. 结论

P0 × 0，P1 × 7，P2 × 33（合计 40，达上限）。无数据丢失/崩溃/可利用注入；P1 集中在**轮询生命周期**（跨抽屉串写、互相误杀定时器）、**reap 结果链路断裂**、**归档选择态丢失**、**任务页响应体积**与**渲染签名与后端意图相反**。

---

## 2. P1（功能缺陷 / 竞态 / 泄漏，按严重度）

### P1-1 任务详情轮询跨抽屉串写，且关闭抽屉不停轮询、无 in-flight 守卫

- 位置：`app/static/js/pages/tasks.js:507-527`（`jobStartPoll`），`:437`（`_JOB_TIMER/_JOB_DETAIL_ID` 声明），`:495`（`jobStopPoll`），`:693-694`（唯一调用 `jobStopPoll`+清 `_JOB_DETAIL_ID` 的地方是 `openReviewEditor`），`app/static/js/ui.js:67-78`（`closeDrawer` 不通知任何轮询）。
- 触发条件：任务详情抽屉打开且任务处于运行态（`:505 jobStartPoll`）→ 关闭抽屉 → 2.5s 内打开任意其它抽屉（订阅详情、批量预演、更多菜单等）。`:510` 每个 tick 重新 `document.querySelector('#drawerMask')`，`:511` 只判 `!mask || _JOB_DETAIL_ID!==id`，`closeDrawer` 从不清 `_JOB_DETAIL_ID`。
- 后果：新抽屉的 `.drawer-body`（`:519-520`）与最后一个 `.form-actions`（`:521-522`）被任务详情 HTML 覆盖，用户在订阅详情里看到任务内容且 footer 按钮被替换；同时 `:523` 在非任务页调用 `renderTasks()` 重绘任务表。另：间隔 2500ms / `timeout:12000`，**无 in-flight 守卫**，慢响应时最多叠加约 5 个并发 `/api/jobs/<id>`；每 2.5s 重写 body 还会重置抽屉滚动位置与 `<details class="raw-details">`（`:433`）展开态。
- 证据：[已核实]（读码 + grep 确认 `_JOB_DETAIL_ID`/`jobStopPoll` 全部调用点仅 tasks.js:495/501/502/508/511/524/693/694）。
- 建议：`ui.js` `closeDrawer` 派发 `subhub:drawer-closed`（或导出一个 onClose 钩子），tasks.js 监听后 `jobStopPoll(); _JOB_DETAIL_ID=null`；tick 内改为校验 `mask.dataset.owner === 'job:'+id`（`openDrawer` 时写入）；加 in-flight 布尔/计数守卫。

### P1-2 整理页两个轮询共用 `ORG.timer`，互相误杀

- 位置：`app/static/js/pages/organize.js:122-142`（`orgPoll`：`:123` 先 `clearInterval(ORG.timer)`、`:127` `_gen=++ORG.pollGen`、`:133` 只校验 pollGen、`:136` 终态 `clearInterval(ORG.timer); ORG.timer=0`）与 `:198-218`（`orgPollApply`：`:201` `clearInterval(ORG.timer)` 后新建、`:202` 只有 `_inflight` 布尔、`:210` 终态 `clearInterval(ORG.timer); ORG.timer=null`、`:212-214` 再触发 `loadOrganize`+`loadOrgManifests`）。
- 触发条件：审计扫描运行中（timer A，tick 在途）→ 用户点「执行选中」→ `orgApply`（`:193`）→ `orgPollApply` 覆盖 `ORG.timer` 为 timer B → timer A 的在途 tick 返回终态 → `:136` 清掉 timer B。反向同理（apply 的 tick 会杀审计轮询）。
- 后果：整理任务的完成 toast（`:211`）与审计结果刷新丢失，`#orgJob` 停在「审计任务 #N 运行中…」（`:129/:137`）；同一时刻只能有一个轮询，第二个任务实际无人跟踪。
- 证据：[已核实]（两个函数读写同一个 `ORG.timer`，均无「timer 身份」校验）。
- 建议：拆成 `ORG.auditTimer` / `ORG.applyTimer`；或 tick 内 `const my=ORG.timer` 并在清理前判断 `ORG.timer===my`。

### P1-3 清理页「扫描」「预演」结果在前端不可达，功能实际不可用

- 位置：`app/static/js/pages/reap.js:33-44`（`reapRun`），`:45-51`（`reapScan`），`:52-57`（`reapPreview`）；后端 `app/api/reap.py:243-254`、`:304-305`、`:260-280`、`:39-93`。
- 触发条件：点「扫描」或「预演」。
- 后果：后端返回 `{"ok":True,"async":True,"job":jid,"status":"running","out":"已提交后台扫描任务(job N)，可在任务列表查看进度，结果用 /api/reap/result 分页读取"}`，真实输出按行存内存表 `_RESULTS`（`reap.py:77-93`），只能经 `GET /api/reap/result?job=<jid>`（`:260-280`）分页读；`reapRun` 只取 `r.out || r.error`（`:38`）直接显示，不读 `r.job`、不轮询，全站 grep 确认前端**无任何** `/api/reap/result` 调用。用户只看到一句「结果用 /api/reap/result 分页读取」，`renderReapStats`（`:15-32`）因文本既无 JSON 也无「计划/执行 N 项，释放 X」而留空（`:40` 先清空）——而预演是「执行清理」前唯一的安全确认。
- 证据：[已核实]（前端 reap.js + 后端 reap.py + grep）。
- 建议：`reapScan`/`reapPreview` 改走已实现的 `reapAsync`（`:75-96`），或拿 `r.job` 后按 `offset/limit` 分页拉全量行再 `reapOut` + `renderReapStats`。

### P1-4 「执行清理」「清空回收站」结果被截断为 300 字符尾部，统计卡空白

- 位置：`app/static/js/pages/reap.js:90`（`out=(j.result&&(j.result.out||j.result.error))||j.message`）、`:93`（`renderReapStats(out)`）；后端 `app/api/reap.py:60-63`。
- 触发条件：清理/清空任务完成。
- 后果：后端 job message 为 `(out or error)[-300:]`（`:60-61`），detail 只有 `{"ok","result_lines","error"}`（`:62-63`，**无 `out`**）→ `j.result.out` undefined、成功时 `error` 为空串 → 回落 `j.message` 尾部 300 字符。输出开头（计划/释放统计）丢失，统计卡匹配不到 JSON/正则而空白；完整结果仍需 `/api/reap/result`（前端未用）。
- 证据：[已核实]。
- 建议：终态后按 `j.result.result_lines` 分页拉 `/api/reap/result` 拼接完整输出再渲染。

### P1-5 `loadSubs` 选择态对齐静默清掉「已归档」勾选，归档批量删除/启用漏项

- 位置：`app/static/js/pages/subs.js:390`（`_alive = new Set(SUBS.map(x=>int(x.id)))`，`SUBS` 只含 `archived!==1`，`:387`）、`:1036-1050`（`batchDelete`，`:1040-1043` snaps 明确覆盖 `SUBS`+`SUBARCH`）。
- 触发条件：在「已归档」筛选下勾选若干订阅 → 任一 `loadSubs()`（M-06 运行结束回调 `:994-999`、停止后刷新 `:788`、批量操作后 `:1029`、runtime 结束回调）→ 选择被清空。
- 后果：随后点「删除」只提示「请先选择订阅」（`:1037`）或删掉的是另一批；归档订阅的批量启用/停用同样漏项。
- 证据：[已核实]。
- 建议：`_alive` 用 `SUBS.concat(SUBARCH)` 的 id 集合。

### P1-6 `/api/tasks` 未做 detail 瘦身，任务页单页可达数 MB

- 位置：`app/api/tasks.py:130-146`（`GET /api/tasks` 直接 `db.list_jobs`，未过 `_slim_job`）vs `:91-103`（`GET /api/jobs` 有 `[_slim_job(j) ...]`）与 `:64-88`（`_HEAVY_DETAIL_KINDS={"subs_batch_plan"}`，注释自陈「单行可达上百 KB…避免任务中心一次拉 100 行就产生数 MB 响应」）；前端 `app/static/js/pages/tasks.js:349`（`/api/tasks?limit=50`，timeout 20000）。
- 触发条件：存在 `subs_batch_plan` 任务时打开任务页或点「加载更多」。
- 后果：单页可能数 MB，JSON 解析与整表渲染卡顿；超时走 `loadTasks` 失败分支（`:362-366`）清空签名并显示错误态。
- 证据：[已核实]。
- 建议：`/api/tasks` 与 `/api/jobs` 统一 `[_slim_job(j) for j in jobs]`（前端 `renderTasks` 只用摘要字段）。

### P1-7 渲染签名用 `message.length`，与后端 D-16「同长度内容变化也要刷新」相反

- 位置：`app/static/js/pages/tasks.js:216-223`（签名 `id:status:message.length:review|ts|rename_failed|channels|moved/total`）、`:224`（相同即早退）；后端 `app/api/runtime.py:105-121`（`_jobs_sig` 刻意用 message 的 md5 前 10 位，注释：「message 取内容摘要而非长度：同长度的内容变化也能触发 D-16 刷新」），单测 `app/tests/test_frontend_v2231.py:122-131 test_jobs_sig_same_length_message_differs`；触发链 `tasks.js:11-21`。
- 触发条件：任务 message 内容变化但长度不变（如等长文案替换、错误详情换成等长文本）。
- 后果：后端 `jobs_sig` 变化 → `boot.js:316-331` 派发 `subhub:runtime` → `loadTasks(true)` 拉回新数据 → `renderTasks` 早退 → 列表与统计卡永久显示旧 message（必须手动刷新）。
- 证据：[已核实]。
- 建议：签名改用内容摘要（djb2 前 8 位）或直接并入后端 `jobs_sig`。

---

## 3. P2（按严重度，共 33 条）

| # | 位置 | 触发条件 → 后果 | 证据 |
|---|---|---|---|
| P2-1 | `app/static/js/pages/subs.js:128-140`（`subFilterMatch`，`:129` archived / `:130` disabled 在 `:131` SUBQ 判断**之前** return） | 「已归档」「已停用」筛选下输入搜索词 → 搜索框完全失效，列表不变 | [已核实] |
| P2-2 | `app/static/js/pages/subs.js:752-780`（`:773` 置「运行中…」+disabled，`:779` finally 无条件 `setBusy(btn,false)` 并 `delete window._RUNNING_SUBS[id]`） | 启动订阅成功后 → 「运行中…」禁用态被立刻撤销、in-flight 守卫被清，可再次点击重复启动（P2-12 意图失效） | [已核实] |
| P2-3 | `app/static/js/pages/subs.js:781-793`（成功路径只 `:788 setTimeout(loadSubs,800)`，仅 catch 分支 `:791` 复位） | 从订阅详情抽屉 footer 点「停止」→ 按钮永久停在「停止中…」禁用态，直到抽屉关闭/重绘 | [已核实] |
| P2-4 | `app/static/js/pages/subs.js:1036-1050`（`:1047` 仅 `r.ok!==false && deleted>=选中数` 才 `offerUndo`）+ `subBatch:1028`（`'ok'` 样式 toast）+ `app/api/subs_run.py:322-336`（只回 `{"ok":True,"deleted":n}`，无失败 id 列表） | 批量删除部分成功 → 既无撤销也无失败项清单，仍以成功样式提示「已删除 N 个」，用户不知道哪些没删 | [已核实] |
| P2-5 | `app/static/js/pages/subs.js:1238-1252`（`_UNDO_DATA` 单例，6s 自动隐藏） | 连续两次删除 → 第二次 `offerUndo` 覆盖第一次，第一次删除失去撤销机会 | [已核实] |
| P2-6 | `app/static/js/pages/settings.js:98-153`（`:150` 一次触发 8 个子加载器；`:176/:181/:208/:224/:233/:252/:279/:352` 均在 await **前**捕获元素；`:167` 保存后重建 `#setbody`） | 点「保存修改」时 `/api/settings/categories` 或 `/api/xunlei/status` 仍在途 → 旧响应写入已脱离 DOM 的旧节点，`#catbody/#xlbody/#xltrashbody/#statusbody/#srcbody` 永久停在「加载中…」，只能手动重新加载；`loadAuth:351-364` 混合模式（await 后重查 DOM）会短暂把过期认证状态写进新 DOM | [已核实] |
| P2-7 | `app/static/js/pages/settings.js:154-169`（成功后 `:167 loadSet()` 全量重建 `:105-149` innerHTML） | 展开高级设置改任一字段后保存 → `<details id="set-advanced">`（`:139`）展开态、滚动位置、焦点、`#setDirty` 全部重置 | [已核实] |
| P2-8 | `app/static/js/pages/settings.js:264-277`（`clearXunleiTrash` 无 in-flight 守卫，`:266` 先 await 再 `:270 setBusy`） | 连点两次「立即清洗回收站」→ 走两次确认并 POST 两次 `/api/xunlei/trash/clear`（`app/api/xunlei.py:243-249` 直接执行，未见幂等键） | [已核实]；幂等性 [静态推断] |
| P2-9 | `app/static/js/pages/settings.js:255-261`（不读 `local_ok`；后端 `app/services/xunlei_trash.py:162-184` 本机不可用时仍 `ok:True`、quota/count 全 0、不写 `last_error`） | 本机迅雷 API 异常 → 卡片显示「0.00 GB · 列表 0 项 · 云盘已用 0.00 TB / 0.00 TB」，无任何降级提示，被误认为回收站已清空 | [已核实] |
| P2-10 | `app/static/js/pages/organize.js:130-141`（tick 无 in-flight，间隔 3000ms / `timeout:12000`）、`:99-120`（`loadOrganize` 只代次丢弃不 abort） | 审计任务慢响应 → 最多叠加约 4 个并发 `/api/jobs/<jid>`；离开页面后在途 `/api/library/audit` 仍跑完 | [已核实] |
| P2-11 | `app/static/js/pages/organize.js:243-252`（`orgOverride`）、`:268-278`（`orgRollback`，`timeout:60000`）无 in-flight 守卫 | 连点两次「回滚」→ 发两次 `/api/library/audit/rollback` | [已核实] |
| P2-12 | `app/static/js/pages/reap.js:59-74`（`_pollReapJob` 无 in-flight，间隔 2000ms / `timeout:8000`；`n>600` 才停） | 慢响应 → 最多约 4 个并发；切页后仍轮询至终态或约 20 分钟（`reapOut` 有 `if(o)` 保护不崩） | [已核实] |
| P2-13 | `app/static/js/pages/reap.js:45-57`（`_reapScanBusy`）vs `:97-116`（`_reapBusy`） | 扫描/预演与执行/清空可同时在途，两者都写 `#reapout`/`#reapstats`（`:33-44`、`:75-96`）→ 输出与统计卡互相覆盖，用户看到后完成者的结果 | [已核实] |
| P2-14 | `app/static/js/pages/subs.js:407-447`（5 路并发 meta 池，`:447` catch 把全部订阅标 `_metaFailed=true`） | 任一 worker 抛错 → `Promise.all` 立即 reject，其余在途 worker 仍 `_applyMetaChunk`+`renderSubs`（无失败标志），与随后到达的成功分块冲突；离开页面不 abort meta 请求 | [已核实] |
| P2-15 | `app/static/js/pages/subs.js:141-143`（`cnt.all = SUBS.length + SUBARCH.length`）vs `:232`（「全部」只渲染 `SUBS`，归档走 `SUBARCH.slice()`） | 「全部」chip 数字比列表条数多（含归档） | [已核实] |
| P2-16 | `app/static/js/pages/subs.js:249`（先 `cards.innerHTML=''`）+ `:219-230`（`paintSubCards` rAF 每块 24 张） | 订阅卡片多时 → 分块期间卡片区空白、布局抖动 | [已核实] |
| P2-17 | `app/static/js/pages/subs.js:18`（`SUBDENS='compact'` 硬编码从不读取）+ `:1254-1262`（`setSubDensity` 写 `subhub.density`） | 切换密度设置 → 无任何效果（死代码） | [已核实] |
| P2-18 | `app/static/js/pages/subs.js:896-903`（`window._bpMaskCleanup`） | `openDrawer`（`app/static/js/ui.js:40-66`）每次新建 `#drawerMask` 不复用 → 该解绑逻辑为 dead code，注释与实现不符 | [已核实] |
| P2-19 | `app/static/js/pages/subs.js:658-659`（`_st.cleanup` 赋值后从未调用） | `panPlan` 收尾清理逻辑 dead code | [已核实] |
| P2-20 | `app/static/js/pages/search.js:236-250`（`searchMagnet` 的 `finally` 无条件 `setBusy(btn,false)`，与 `doSearch:105` 条件复位不一致） | 连续两次搜索 → 旧请求的 finally 复位新请求的按钮态（新请求进行中按钮已可点） | [已核实] |
| P2-21 | `app/static/js/pages/search.js:187-211`（`transShare`/`doTransfer` 无 in-flight 守卫，`setBusy` 只禁用当前按钮） | 连点「转存」→ 重复提交转存（幂等性取决于后端） | [已核实] |
| P2-22 | `app/static/js/pages/search.js:452-481`（`:476` 空数据 `stateView(g,{empty})`） | 刷新返回空 → 覆盖已渲染的缓存/追加内容 | [已核实] |
| P2-23 | `app/static/js/pages/tasks.js:228-272`（签名变化即整表 `innerHTML` 重建） | 任务状态频繁变化 → 长列表滚动位置、焦点、展开态丢失 | [已核实] |
| P2-24 | `app/static/js/pages/tasks.js:362-366`（仅 `!silent` 才 toast/`stateView(error)`） | 运行态驱动的 silent 刷新失败 → 列表长期陈旧且无任何错误指示 | [已核实] |
| P2-25 | `app/static/js/pages/tasks.js:496-499`（找不到时 `await loadTasks(true)` 后仍只在首屏查找，`TASK_PAGE_SIZE=50`） | 打开 50 条之外的任务 → 永远打不开，只 toast「任务不在当前列表，请刷新」 | [已核实] |
| P2-26 | `app/static/js/boot.js:88-91`(15s)、`:182-183`(20s)、`:312-313`(30s)、`:348-349`(1.5s) | 四个全局 `setInterval` 从不 `clearInterval` → 切页/离开后仍持续请求（`_RT_INFLIGHT` 守卫完整不叠加） | [已核实] |
| P2-27 | `app/static/js/boot.js:30`（`scrollTo({top:0,behavior:'smooth'})`）、`app/static/js/pages/settings.js:413-417`（`scrollIntoView({behavior:'smooth'})`） | 系统开启「减少动态效果」→ 仍执行平滑滚动 | [已核实] |
| P2-28 | `app/static/js/api.js:135-148`（`ago()` 用 `new Date(String(s).replace(' ','T'))`）vs 后端 `app/core/db.py:1406-1410`、`app/api/dashboard.py:173`（`time.strftime(..., time.localtime(...))` 本地时间文本、无时区） | 浏览器与服务器时区不同 → 「x 分钟前」与绝对时间均偏移；服务器时钟超前时 `Math.max(0,…)` 显示「0 秒前」（同区部署无影响） | [已核实] |
| P2-29 | `app/static/js/boot.js:110-126`（`loadNotif` 的 `catch(e){}` 静默）、`:117-121`（`_NOTIF_SEEN` 达 2000 后整体重置） | 401/网络失败 → 通知面板无错误态；长时间运行后可能重复提示已读通知 | [已核实] |
| P2-30 | `app/static/js/boot.js:213-230`（`_cmdkBuild` 对 `x.name` 直接 `.toLowerCase()`） | `name` 非字符串 → 抛 TypeError 打断命令面板构建（后端为字符串） | [已核实]；类型 [静态推断] |
| P2-31 | `app/static/js/pages/media.js:88-99` + `:111-112`（缓存命中先渲染，随后空结果 `stateView(empty)` 覆盖）；`:148-168`（`openFeiniuItem` 无 in-flight） | 库条目刷新返回空 → 已渲染缓存被清成空态；连点两条 → 两次请求、后到者覆盖抽屉 | [已核实] |
| P2-32 | `app/static/js/api.js:163-178`（`:176` 用 `btn.innerHTML=btn._html` 还原） | 按钮子元素上用 `addEventListener` 绑定的监听在 busy 结束后丢失（当前多用内联 onclick，影响有限） | [已核实] |
| P2-33 | `app/static/index.html`（无 `<link rel="icon">`）；`app/static/js/pages/subs.js:243-245,1075`（引用 `#subDenStd/#subDenCmp/#addSubTitle`） | 每次加载产生 favicon 404 噪音；上述 id 在 index.html 中不存在（有 `if` 保护，死代码） | [已核实] |

---

## 4. 已确认无问题

**静态资源与缓存**：`app/static/index.html:13` `var V='2.32.3'`，`:15-20` 全部 css/js 带 `?v='+V` 且 `e.async=false` 保序加载 → 缓存 busting 有效，升级后不会拿旧 js 配新后端；`app/static/js/cache.js:3-12` 版本前缀、`:16-23` 启动清理旧版本键、`:35-40` 配额失败 `prune()` 重试、`:42-54` 按时间删半 → 无无限增长。

**D5 路由别名（无回归）**：`app/static/js/boot.js:4-13` `PAGE_ALIASES` 无键与 `PAGE_IDS`（`:2`）重名 → 无遮蔽真页面名、无别名循环；`showPage:17` 开头归一、`:18` 非法落 dash、`:20-21` 导航与移动导航高亮含 `aria-current`、`:24-26` 标题/副标题/`document.title`、`:27-28` loader 全部按归一后 `t` 同步；`app/static/js/ui.js:9-12` `goPage` 只写 `location.hash`（不归一 → 手输 `#/down` 时 hash 保持别名但页面显示正确），刷新仍归一正确，前进/后退由 `boot.js:52` `hashchange` 正常驱动。

**E-1（tasks.js `loadTasks`）**：`tasks.js:339` `++TASK_REQ`、`:341` `window._taskListGen++`、`:346` `TASK_CTRL.abort()`、成功分支 `:350` 代次早退、`:359-360` AbortError/代次早退、`:362` 失败清 `_TASK_SIG=''`、`:363-366` 仅 `!silent` 才 toast+`stateView(error,retry)` → 无每轮全量重绘、无滚动/焦点丢失（silent 失败不改 DOM），签名清空保证下次成功必重绘。

**E-5（api.js）**：`api.js:16-72` 自建 AbortController + 超时 timer（`:21-24`）、外部 signal 双向绑定与已 aborted 处理（`:26-29`）、body 读取纳入超时窗口（`:34-44`）、catch 区分 AbortError/超时/读取失败/网络失败（`:45-51`）、finally `clearTimeout`+`removeEventListener`（`:52-55`）、非 JSON 抛可读错误（`:56-61`）、401/403 优先取后端 `error`（`:62-70`）→ 无连接泄漏、无未 abort 分支、超时与网络错误文案可区分、重接口各自传 30000/60000 不误超时。

**E-4（subs.js `batchDelete` / `offerUndo`）**：`subs.js:1238-1252` `undoPayload` 已含 `archived` 与 `enabled`，且后端创建/更新接口确实接受（`app/api/subs.py:678,727-737`）→ 撤销载荷契约成立；残留缺口见 P2-4/P2-5。

**R3 P2 守卫复核（全部边界完整）**：P2-01 `boot.js:332-347`（`_RT_INFLIGHT` + `timeout:4000` + finally 复位，无叠加）；P2-02 `boot.js:265-279`（`setFan` 剥 `"`/`\`/`)`/换行后再拼 `url("…")`，8s AbortController，then/catch 双分支 `clearTimeout`）；P2-13 `subs.js:844-907`（`batchPlan` `_BP_GEN` 在 await 前 `:867` 与后 `:873` 双点校验，无串写）；P2-19/P2-20 `tasks.js:216-223`（签名含 detail/review/ts）、`:606-614`（`_paintJobRow` 保留 `.jdur`）、`:615-630`（`_markJobStopping` 就地更新）；P2-22 `search.js:445-481`（`DISC_GEN` + `DISC_LOADING` 互斥 + 三点校验）；P2-23 `search.js:405-414`（`hlTitle` 先转义正则元字符再 split 逐段 `esc`，catch 兜底 `esc(raw)` → `<mark>` 不嵌套、无 ReDoS 放大）；P2-24 `media.js:86`（缓存键 `'media:'+guid+':'+q`）；P2-26 `organize.js:99-120/122-142`（`loadGen` 双点校验、`pollGen` + tick 内「不 clearInterval 避免误停新一轮」逻辑正确）；P2-27 `settings.js:198-299`（各写操作 in-flight + finally）、`:402-412`（`wireSetDirty` 用 `_dirtyWired/_dirtyInputWired` 幂等，`loadCats:285` 对异步重建节点补绑）。

**代次 + abort + finally 完备的加载器（不报）**：`media.js:32-59/61-71/75-126/178-199`、`search.js:86-106/134-169/236-250/445-481`、`dash.js:9-33`（`_dashGen` + 缓存降级）、`subs.js:363-457`（`SUB_REQ` + 旧 ctrl abort + 9 处代次校验）、`:317-343`（`_posterGen`）、`:219-230`（`SUB_PAINT` + rAF）、`:609-693`（`panPlan` busy+代次+`$('#ppHint')` 存在性校验）、`tasks.js:274-294`（`taskMore`）、`:631-648`（`jobStop`）、`:713-734`（`submitReview`）、`ui.js:142-196`（`showPreview` `_myBody` + `_alive()` 身份锁定，三个返回点均校验，无串写）、`organize.js:175-196`（`orgApply` 双检）、`reap.js:97-116`（`reapApply`/`reapPurge` `_reapBusy` 双检）。

**XSS / 注入面**：全部 `innerHTML` 拼接点远端字段均经 `esc`/`attr`/`attrJS`（`api.js:83-88` 覆盖 `& < > " '`，`attr=esc`；`subs.js:258-268` `attrJS` 额外转义 `\` `'` CR LF U+2028 U+2029，用于 `onclick="toggleCat('…')"`/`panDel(id,'…')`）；`api.js:150-161` `jobsTable` id 数值化；`boot.js:234-236` cmdk label/hint 走 `esc`；`boot.js:265` fanart URL 剥引号；`search.js:494-507` 用 `attr` 拼 `style="background-image:url('…')"` 与 `img src`；`reap.js:13` 用 `textContent`；未发现 `javascript:`/`data:`/`" onerror=` 可逃逸点，无 `document.write`、无远端 `outerHTML`。

- 因后端强制安全类型而降级为无问题的可疑点：`dash.js:68-85` `<title>` 内未 `esc` 的 `x.label` ← `app/api/dashboard.py:143` `strftime("%m-%d")`；`subs.js` 中 `data-id="${x.id}"`/`onclick="detailSub(${x.id})"` 原始插值 ← `app/api/subs.py:1155-1171` id/enabled/archived 均为 `int`；`settings.js:258` 未转义的 `threshold_gb`/`interval_h` ← `app/services/xunlei_trash.py:179-180` `_cfg_int` 整数。
- `esc()` 未转义反引号，但全站无把 `esc` 值放入 `<script>` 或反引号 JS 上下文的用法 → 不构成注入。

**数据契约（前端读取字段均存在于后端回包）**：`/api/health`（`runtime.py:163-185` `ok/db/uptime`）、`/api/runtime`（`:124-160` `counts/jobs_sig/running/progress`，与 `boot.js:316-347`、`subs.js:984-1010` 一致）、`/api/metrics`（`dashboard.py:195-225` `uptime/scan/pan123/cancel/btnull/items/jobs_stage/review/match/rule/fast`，与 `boot.js:307-308`、`dash.js:20` 一致）、`/api/dashboard`（`:149-194`，`stats.trend[]={date,label,moved,fail}`）、`/api/settings`（`settings.py:555-564` `updated/restart_required/hot_reloaded`）、`/api/settings/categories`（`:415-440` `categories[].name/path/default`）、`/api/settings/sub_cycle`（`:707-752` `ok/hours/updated`，1–168 与前端校验一致）、`/api/auto`（`:754-756`）、`/api/sources`（`:689-705` `jiaofu`）、`/api/cloudstatus`（`:667-687` `p123/jiaofu` 的 `name/configured/ok/account/detail`）、`/api/settings/auth`、`/api/settings/access_token` 403 `local only`（`:371-384`，配合 `api.js:62-67` 使 `settings.js:319` 的 `/local only/` 分支可达）、`/api/library/audit`（`library.py:35-54` `running/job/audit`）、`/api/library/audit/apply`（`:154-177` dry-run 返 `r`、执行返 `ok/running/job`）、`/api/library/manifests`（`:304-321` `manifests[].id/created_at/status/items`）、`/api/feiniu/libraries|items|item`（`feiniu.py:26-123`：`guid/title/count/tv_count/movie_count`、`items/total/offset/limit`、detail `seasons[].episodes[]/files[]/overview/poster/kind/year`）、`/api/cloud/*`（`success`，`cloud.py:340-347`）、`/api/strm/run`（`ok`，`cloud.py:350-362`）、`/api/xunlei/trash`（`xunlei_trash.py:169-184` 全字段）、`/api/pan/subscriptions`（`subs.py:518-537` 列表 + `:1155-1171` `int` 字段）、batch enable/delete（`subs_run.py:300-336`）、创建/更新接受 `archived`/`enabled`（`subs.py:678,727-737`）、任务分页（`tasks.py:130-145` + `db.py:1387-1427` `ORDER BY id DESC` + `before_id → id < ?`，与 `tasks.js:281-290` 游标语义一致，`TASK_PAGE_SIZE=50` ≤ 后端 500 上限）。

**交互与降级**：`ui.js:40-66` `openDrawer`（旧 mask 同步移除、ESC/Tab 监听、遮罩关闭）、`:67-78` `closeDrawer`、`:82-130` `openDialog`、`:206-233` `stateView` 三态 + 重试按钮每次重建（无监听泄漏）；`boot.js:137-146` 通知已读透传原始 id（避免 `j<job>` 派生通知被 int 归零）；`settings.js:158` 掩码语义（`orig==='***'` 仅非空才提交）；`subs.js:1172-1186` `importSubsFile`（5MB 上限 + 二次确认 + `finally inp.value=''`）；`media.js:206-249` 写操作 in-flight（`cloudMkdir`/`cloudRename` 共用 `_CLOUD_WRITE`，`cloudDel` 按 `clouddel:<path>` 去重 + confirm 前后双检）；`search.js:309-326` 转存条 12s 定时器有清理；`dash.js:9-33` 有缓存时失败只 toast 提示过期。

## 5. 建议修复顺序（最小改动）

1. `tasks.js` 轮询生命周期（P1-1）与签名摘要（P1-7）——同一文件，改动集中、回归面小。
2. `organize.js` 拆两个 timer 句柄（P1-2）。
3. `reap.js` 接 `/api/reap/result` 分页（P1-3 + P1-4）——同时消掉 P2-12/P2-13 的输出互写。
4. `subs.js:390` `_alive` 纳入归档（P1-5）+ `subs.js:773/779` 去掉 finally 复位（P2-2）。
5. 后端 `/api/tasks` 套 `_slim_job`（P1-6）。
6. 其余 P2 按文件分批：settings.js（P2-6/7/8/9）、subs.js（P2-1/3/4/5/14/15）、boot.js/api.js（P2-26~30）。

---

## 父 agent 独立复核（2026-12-12）

本轮父 agent 未逐条复核前端条目，报告结论全部保留子代理判定（该子代理已按既定偏好加载 `前端缺陷定级条件核对` / `前端静态代码审查` 两条经验约束：XSS 类嫌疑先读后端生产端确认字段类型再定级；每个 `setInterval`/`setTimeout` 核对停止条件、代次/AbortController、句柄清理）。

已交叉确认的要点：
- P1-3 / P1-4（`/api/reap/result` 分页结果前端不可达、清理结果被截断为 300 字符尾部）与父 agent 独立复核 `app/api/reap.py` 的结论一致：后端 `_spawn_reap_job` 把输出按行存内存表 `_RESULTS`，`preview`/`scan` 返回 `{"ok":True,"async":True,"job":jid,"out":"…结果用 /api/reap/result 分页读取"}`，前端 `reapRun` 只显示 `r.out`，全站无 `/api/reap/result` 调用 —— 清理页「扫描/预演」实际不可用，且预演是执行清理前唯一的安全确认，优先级高。
- P1-6（`/api/tasks` 未过 `_slim_job`）与 R4-C 的响应体积担忧一致，建议并入后端批次。
- P1-7（渲染签名用 `message.length` 与后端 `_jobs_sig` 用 md5 的意图相反）是 R3 D-16 的前端侧未闭环项。

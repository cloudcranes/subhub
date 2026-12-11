# D4 — API 层与安全只读审查（SubHub v2.32.1）

- 审查人：子智能体 D4（只读；未修改任何源码/配置/数据库，未重启或停止服务，未对 live 发任何请求）
- 源码根：`/vol3/1000/code/movies/fpk`
- 运行时事实：live 监听 8788，服务以 root 运行（`config/privilege` 的 `run-as: root`）；数据目录 `/vol1/@appdata/subhub`；`SUBHUB_REQUIRE_AUTH` 默认 1；`cmd/main:21` 注入 `SUBHUB_PREFIX='/app/subhub'`
- 审查范围：`app/api/*` 全部 19 个模块 + `app/app.py` 鉴权与请求入口；为判定影响只读核验了 `app/integrations/cd2.py`、`app/integrations/pan123.py`、`app/services/fast123.py`、`app/services/transfer.py`、`app/core/categories.py`、`app/core/db.py`、`app/services/library_apply.py`、`app/services/reap.py`
- 结论：**P0 × 1，P1 × 7，P2 × 15**

> 说明：标注「未实测」的条目为静态推断，未对 live 服务发起任何请求验证。

---

## P0

### P0-1 经 fnOS 网关（unix socket）进入的请求全部被判为「本机」，鉴权 / 管理面 / 写令牌三道闸门整体旁路
- 证据：
  - `/vol3/1000/code/movies/fpk/app/app.py:40-43` — `_is_local_addr()`：`if not client_address: return True`；`if isinstance(client_address, str): return True`；`except: return True`；`if not ip: return True`
  - `/vol3/1000/code/movies/fpk/app/app.py:117-118` — `_req_authed()` 第二步即 `if _is_local_addr(client_address): return True`（在令牌比较之前）
  - `/vol3/1000/code/movies/fpk/app/app.py:296-297` — `_mgmt_allowed()` 在 `_auth_required()` 为真时直接委托 `_req_authed()`；为假时走 `_is_local_effective()` → `_ip_is_loopback("")`（`app.py:191-195` 空串返回 True）
  - `/vol3/1000/code/movies/fpk/app/app.py:468` — 写请求闸门用 `_is_local_effective(_ca, ...)`，空 peer 同样判本机
  - `/vol3/1000/code/movies/fpk/app/app.py:569-583` — `_serve_unix()` 在 `APPDEST/app.sock` 上起 `_UnixHTTPServer`（`socketserver.UnixStreamServer`，`client_address` 为空），注释明写「供 fnOS trim_http_cgi 网关转发 /app/subhub/*」
  - `/vol3/1000/code/movies/fpk/app/app.py:658` — 无条件 `threading.Thread(target=_serve_unix, daemon=True).start()`，不受 `SUBHUB_BIND` 影响
  - `/vol3/1000/code/movies/fpk/cmd/main:21` — 生产启动注入 `SUBHUB_PREFIX='/app/subhub'`，`app.py:447-449` 据此前缀剥离路径，说明网关路径即线上入口
  - `/vol3/1000/code/movies/fpk/app/app.py:509-512` — `GET /api/access_token` 仅用 `_is_local_effective()` 判定，命中即 `{"ok": True, "token": _tok}` 明文回包
- 触发条件：任何能访问 fnOS 网关 `/app/subhub/*` 的客户端（局域网乃至公网，取决于网关暴露面）发起任意请求；请求经网关落到 `app.sock`，`client_address` 为空串。
- 影响：`SUBHUB_REQUIRE_AUTH=1` 形同虚设——`/api/*` 全部读接口、所有写接口、`_MGMT_PREFIXES` 管理面（`/api/settings`、`/api/reap`、`/api/cloud`、`/api/cd2`、`/api/app/restart`、`/api/xunlei/trash`）全部免令牌可达；攻击者还可直接 `GET /app/subhub/api/access_token` 取走明文令牌，随后即使直连 8788 也持有合法令牌。叠加 P1-2/3/4/7 即构成「未认证任意云盘目录列举/重命名/删除 + 任意 123 落盘位置 + root 重启服务」。
- 未实测：网关确实把外部 HTTP 转发到 `app.sock` 这一点取自源码注释与 `SUBHUB_PREFIX` 配置，未抓取线上流量验证；`UnixStreamServer` 的 `client_address` 为空为 CPython 标准行为（`AF_UNIX` `getpeername()` 返回 `''`）。

---

## P1

### P1-2 `cloud.py` 路径前缀校验可被 `..` 绕过，CD2 侧为路径语义 → 越出 `/123云盘/EMBY`
- 证据：`/vol3/1000/code/movies/fpk/app/api/cloud.py:38-43`（`_clean()` 只去空段并补前导 `/`，**不归一化、不拒绝 `..`**）；前缀判断在 `cloud.py:162`（list）、`cloud.py:197`（rename）、`cloud.py:275`（delete）；下游为路径语义接口 `/vol3/1000/code/movies/fpk/app/integrations/cd2.py:215`（`list_dir(path)`）、`cd2.py:254`（`rename_file(path, new_name)`）、`cd2.py:238`（`delete_path(path)`）
- 触发条件：`POST /api/cloud/list|rename|delete` 传 `path="/123云盘/EMBY/../其他目录"`。`_clean` 后仍以 `/123云盘/EMBY/` 开头，三处前缀校验全部放行，原始串下传 CD2。
- 影响：若 CD2 解析 `..`，可对 EMBY 根之外的任意云盘目录做列举 / 重命名 / 删除（delete 走 `pan123.trash_item` 回收站，rename 与 list 直达 CD2）。
- 未实测：CD2 服务端是否按 POSIX 语义折叠 `..` 未验证；即便不折叠，`/123云盘/EMBY/..` 也会在 EMBY 下创建/命中名为 `..` 的字面目录，属越界写。

### P1-3 `/api/cloud/mkdir` 无管理面鉴权、无前缀校验、无审计，`parent` 直传 CD2
- 证据：`/vol3/1000/code/movies/fpk/app/api/cloud.py:251-266`（分支内既无 `_mgmt_denied(h)` 也无 `ROOT_PREFIX` 校验、无 `_audit`；`parent` 未做任何清洗即 `cd2.create_folder(parent, name)`）；`/vol3/1000/code/movies/fpk/app/integrations/cd2.py:225-231`
- 触发条件：`POST /api/cloud/mkdir {"parent": "/任意挂载路径", "name": "x"}`（仅需通过 `app.py:473` 的 `/api/cloud` 前缀管理面判定，而该判定在 P0-1 下失效）。
- 影响：可在 CD2 挂载的任意位置创建目录；与 P1-2 组合可先建后列/改/删，形成完整的越界目录操作链。写操作无审计记录，事后不可追溯。

### P1-4 `cd2api` 的 `file/delete-permanent` 未限制路径前缀
- 证据：`/vol3/1000/code/movies/fpk/app/api/cd2api.py:137-153`（仅校验 confirm、非空、非根路径，随后 `_audit` 并下传）；`/vol3/1000/code/movies/fpk/app/integrations/cd2.py:370-371`（`delete_permanent(path)`）
- 触发条件：`POST /api/cd2` 动作 `file/delete-permanent`，`path` 指向 `/123云盘/EMBY` 之外的任意路径。
- 影响：**永久**删除（不可恢复，无回收站）CD2 挂载内任意路径；虽有管理面鉴权 + 审计，但在 P0-1 下鉴权失效。

### P1-5 免令牌的批量预演接口实际产生持久副作用，且 cancel 无归属校验
- 证据：`/vol3/1000/code/movies/fpk/app/app.py:278-285`（`_READONLY_POST_PATHS` 放行 `/api/pan/subscriptions/batch/plan` 与 `.../plan/cancel`，注释称「不写文件/不产生持久副作用」）；`app.py:467`（这两个路径跳过写请求令牌校验）；`/vol3/1000/code/movies/fpk/app/api/subs_batch.py:169-264`（`_h_batch_plan` 起线程池，逐条 `transfer._plan` 扫 123 目录 + TMDB）；`/vol3/1000/code/movies/fpk/app/api/subs_batch.py:77-88`（`_bp_save` → `db.update_job(...)` 写 DB job 行）；`/vol3/1000/code/movies/fpk/app/api/subs_batch.py:297-309`（`_h_batch_plan_cancel` 仅按 `job` id 取 job，无归属/来源校验即置 `cancel=True` 并写库）
- 触发条件：任意非回环来源（无需令牌）`POST /api/pan/subscriptions/batch/plan`（`ids` 省略即覆盖全部活跃订阅，上限 `SUBHUB_BATCH_PLAN_MAX` 默认 120）；或 `POST .../plan/cancel {"job": <任意 job id>}`。
- 影响：未认证的 DB 写入 + 上游（123/TMDB）配额放大，可被反复触发做资源耗尽；cancel 可篡改/取消他人正在运行的预演任务。

### P1-6 `library` 审计导入的 gzip 解压无上限 → 内存耗尽
- 证据：`/vol3/1000/code/movies/fpk/app/api/library.py:70-77`（`gzip.decompress(raw)` 无 `max_length`/流式上限）；请求体上限 `/vol3/1000/code/movies/fpk/app/app.py:22`（`_MAX_BODY = 8 * 1024 * 1024`）；`items > 5000` 的条数检查位于解压**之后**
- 触发条件：持令牌（Cookie 亦可）`POST /api/library/audit/import`，带 `X-SubHub-Import: 1`，提交 8MB 量级的高压缩比 gzip 体。
- 影响：8MB gzip 可膨胀至 GB 级，单次请求即可把 root 运行的进程打到 OOM；服务整体不可用（且 P0-1 下无需令牌）。

### P1-7 `/api/downloads/fastsave` 的 `target` 未校验，落盘基点是 123 **根目录**
- 证据：`/vol3/1000/code/movies/fpk/app/api/downloads.py:335-352`（`target = (body.get("target") or "").strip()`，无前缀/白名单/`..` 校验；`files` 仅 `isinstance(list)`）；`/vol3/1000/code/movies/fpk/app/services/fast123.py:96-107`（`save_manifest(files, target_path=...)` → `pan123.ensure_folder_path("0", target_path)`，父 id `"0"` 即 123 根）；`/vol3/1000/code/movies/fpk/app/integrations/pan123.py:414-424`（逐级 `ensure_folder`）
- 触发条件：`POST /api/downloads/fastsave {"files": [...], "target": "任意路径"}`。
- 影响：可在 `/123云盘/EMBY` 之外（乃至根目录）任意位置批量建目录并秒传落盘，绕过既有「云盘操作限定 EMBY 前缀」约束（对比 `cloud.py:9` `ROOT_PREFIX`）。清单条目数上限 2000（`fast123.py:96`），单次可写量可观。

### P1-8 `/api/xunlei/download` 接受任意 URL → 本机 SSRF
- 证据：`/vol3/1000/code/movies/fpk/app/api/xunlei.py:144-164`（`url` 未做协议/主机白名单，仅受 `XUNLEI_LOCAL_DOWNLOAD_ENABLED` 开关约束，下传 `xunlei_local.run_job`）；对比同文件 `xunlei.py:165-202` 的 magnet 分支有 `magnet:?` 前缀强制与 ed2k 拒绝
- 触发条件：`XUNLEI_LOCAL_DOWNLOAD_ENABLED=1` 且 `POST /api/xunlei/download {"url": "http://127.0.0.1:PORT/... 或 file://..."}`。
- 影响：以 root 身份的本机迅雷向任意内网地址/本机服务发起请求（内网探测、访问仅监听回环的接口）；下载产物还会进入后续 123 入库链路。未实测开关当前取值。

---

## P2

| # | 位置 | 问题 | 触发条件 / 影响 |
|---|---|---|---|
| P2-1 | `app/app.py:333-344` + `app/app.py:560` | 访问日志记录完整 `self.path`（含 query），根页首次登录允许 `?token=`（`app.py:514` `allow_query=True`），令牌明文写入 stderr 与 app.log | 用 `?token=` 登录一次即把访问令牌长期留在日志文件；任何可读 app.log 者获得令牌 |
| P2-2 | `app/app.py:238-252`；`app/api/cd2api.py:10-16`；`app/api/cloud.py:12-18`；`app/api/reap.py:12-18` | 四处 `_mgmt_denied` / `handler_mgmt_denied` 的 `except` 分支 `return False`（=放行），管理面判定 fail-open | 判定链上任一异常（配置读取、令牌读取、headers 访问）都会把管理面请求放行而非拒绝 |
| P2-3 | `app/app.py:295-304` | 单一访问令牌，无角色/范围分离：普通令牌与管理员令牌等价 | 任一持令牌者（含仅需读订阅列表的客户端）可调 `/api/settings`、`/api/reap/apply`、`/api/cd2` 写动作、`/api/app/restart` |
| P2-4 | `app/api/settings.py:559-595` | `/api/app/restart` 成功路径无审计（仅异常分支写 `log.err`），命令本身固定无用户输入（`subprocess.Popen(["setsid","sh","-c","sleep 1; appcenter-cli stop subhub; ..."])`） | root 权限的服务重启动作无成功记录，事后无法归因 |
| P2-5 | `app/api/subs_run.py:260-271` | `_h_batch_enable`：`on = int(body.get("enabled", 1) or 0)` 在 try 之外，非数字抛未捕获 `ValueError` → 500；`ids` 未校验类型（传字符串会被 db 层按字符迭代） | `POST /api/pan/subscriptions/batch/enable {"enabled": "abc"}` → 500；`{"ids": "12"}` → 行为不可预期 |
| P2-6 | `app/api/subs_run.py:274-284` | `_h_batch_delete`：`ids = body.get("ids") or []` 同样未校验类型 | 同上，批量删除的 ids 语义不可靠 |
| P2-7 | `app/api/subs.py:827` | `_h_share_list` 的 `depth` 直接 `int()`，非数字抛未捕获 `ValueError` → 500（未实测） | `GET /api/pan/share/list?depth=x` → 500 |
| P2-8 | `app/api/subs.py:848-935` | 批量导入未复用单条创建的白名单校验：`category`（未走 `subs.py:587-593` 的 `CATEGORIES` 白名单）、`rename_regex`、`ep_template`、`max_episodes_per_run`、`archived` 均直接落库；且无 `X-SubHub-Import` 类 CSRF 头要求（对比 `library.py:58-85` 已加） | 导入可写入非法分类/正则/模板，污染后续转存与重命名链路 |
| P2-9 | `app/api/subs_run.py:118-151` | `_h_transfer` 的 `shareCode`/`receiveCode`/`category`/`name`/`picks` 无类型与长度校验；`category` 不走白名单，直传 `_run_share_transfer` → `_save_pan123_group`（`services/transfer.py:2163-2183`，`categories.base()` 对未知分类回落为 `/123云盘/EMBY/<cat>`） | 可在 EMBY 下创建任意命名的分类目录（123 为 ID 语义，无 `..` 穿越，见 P1-2 备注）；超长 `name` 会进 DB 与日志 |
| P2-10 | `app/api/feiniu.py:93-119` | `_detail` / `_file_rows` 回包直接含本机绝对路径（`m.path` / `i.path`） | 任一持令牌者可见服务器文件布局，为后续本地文件类攻击提供信息 |
| P2-11 | `app/api/downloads.py:112-113`；`app/api/feiniu.py:181-183`；`app/api/cd2api.py:156-158`；`app/api/cloud.py:249/264/300/314`；`app/api/search.py:40-86`；`app/api/subs.py:834`、`subs.py:1032` | 内部异常文本 `str(e)` 直接回包或写入 `job.detail`（后者可经 `GET /api/jobs/<id>` 读取） | 泄露内部路径、上游错误、配置片段；与 P0-1 叠加后对未认证调用者可见 |
| P2-12 | `app/api/subs.py:718-721`；`app/api/overview.py:77-87`；`app/api/library.py:166-177`；`app/api/cloud.py:302-314` | 审计缺失 / 语义错位：订阅删除无 confirm 无审计；`/api/sub/backfill` 用 **GET** 产生写库副作用（`db.update_pan_sub` + `add_job`）且无审计；`_h_audit_override` 与 `/api/strm/run` 无审计 | 破坏性或状态变更操作无痕迹；GET 副作用会被浏览器预取/爬虫意外触发 |
| P2-13 | `app/api/library.py:180-264` | `AI_SUGGEST_CSV` 环境变量可指定任意落盘路径（root 权限写文件）；CSV 单元格内容来自媒体库名，未做 `=+-@` 前缀转义 | 配置被改即可任意写文件；导出的 CSV 在 Excel 中存在公式注入面 |
| P2-14 | `app/app.py:482-507` | 全站无速率限制：`/__auth` 令牌校验无失败计数、无锁定、无延迟 | 令牌可被在线暴力枚举（长度/复杂度由 `core.accesstoken` 决定） |
| P2-15 | `app/api/search.py:21-28` | `/api/magnet/search` 的 `limit` / `sources` 未做类型与范围校验直接下传 `magnet_search.search` | 超大 `limit` 或非法 `sources` 触发上游放大或异常 |

### 高危开关提示（非缺陷，但需在部署基线中锁定）
- `/vol3/1000/code/movies/fpk/app/api/reap.py:110-133` — `reap --root py:` 通道以 **root** 执行任意 Python（`cmd_py`），默认拒绝，仅 `SUBHUB_ALLOW_PY=1/true/yes/on` 时放开。生产环境必须确认该变量未开启；一旦开启且叠加 P0-1，等价于未认证 root 代码执行。

---

## 已确认无问题

- `/vol3/1000/code/movies/fpk/app/app.py:378-406` — 静态文件 `_file()`：unquote 后拒绝 NUL / 绝对路径 / `..` 段，并有 realpath 前缀校验，路径穿越防护完整。
- `/vol3/1000/code/movies/fpk/app/app.py:408-429` — `_body()`：Content-Length 校验 + 8MB 上限；form/text/plain 只回 `{"_raw": ...}`，JSON 字典仅在 `application/json` 下产生，配合 Cookie `SameSite=Lax`（`app.py:101-106`）阻断跨站表单 CSRF。
- `/vol3/1000/code/movies/fpk/app/app.py:549-558` — 未捕获异常统一回 `{"ok": False, "error": "internal server error", "reqid": ...}`，细节只进日志。
- `/vol3/1000/code/movies/fpk/app/app.py:145-176` — `_effective_client_ip()` 仅在 `SUBHUB_TRUSTED_PROXIES` 显式声明时才读 `X-Forwarded-For`；默认配置下（空集合）`"" in tp` 为 False，不存在伪造 XFF 提权路径。
- `/vol3/1000/code/movies/fpk/app/api/settings.py:85-133`、`137-235`、`323-558` — `.env` 写入：键白名单（仅 `config.ENV` 内键）、标量类型、≤4096 长度、数值范围（`_ENV_RANGES`）、换行/NUL 拒绝、串行 + 原子替换 + 0600；敏感键回包掩码（`TOKEN/PASS/KEY/SECRET/COOKIE`）；`access_token` 读取/重置仅本机且重置需当前令牌二次确认。
- `/vol3/1000/code/movies/fpk/app/api/settings.py:569-589` — 全仓 `app/api/` 与 `app/app.py` 中唯一的 `subprocess` 调用点，命令为固定数组、无 `shell=True`、无用户输入拼接 → 无命令注入。
- `/vol3/1000/code/movies/fpk/app/api/reap.py:38-157` + `/vol3/1000/code/movies/fpk/app/services/reap.py:8-19` — reap 的 root 通道有前缀白名单、apply/trash 需 `confirm`、数值参数有范围校验，argv 以列表传入 `subprocess.run(["python3", py] + list(extra_args))`，无 shell。
- `/vol3/1000/code/movies/fpk/app/core/db.py:452-461`、`528-534`、`1157-1197`、`1245` — SQL 拼接点全部安全：`update_pan_sub` 字段经 `allowed` 白名单过滤、`list_pan_subs(order)` 仅接受两个固定 ORDER BY 串、`list_jobs` 的 limit/offset/kind/status/before_id/since 全参数化、`status IN (%s)` 用占位符。
- `/vol3/1000/code/movies/fpk/app/api/feiniu.py:20`、`52-71` — trim.media 以 `file:...?mode=ro` 只读打开；`_items` 的 library/q/limit/offset 全部参数化，无 SQL 注入。
- `/vol3/1000/code/movies/fpk/app/api/feiniu.py:122-140` — `_send_poster()`：unquote 后拒绝 `..`、realpath 前缀校验、扩展名白名单。
- `/vol3/1000/code/movies/fpk/app/api/library.py:12-13`、`58-85`、`140-163` — manifest_id 正则校验（GET 侧）、审计导入要求 `X-SubHub-Import: 1`、apply 默认 `dry_run=true` 且写需 `confirm=true`；`services/library_apply.py:478-484` 的 `rollback` 在服务层对非法 manifest_id 抛 `ValueError` 兜底。
- `/vol3/1000/code/movies/fpk/app/api/downloads.py:47-82`、`236-239`、`262-277`、`354-371` — 本地上传路径 realpath + roots 前缀校验；legacy 下载器默认 403；quark 来源受 `PAN_TRANSFER_SOURCES` 白名单约束；fastlocal 受双开关门控。
- `/vol3/1000/code/movies/fpk/app/api/xunlei.py:165-202`、`222-240`、`66-127` — magnet 强制 `magnet:?` 前缀并拒 ed2k；spool 导入有 realpath 前缀校验；`_launch` 有 dedup 双检与孤儿 job 清理。
- `/vol3/1000/code/movies/fpk/app/api/runtime.py`（全 165 行）、`app/api/dashboard.py`（全 327 行）、`app/api/tasks.py`（全 147 行）— 纯只读、无外部输入参数；`tasks.py` 的 job id 走 `^/api/jobs/(\d+)$` 正则，`list_jobs` 的 limit/offset 由 db 层夹取。
- `/vol3/1000/code/movies/fpk/app/api/subs_notify.py:74-233` — limit 夹 1..500、offset/before_id 有 int 兜底、通知已读更新为参数化 UPDATE。
- `/vol3/1000/code/movies/fpk/app/api/review.py:16-23` — 列表 limit 夹 1..500，resolve 需 job_id。
- `/vol3/1000/code/movies/fpk/app/api/subs.py:570-632`、`635-779` — 单条创建/更新的输入校验齐备：`_int_field` 范围夹取、`_category_field` 走 `CATEGORIES` 白名单、`_validate_rename_regex` / `_validate_ep_template` 试编译、`filter_expr` 经 `rulesets.validate`、cron 语法校验、重复创建 409。
- `/vol3/1000/code/movies/fpk/app/api/subs.py:990-1086`、`1092-1237` — 重命名预览 / cron 预览 / discover / tmdb_detail / 重复盘点均为只读且参数有夹取；`dedupe` 默认 dry_run 且写需 `confirm=true`。

---

## 修复优先级建议（仅建议，本次未改动任何文件）

1. **P0-1 先行**：unix socket 入口不能沿用「空 client_address = 本机」。建议为网关来源引入独立判定（例如要求网关注入共享密钥头，或在 socket 模式下强制走完整令牌校验），并同时收紧 `/api/access_token`（`app.py:509-512`）——该接口在网关路径下会把明文令牌交给任何调用者。
2. P1-2/3/4：`cloud.py:38-43` 的 `_clean()` 需做 `posixpath.normpath` 并在归一化后重新做前缀校验；`/api/cloud/mkdir` 补 `_mgmt_denied` + `ROOT_PREFIX` 校验 + 审计；`cd2api.py:137-153` 补 `ROOT_PREFIX` 前缀限制。
3. P1-5：把两个 batch/plan 路径从 `app.py:278-281` 的 `_READONLY_POST_PATHS` 中移除（或至少要求令牌），并给 cancel 加归属校验。
4. P1-6：`library.py:70-77` 改为流式解压 + 解压后字节上限（例如 64MB）并在解压前拒绝超限。
5. P1-7：`downloads.py:337` 的 `target` 归一化后强制限定在 `/123云盘/EMBY` 之下。
6. P1-8：`xunlei.py:144-164` 加协议（http/https/magnet）与主机白名单（至少拒绝回环与 RFC1918 目标）。
7. P2 批量：`_mgmt_denied` 的 fail-open 改 fail-closed（P2-2）；访问日志剥离 query（P2-1）；`/__auth` 加速率限制（P2-14）；写接口补审计（P2-12）。

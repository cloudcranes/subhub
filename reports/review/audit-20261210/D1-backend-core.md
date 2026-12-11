# SubHub 只读代码审查 · D1（后端核心）

- 审查日期：2026-12-10
- 源码根：`/vol3/1000/code/movies/fpk`（下文路径均以此为前缀，行号取自当前工作区文件）
- 审查范围：`app/app.py`、`app/core/*`、`app/services/{scheduler,schedule,common,guards}.py`、数据库层、任务/作业生命周期、全局异常处理、日志、配置默认值
- 审查方式：**只读**。仅读文件、`grep`/`sed -n`/`awk` 只读命令；未修改任何源码/配置/数据库，未重启或调用任何服务写接口。运行期行为一律标注「未实测」，结论来自源码静态推断。
- 运行时事实（来自任务书）：live 部署 8788，数据目录 `/vol1/@appdata/subhub`，服务以 root 运行，`SUBHUB_AUTO=0`。

## 结论概要

| 级别 | 数量 | 含义 |
|---|---|---|
| P0 | 1 | 数据丢失 / 安全 / 服务不可用 |
| P1 | 7 | 功能错误 / 明显隐患 |
| P2 | 26 | 健壮性 / 可维护性 |
| 合计 | 34 | — |

---

## P0

### P0-1 `resolve_review` 在未匹配到台账行时仍清除复核标记并把 job 终结为 done —— 用户的人工修正被静默丢弃且不可重试

- 证据：
  - `app/core/db.py:1112-1154`：`resolve_review()` 中 `:1127` `item = _find_review_item(c, sid, raw_name, dpath, job_id=...)`，`:1128` `updated = 0`，`:1129` `if item is not None:` 才执行 `UPDATE transferred_item`；但 `:1153` **无条件**执行 `UPDATE job SET review=0, stage='done', status='done' WHERE id=?`，`:1154` 返回 `{"ok": True, "job_id": ..., "updated": updated}`。
  - `app/core/db.py:1051-1054`：`_find_review_item` 三级回退（job_id → raw_name → cd2_path）全部落空时返回 `None`。
  - `app/core/db.py:1097-1107`：`list_review_items` **显式处理 `item is None`**（返回 `item_id=0`、`name=""`、`season=0`、`episode=0`、`cd2_path=""`）→ 无台账行的复核项在 UI 上可见、可编辑、可提交。
  - `app/api/review.py:34-44`：调用方原样 `h._json(200, res)`，`updated=0` 也返回 `{"ok": true, "updated": 0}`，前端无从区分「已写回」与「什么都没写」。
- 触发条件：复核项没有对应的 `transferred_item` 行。已确认可达路径：`app/services/transfer.py:1758-1802` 的 `_ledger()` 把 `db.record_item(...)`（`:1792`）包在 `try/except Exception: pass` 内 → 台账写失败被吞，该文件漏记账；此外台账行被清理、`detail.raw_name`/`detail.path` 与入库时不一致也会导致匹配落空。
- 影响：
  1. 用户在复核页提交的 `name` / `season` / `episode` / `path` 修正**全部丢失**（未写入任何表）。
  2. `review` 标记被清除、`status`/`stage` 被置 `done`，该条目从 `/api/review/list`（`db.list_review_items`，`review=1` 过滤）**永久消失**，没有任何重试入口。
  3. 任务列表显示「已完成」，与实际状态（存在需要人工确认的命名/集号问题）不符。
- 未实测（静态推断）。
- 修复方向（仅供参考，本次未改动代码）：`:1129` 分支未命中时不要执行 `:1153`，或返回 `{"ok": False, "updated": 0, "error": "no ledger item"}` 并保留 `review=1`。

---

## P1

### P1-1 调度路径下 `_run_pan` 的 DB 写无兜底，异常逃逸后产生永久 `running` 僵尸 job，且下一 tick 立即重跑无退避

- 证据：
  - `app/services/scheduler.py:91-93`：`_wrap` 内 `transfer._run_pan(sid, True)`（**`job_id=None`**）外层只有 `except Exception as e: _log(...)`，**不写任何 job 状态**。
  - `app/services/transfer.py:1424-1431`：`job_id` 为空时 `:1429` `db.add_job("pan_run", sub["name"], "running", ..., sid=sid)` 自建一条 `status='running'` 的 job。
  - `app/services/transfer.py:1547`、`:1548`（stopped 分支）、`:1563`、`:1568`、`:1584`、`:1594`、`:1605`、`:1617`、`:1637`、`:1643`（结果分支）、`:1656`、`:1657`（外层 `except` 处理器内部）：`db.update_job(...)` / `db.set_pan_sched(...)` **全部没有 try 保护**。对比 `:1507-1537` 超时收口分支是有 try 的。
- 触发条件：上述任一 DB 写抛错（最典型是 `sqlite3.OperationalError: database is locked`；`app/core/db.py:12-20` 设 `timeout=30` + `busy_timeout=30000`，最坏阻塞 30s 后抛错）。当异常发生在 `:1651` 的 `except` 处理器内部（`:1656`/`:1657`）时，异常会**从 except 处理器逃逸出 `_run_pan`**。
- 影响：
  1. job 行永久停留 `status='running'`（僵尸 job），`last_run` / `next_retry` 未更新。
  2. `app/services/scheduler.py:147-167` 按 `COALESCE(last_run,'') ASC` 排序且 `:161` 的 `next_retry` 退避判定因 `next_retry` 为空而不生效 → 下一 tick（约 60s）**立即重跑同一条订阅**，每次失败再新建一条孤儿 `running` job，job 表持续膨胀。
  3. 无人工介入路径：job 不会被标为 error，UI 上看不出失败原因。
- 对照：手动/批量路径有兜底（`app/api/subs_run.py:41-57`、`:220-240` 的 `_runner` 用 try/except 包住 `_run_pan` 并回写 fail），**只有调度路径缺失**。
- 未实测（静态推断）。

### P1-2 孤儿标记的陈旧清理只按时间判定、不检查线程存活，可导致同一订阅并发双跑

- 证据：
  - `app/services/transfer.py:1332-1337`：超时后新一轮 `_run_pan` 入口处 `if _ots is not None and (_nowt - _ots) > 2 * _limit0:` → `_ORPHAN.pop(sid); _LEASE_KEEP.pop(sid); _COOLDOWN.pop(sid)`。判定**只有时间**，不检查上一轮遗留的 `_worker` 线程是否仍存活。
  - `app/services/transfer.py:1160-1167`：`run_max_seconds()` = `max(60, int(config.g("RUN_MAX_SECONDS","21600")))`，默认 21600s、**下限 60s** → 配置为小值时窗口仅 2×60s。
  - `app/services/transfer.py:1685`：主线程 finally 中 `lk.release()`，进程内 `_sub_lock` 已释放；`app/core/db.py:536-545` `claim_pan_sub_run` 租约默认 7200s，超时分支 `:1487-1502` 已 `db.touch_pan_sub_run` 续租，2×上限后租约也可过期。
- 触发条件：`_worker` 子线程在超时后仍卡死（CD2 / 123 调用无超时上限），且卡死时长超过 `2 × RUN_MAX_SECONDS`。
- 影响：孤儿标记被清除 → 新一轮 `claim_pan_sub_run` 成功并抢到 `_sub_lock` → **同一订阅两个 `_worker` 并发转存**：重复转存、同一目标目录并发写入、台账重复记账、`still_missing` 判定互相污染。
- 未实测（静态推断）。

### P1-3 `downloader` 的 DB 写无兜底 + 进程内无 watchdog → `download_task` 永久停留 `downloading`

- 证据：
  - `app/services/downloader.py:141-150`：`_exec(sql,args)` = `db.conn()` → execute → `c.commit()` → close，**无 try/except**（对比 `:132-139` 的 `_q` 有 `finally: c.close()`）。
  - `app/services/downloader.py:156-161`：`_set(tid, **kv)` 直接调 `_exec`，无保护。
  - `app/services/downloader.py:795/806/811/823/839/846`：worker 内的进度与终态写入全部走无保护的 `_set`。
  - `app/services/downloader.py:855-884`：`_run_one` 的 `except Exception` 分支 `:880` 调 `_set(tid, status="error", ...)`；若 `_set` 自身抛 `database is locked`，异常**从 except 处理器逃逸**，线程终止；`finally`（`:881-884`）只做 `_ACTIVE.discard(tid)` + `_release_dl`（有保护）→ 行状态不再被改写。
  - `app/services/downloader.py:898-926`：`start()` 中按 `db._pid_alive(run_owner)` 回收 `status='downloading'` 孤儿行的逻辑（`:906-918`）**只在进程启动时执行一次**，进程内无 watchdog。
  - `app/services/downloader.py:171-180` `_claim_dl` 已把行 CAS 成 `downloading` 并写 `run_owner`/`run_started_at`。
- 触发条件：`_set`/`_exec` 抛 `sqlite3.OperationalError: database is locked`（这些写**不持 `db._lock`**，与 `app/core/db.py` 中 `with _lock, connx()` 的写者交错，最坏各阻塞 30s）。
- 影响：`download_task` 行永久停留 `downloading`；该任务既不会被 `_dispatch`（`:565-579` 按 `_ACTIVE` 去重）再次调度，也不会被用户重新排队（CAS 要求 `status='queued'`），**只能靠重启进程恢复**。
- 未实测（静态推断）。

### P1-4 后台线程在降权之前启动 + 未清补充组 → 降权对后台链路完全失效

- 证据：
  - `app/app.py:632-658`：`threading.Thread(target=_scheduler, daemon=True).start()`（:632）、`subs._start_meta_warm()`（:635）、`_runtime_cleanup_loop`（:638）、`_cd2_probe`（:652）、`downloader.start()`（:656）、`xunlei_trash.start()`（:657）、`_serve_unix`（:658）——**全部在 `:669-682` 的 `os.setgid` / `os.setuid` 之前启动**。
  - `app/app.py:669-682`：降权只在主线程调用 `os.setgid(int(_drop_gid))` / `os.setuid(int(_drop_uid))`，**没有 `os.setgroups([])`**。
- 触发条件：配置了 `SUBHUB_DROP_UID` / `SUBHUB_DROP_GID`。
- 影响：
  1. Linux 的 `setuid`/`setgid` 在多线程进程中**只改变调用线程**的凭据（NPTL per-thread credentials）→ 上述全部后台线程（调度器、下载器、迅雷清理、运行时清理、unix socket 服务）**继续以 root 身份运行**，降权形同虚设。
  2. 未清补充组，被降权的主线程仍保留 root 的补充组，可读写 root 组权限的文件。
  3. 后台线程在降权前已打开的 root 资源（fd、日志文件、socket）在降权后继续使用，权限模型不一致。
- 未实测（本部署以 root 运行，是否配置 `SUBHUB_DROP_UID/GID` 未核实）。

### P1-5 `config.g()` 的取值优先级使 `_DEFAULTS` 中所有键的真实环境变量永久失效，且无任何提示

- 证据：
  - `app/core/config.py:109`：`ENV = dict(_DEFAULTS)`；`:110` `ENV.update(_load(_ENV_PATH))`；`:113-120` 再叠加 `SUBHUB_ENV`。
  - `app/core/config.py:122-123`：`def g(key, default=""): return ENV.get(key, os.environ.get(key, default))` —— **先查 ENV，再查 `os.environ`**。
  - 受影响键（均出现在 `_DEFAULTS`，`:7-93`）：`SUBHUB_BIND`（:82）、`SUBHUB_REQUIRE_AUTH`（:85）、`SUBHUB_TRUST_LAN_WRITES`（:88）、`SUBHUB_SOCK_TIMEOUT`（:80）、`CD2_VERIFY_TLS`（:32）、`MAGNET_SEARCH_ENABLED`（:15）、`MAGNET_SEARCH_TIMEOUT`（:20）、`TMDB_API_KEY`（:91）、`TMDB_API_BASE`（:92）、全部 `QBT_VPS_*`（:35-49）与 `ARIA2_VPS_*`（:52-69）、`XUNLEI_LOCAL_DOWNLOAD_ENABLED`（:26）、`CD2_OFFLINE_ENABLED`（:30）等。
- 触发条件：运维通过进程环境变量（fnOS 应用环境、docker `-e`、systemd `Environment=`）设置上述任一键，而 `.env` 中没有该键。
- 影响：
  1. 该环境变量**被静默忽略**，无日志、无告警；`_DEFAULTS` 的值生效。
  2. 安全键方向是 fail-closed（`SUBHUB_REQUIRE_AUTH` 仍为 `1`、`SUBHUB_BIND` 仍为 `127.0.0.1`），所以不会导致越权；但**功能性开关无法用环境变量打开**：例如自签证书环境无法用 `CD2_VERIFY_TLS=0` 关闭校验，`SUBHUB_TRUST_LAN_WRITES=1` 不生效，VPS 链路凭据无法用环境变量注入。
  3. 排障成本高：设置页显示的是 `_DEFAULTS`/`.env` 值，与运维认知不一致。
- 未实测（静态推断）。

### P1-6 `ThreadingHTTPServer` 无线程上限、accept 队列为默认 5，配合每线程一个 SQLite 连接 → 慢连接/突发并发可致服务不可用

- 证据：
  - `app/app.py:667`：`srv = ThreadingHTTPServer((_bind, PORT), H)` —— 未覆盖 `request_queue_size`（`socketserver.TCPServer` 默认 5），未设置任何线程数上限。
  - `app/app.py:627-631`：`H.timeout = _sock_timeout()`（`SUBHUB_SOCK_TIMEOUT` 默认 30s）→ 每个连接最多占用一个处理线程 30s。
  - `app/core/db.py:32-46`：`_tls_conn()` 为**线程本地**连接复用；`ThreadingHTTPServer` 每请求新建线程 → 每请求新建一个 sqlite 连接，仅靠线程结束后 GC 关闭，无显式 `close()`。
- 触发条件：客户端建立大量连接但不发完请求（slowloris 式），或短时突发并发超过 5 个待 accept 连接。
- 影响：处理线程数与 fd 数随连接数线性增长且无上限（每线程还各持一个 sqlite 连接）；accept 队列溢出时新连接被内核拒绝，表现为间歇性「连不上」；极端情况下进程 fd/内存耗尽导致服务不可用。
- 未实测（静态推断）。

### P1-7 `_run_share_transfer` / `_run_selective_transfer` 无超时包装，卡死会永久占住 `_RUNPOOL` 与并发槽；其 `db.update_job` 在 try 之外

- 证据：
  - `app/services/transfer.py:1839-1867`（`_run_share_transfer`）、`:2714-2742`（`_run_selective_transfer`）：与 `_run_pan`（`:1433-1486` 的 `run_max_seconds()` + `_w.join(_limit)` 超时包装）不同，这两个函数**没有超时包装**，直接同步执行转存。
  - `app/services/transfer.py:1846`、`:2723`：`db.update_job(jid, "running", ...)` 位于 try 之外。
  - `app/api/subs_run.py:132`、`:142`：经 `_T._submit_run(...)` 投递到 `_RUNPOOL`；`app/api/subs_run.py:116-150` 在提交失败时返回 429「队列已满」。
- 触发条件：CD2 / 123 的某次调用无响应且无超时（网络黑洞、CD2 挂起）。
- 影响：
  1. 一次卡死永久占住一个 `_RUNPOOL` 线程与一个 `_RUN_SLOTS` 并发槽；累计 4 次（池大小）后，所有手动执行/批量执行一律返回 429，**功能完全不可用且只能重启恢复**。
  2. `:1846`/`:2723` 抛错时，预建的 queued job 永久停留 `queued`，`clear_cancel_job` 等收尾不执行，用户看到「排队中」永不变化。
- 未实测（静态推断）。

---

## P2

### P2-1 `config.reload()` 用赋值覆盖真实环境变量，与 import 期 `setdefault` 语义相反；且 `reload()` 无锁
`app/core/config.py:176-177` `for k, v in ENV.items(): os.environ[k] = v` —— 保存设置后，直接读 `os.environ` 的模块（`app/core/config.py:191-194` 的注释点名 `cd2.py`）会拿到 `_DEFAULTS`/`.env` 的值，运维注入的环境变量被静默改写；对比 import 期 `:193-194` 的 `os.environ.setdefault(...)`（不覆盖）。`reload()` 全程无锁，`:167-174` 的差集删除 + `ENV.update(d)` 与并发读交错时，读者可看到「部分键已删、部分键未更新」的中间态。未实测。

### P2-2 `_load()` 不去引号、不支持 `export ` 前缀
`app/core/config.py:95-107`：`k, v = line.split("=", 1)` 后仅 `strip()`。`TMDB_API_KEY="abc"` → 值带字面双引号，鉴权失败；`export FOO=bar` → 键名变成 `export FOO`，该配置永不生效。未实测。

### P2-3 `job_status_counts` 重复定义（前一份为死代码），后一份静默吞错
`app/core/db.py:968-975` 定义 `job_status_counts()`（无参、无 try）；`app/core/db.py:1259-1276` 再次定义 `job_status_counts(since=None)`。Python 保留后一份，**前者成为死代码**。后一份 `:1273-1275` `except Exception: return {}` → DB 异常时运行态面板显示「0 个任务」而非报错，误导排障。`app/core/db.py:1255-1256`（`list_jobs_light` 末尾）同样 `except: return []`。

### P2-4 `stage` 字段存在两个无状态机校验的写者，孤儿线程可回改终态 job 的 stage
`app/core/db.py:719`（`update_job`，按 `_STAGE_BY_STATUS` 映射一律回写 stage）与 `app/core/db.py:998-1002`（`set_job_stage`，裸写 stage，无状态机校验）。`app/services/transfer.py:1935`、`:2233` 在 `_worker` 子线程内写 `db.set_job_stage(_j0/_j1, "organizing")`；主线程在超时分支（`:1507-1537`）已把 job 置 `timeout`（stage 映射为 `failed`）后，孤儿线程仍可把 stage 改回 `organizing`（或经 `flag_review` 置 `review=1`）→ `status` 与 `stage` 不一致，污染 stage 统计与运行态面板。未实测。

### P2-5 `_worker` finally 中 `_ORPHAN.pop` 与 `clear_cancel` 之间存在窗口，可吞掉新一轮的「停止」请求
`app/services/transfer.py:1464-1466` 先 `_ORPHAN.pop(sid, None)`（`:1465`），随后 `:1477-1480` 才 `clear_cancel(sid)`。窗口内若新一轮 `_run_pan` 已启动并收到用户的停止请求（置取消位），孤儿线程的 `clear_cancel(sid)` 会把它清掉 → 用户点击「停止」无效果。未实测。

### P2-6 `cleanup_orphan_runs()` 整体吞异常，且只在启动期执行一次
`app/core/db.py:150-214`：该函数负责按 `_pid_alive` 释放 `pan_sub.run_started_at/run_owner`、复位 `last_status`、把 `status='running'` 的 job 改 `orphaned`/`interrupted`；但 `:213-214` 整体 `except Exception: pass`，且只在 `init()`（`:440`）调用。清理失败 → 上次崩溃遗留的 running 租约与 job 永久残留，运行期无其他回收路径。

### P2-7 `PRAGMA journal_mode=WAL` 的失败被静默吞掉
`app/core/db.py:292-295`：该 PRAGMA 在 `executescript`（`:226`，隐式 COMMIT）之后、事务外执行，正常路径能成功；但在只读目录或不支持共享内存的文件系统上会失败并退回 rollback journal，异常被 `except: pass` 吞掉且无日志 → 读写互斥、`database is locked` 风险显著上升，而日志里看不到任何线索。未实测。

### P2-8 访问令牌文件非原子写 + 读到空文件即重新生成 → 令牌抖动使全部已登录 Cookie 失效；新令牌短暂以 0644 暴露
`app/core/accesstoken.py:21-23`：`_write` 用 `open(TOKEN_FILE, "w")`（先截断后写），非原子；`:24-28` 先写内容再 `chmod 0600`。`app/core/accesstoken.py:31-46`：`get_token()` 在文件存在但读到空串时（`:37-39` 判空失败）**直接走到 `:40-41` 生成新令牌并覆盖**。`get_token()` 每请求调用一次（`app/app.py:457`）。触发：并发请求与 `_write`/`reset()` 竞态，或文件被外部清空。影响：令牌被换新 → 所有已下发 Cookie 立即失效、用户被迫重新登录；umask 022 下新令牌在 `chmod` 之前以 0644 暴露。未实测。

### P2-9 默认日志级别为 debug，且每行日志都走「线程锁 + 跨进程 flock + 轮转检查 + 开文件写一行」
`app/core/log.py:45`：`_LEVEL = str(os.environ.get("SUBHUB_LOG_LEVEL") or "debug")`。`app/core/log.py:176-198`：`_write_locked` 每行都 `with _LK` → `os.makedirs` → `_FileLock`（打开 `<log>.lock` + `flock`）→ `_rotate`（stat / 多次 rename）→ `open(path, "a")` 写一行 → close。`app/app.py:342` 每请求一条 access 日志；`app/services/transfer.py:1190-1198` 的 `_tflog` 每次既写日志又 `print`。影响：所有请求与转存线程的日志写入被全进程（且跨进程）串行化，轮转期间（最多 `_KEEP` 次 rename）阻塞全部日志写入；debug 级别放大了写入量。未实测（性能）。

### P2-10 日志锁文件打开失败时静默降级为无锁
`app/core/log.py:104-106`：`_FileLock.__enter__` 打开锁文件失败即 `self._fh = None; return self`，后续不加锁。多进程同时写/轮转同一日志文件时可能交错、丢行（`os.replace` 轮转与写入竞争）。

### P2-11 `_file()` 未捕获客户端断开异常
`app/app.py:406`：`self.wfile.write(b)` 裸调用；对比 `_json`（`app/app.py:359-363`）与 `_html`（`:373-376`）都捕获了 `(BrokenPipeError, ConnectionResetError)`。触发：客户端在下载静态资源（`/static/*`，`:528-529`）或 `index.html`（`:527`）中途断开。影响：异常进入 `:549` 的通用分支，打印完整 traceback 并写 500 日志，污染日志（`:543` 的注释说明历史日志里绝大多数 traceback 正是此类）。另 `:392-393` 一次性 `f.read()` 读入整文件，STATIC 目录若被放入大文件会按请求放大内存。

### P2-12 通用异常处理器可能写出第二份响应，并让 access log 记录错误状态码
`app/app.py:549-558`：`except Exception` 内无条件 `return self._json(500, ...)`。若异常发生在响应头/体已发出之后（例如 `:406` 的写入失败、或某个 handler 先 `send_response` 再抛错），`_json` 会在同一连接上再写一份状态行与响应头 → 协议错乱、客户端解析失败；`finally`（`:559-561`）的 `_access_log` 记录 `self._status`（已被 `_json` 改成 500），与实际已发出的 200 不符。未实测。

### P2-13 `db.init()` 在 import 期执行，早于统一日志初始化
`app/app.py:17` `db.init()`（模块导入即执行），而 `log.setup_logging()` 在 `:622`（`__main__` 内）。`db.init()` 失败（数据目录不可写、迁移异常）会直接导致 import 崩溃，且此时统一日志尚未初始化，错误只能落到 stderr，排障时 `app.log` 中没有任何记录。

### P2-14 空间守卫 fail-open
`app/services/guards.py:38-46`：`cd2.get_space_info("/123云盘")`（`:39`）抛异常 → `:40-41` `return True, "空间检查跳过：..."`；返回 `status != "0"` → `:42-46` 记 warn 后**仍 `return True`**。触发：CD2 不可达或鉴权失效。影响：空间检查失效仍继续转存，123 空间写满时转存中途失败（且失败点在转存流程内部，错误信息不指向空间问题）。`:49` `SPACE_MIN_FREE_GB` 默认 10。

### P2-15 `ttl_cleanup()` 在调度主循环内同步调用 CD2，可阻塞整个 tick 并导致 cron 漏跑
`app/services/guards.py:68-100`：`ttl_cleanup` 内 `:76` `cd2.list_dir("/123云盘", force=True)` 为同步网络调用且无超时上限（`:71` `TMP_TTL_MIN` 默认 120，`:96` `cd2.delete_path`）。`app/services/scheduler.py:131`、`:140` 在主循环内同步调用。触发：CD2 响应慢或挂起。影响：整个 tick 被阻塞，订阅到期判定与提交被推迟；`app/services/schedule.py:124` `_CRON_GRACE_MIN = 15`（`:127` `_cron_last_match` 只回溯 15 分钟）→ tick 阻塞超过 15 分钟会**漏掉 cron 命中分钟**，该次调度要等下一个匹配周期。未实测。

### P2-16 `cross_dir_dupes` 对「所有分类 × 所有剧目录」串行 `list_dir(force=True)`
`app/services/guards.py:111-136`（配合 `:103-108` `_dirs` 异常返回 `[]`）：逐个目录强制刷新列举，同步串行，无超时、无并发。触发：媒体库规模较大。影响：调用线程（转存主流程）被长时间占用，拖慢单次转存；`force=True` 还会打爆 CD2 缓存。未实测。

### P2-17 `next_runs` 默认向前推算 1500 天，稀疏/非法 cron 会长时间空转
`app/services/schedule.py:172-197`：`next_runs(expr, count=5, now_ts=None, max_days=1500)`，`:185` `for di in range(max_days)` 逐日×时×分推算。触发：稀疏 cron（如每年一次）或永远不匹配的表达式（如 2 月 30 日）。影响：调用线程空转 1500 天循环才返回，接口卡住。未实测。

### P2-18 `services/common.update_job` / `fail_job` 静默吞掉所有 DB 写异常
`app/services/common.py:71-80`（`update_job`：`except Exception: return False`）、`:82-97`（`fail_job`：`except Exception: pass` 后仍返回 `{"ok": False, ...}`）。影响：job 状态写失败被吞，任务可能永久停在上一个状态，调用方无法感知也无法重试。

### P2-19 通知发送同步阻塞转存主流程
`app/services/notify.py:34-58`：`send()` 自身吞异常、**不会抛错**（因此不存在「通知失败把 done 翻成 error」的问题），但对每个渠道同步 `urlopen(timeout=8)`。`app/services/transfer.py:1528`、`:1551`、`:1576`、`:1609`、`:1622`、`:1639`、`:1645`、`:1659` 在 `_run_pan` 持 `_sub_lock` 与并发槽期间调用。影响：多渠道时最多阻塞约 16s，延长槽位占用。未实测。

### P2-20 `_run_pan` 全程使用入口处的订阅快照，`fail_count` 基于陈旧值自增
`app/services/transfer.py:1311`：`sub = db.get_pan_sub(sid)` 只读一次，整轮运行（最长 `RUN_MAX_SECONDS` 默认 6h）都用这份快照；结尾 `:1594`、`:1617`、`:1637`、`:1643`、`:1657` 的 `fail_count=fc` 基于 `int(sub.get("fail_count") or 0) + 1`。触发：长跑期间用户在设置页改了订阅、或另一路径更新了 `fail_count`。影响：`fail_count` 更新丢失，退避判定（`app/services/scheduler.py:161`）失真。未实测。

### P2-21 `_ledger` 吞掉台账写异常
`app/services/transfer.py:1758-1802`：`:1792` `db.record_item(...)` 包在 `try/except Exception: pass` 内。影响：台账写失败被吞，该文件漏记账 —— 后续按目标目录 stat 判定仍可重入，但跨分类查重（`guards.cross_dir_dupes`）、审计与复核关联（`db._find_review_item`）失真；并直接构成 P0-1 的可达前提。

### P2-22 下载器调度循环静默空转
`app/services/downloader.py:582-588`：`_loop()` 的 `except Exception: pass`，无日志、无退避。触发：DB 持续锁定。影响：下载队列假死且日志中无任何痕迹，排障只能靠猜。

### P2-23 `clear_done()` 调无保护 `_exec`，DB 锁时接口 500
`app/services/downloader.py:560-562`：`clear_done()` 调 `:141-150` 的 `_exec`（无 try/except）。触发：`database is locked`。影响：清理接口直接 500，用户无法清理已完成任务。

### P2-24 `quota.refresh()` 直接替换信号量，在途任务释放会泄漏新信号量槽位
`app/core/quota.py:54-67`：`refresh()` 直接 `_SLOTS = threading.BoundedSemaphore(n)`；而 `:77` `acquire` / `:95` `release` 每次都取当前信号量。刷新时在途任务的 `release` 落到新信号量上会 `ValueError` 被 `:99-101` 吞掉 → 新信号量槽位永久泄漏。**生产代码未调用 `refresh()`**（仅 `app/tests/test_p2_data_v2231.py:31/41/45`），故当前不可达，列为 P2。

### P2-25 `refresh_workers()` 的占位清理完全依赖 `_wrap` 的 finally，不变量脆弱
`app/services/scheduler.py:42-70`：替换线程池时 `shutdown(wait=False, cancel_futures=True)`；`_RUNNING` 与 `transfer._ACTIVE_SIDS` 的清理只依赖 `_wrap`（`:73-126`）的 finally。`:19-20` 的 `_MAX` 与池大小相等使队列中几乎不可能存在未启动任务，故 `cancel_futures` 取消的任务不会泄漏占位（当前不可达）；但一旦 `_MAX` 与池大小解耦，被取消的任务既不进 `_wrap` 也不释放 `claim_active` 占位 → 该订阅再也无法被调度或手动执行。未实测。

### P2-26 `init()` 的存量 stage 回填为无时间界的全表 UPDATE，每次启动都执行
`app/core/db.py:355-375`：存量 stage 回填 UPDATE 无 WHERE 时间界，每次启动都全表扫描写；`:373` `UPDATE job SET stage='running' WHERE status='running' AND (stage IS NULL OR stage='' OR stage='queued')` 与 `cleanup_orphan_runs()`（把同一批 `running` job 改 `orphaned`/`interrupted`）的执行顺序耦合。影响：job 表增大后启动变慢；两者的先后顺序若被调整，会把已标记为 `interrupted` 的 job 的 stage 又改回 `running`。未实测。

---

## 已确认无问题的模块 / 机制

| 模块 | 结论 |
|---|---|
| `app/core/parallel.py` | 未发现问题。 |
| `app/core/net.py` | 未发现问题。 |
| `app/core/cache.py` | 未发现问题。 |
| `app/core/metrics.py` | 计数器键由代码常量产生，有界，未发现问题。 |
| `app/core/state.py:13-17` | `AUTO`/`CD2_TOKEN`/`STRM_ROOT` 在 import 期固化**不构成缺陷**：`STRM_ROOT` 与 `SUBHUB_AUTO` 被 `app/api/settings.py:505` 的 `PROTECT` 禁止经设置页写入，`CD2_TOKEN` 无模块引用（`integrations/cd2.py` 直接读 `config.g`），`AUTO` 由 `AUTO_STATE` dict 承载可运行时切换。 |
| `app/core/db.py` 读函数不持 `_lock` | **不构成缺陷**：WAL 模式下读不阻塞写，不存在「读事务与持锁写事务互锁」。 |
| `app/core/db.py:536-545` `claim_pan_sub_run` | 单条 UPDATE，无「读后写」，无 `SQLITE_BUSY_SNAPSHOT` 风险。 |
| `app/core/db.py:49-96` `connx()` | 事务/SAVEPOINT 嵌套实现正确（depth==0 显式 BEGIN，depth>0 用 SAVEPOINT）。 |
| `app/services/notify.py` 异常语义 | `send()` 全程吞异常、不抛，**不会**把已完成的 job 翻成 error。 |
| `app/services/transfer.py:1445-1447` `set_plan_season` | `app/services/episodes.py:223` 的 `_PLAN_CTX` 为 `threading.local()` 且在 `_worker` 子线程内重设，无跨线程污染。 |
| `app/services/transfer.py:1507-1537` 超时收口 | 有 try 保护，未发现问题（问题在 stopped/结果/外层 except 分支，见 P1-1）。 |
| `app/services/transfer.py:1394-1416` 心跳线程 | daemon 线程每 60s `db.touch_pan_sub_run`，连续 2 次失败发通知，未发现问题。 |
| `app/services/transfer.py:1325-1330` 抢锁失败路径 | 正确调用 `_fail_prebuilt_job` 收口预建 job。 |
| `app/services/transfer.py:1364-1385` 排队期取消 | 正确清理取消位、释放租约并写 stopped。 |
| `app/services/scheduler.py:73-126` 提交失败回滚 | `quota.acquire(timeout=0)` 失败与提交异常均正确回滚 `claim_active` 占位。 |
| `app/api/subs_run.py:41-57`、`:220-240` | 手动/批量执行路径的 `_runner` 用 try/except 包住 `_run_pan` 并回写 fail，有兜底。 |
| `app/api/reap.py:37-70` | `db.update_job` 有 try/except pass；`_RESULTS` 为内存表（重启丢失，属设计取舍，非缺陷）。 |
| `app/app.py:586-618` `_runtime_cleanup_loop` | 每段独立 try + `log.err`，未发现问题。 |
| `app/app.py:109-137` / `:278` / `:295-304` / `:467-478` | 请求鉴权、管理面鉴权、写请求鉴权与 `_is_readonly_post` 白名单逻辑本身未见绕过。 |
| `app/app.py:408-419` `_body()` | Content-Length 解析、负值、长度上限（`_MAX_BODY`）均在受控异常内，未发现问题。 |
| `app/app.py:378-391` `_file()` 路径穿越防护 | URL 解码后拒绝 NUL/绝对路径/`..` 段，并用 `realpath` 前缀校验，未发现问题。 |

## 排除的假设（供复核）

1. 「读函数只 `connx()` 不持 `_lock`，会与持锁写事务互锁导致各阻塞 30s」→ WAL 模式下读不阻塞写，**不成立**。
2. 「通知失败会把 `done` 翻成 `error`」→ `app/services/notify.py:34-58` 全程吞异常不抛，**不成立**。
3. 「`episodes.set_plan_season` 跨线程污染季限定」→ `_PLAN_CTX` 是 `threading.local()` 且在 worker 线程内重设，**不成立**。
4. 「`refresh_workers` 的 `cancel_futures` 会导致 `_RUNNING` 永久泄漏」→ `_MAX` 与池大小相等使该路径当前不可达，降为 P2-25。
5. 「`state.py` 的 import 期固化常量在 `config.reload()` 后不刷新是缺陷」→ 三个键分别被 `PROTECT` 保护、无模块引用、由 dict 承载，**不成立**。

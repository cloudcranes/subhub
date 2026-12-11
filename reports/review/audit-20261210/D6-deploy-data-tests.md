# D6 审查报告：打包部署 / 权限模型 / 配置 / 数据层 / 测试质量 / 可观测性

- 审查对象：SubHub（源码根 `/vol3/1000/code/movies/fpk`）
- 审查日期：2026-12-10
- 审查方式：**只读**。未修改任何源码/配置/数据库，未重启或停止任何服务，未对 live（8788）发起任何写请求。仅使用文件读取、grep/glob 与只读命令（`python3 -m py_compile` 等价物、`pytest --collect-only`）。
- 结论：**P0 × 2，P1 × 10，P2 × 12**（共 24 项）
- 标注约定：未在 live 上实际触发验证的结论标注「未实测」。

---

## 一、P0（数据丢失 / 认证中断 / 不可恢复）

### P0-1 访问令牌与第三方凭据存放在 APPDEST，升级/重装即丢失并触发令牌轮换

- 证据：
  - `/vol3/1000/code/movies/fpk/app/core/accesstoken.py:14` — `TOKEN_FILE = os.path.join(HERE, "access_token.txt")`，`HERE` 来自 `core/state.py:10`（= app 目录 = APPDEST）。
  - `/vol3/1000/code/movies/fpk/app/core/accesstoken.py:31-46` — `get_token()` 在文件缺失时 `secrets.token_hex(16)` **重新生成**并 `print` 路径（`:42`）。
  - `/vol3/1000/code/movies/fpk/app/integrations/aliyun.py:23-24` — `_TOKEN_FILE = <app>/aliyun_token.json`（无条件 APPDEST，不看 `SUBHUB_ENV`）。
  - `/vol3/1000/code/movies/fpk/cmd/main:21` — 只注入 `SUBHUB_ENV`/`SUBHUB_DB`/`SUBHUB_PREFIX`/`PORT`，**没有**任何把 `HERE` 指向 PKGVAR 的机制。
  - 源目录实测存在：`/vol3/1000/code/movies/fpk/app/access_token.txt`（33 字节，600）、`.pan123_token.json`（721）、`aliyun_token.json`（987）、`.pan123_device.json`（74）。
- 触发条件：任何一次 appcenter 升级或重装（APPDEST `/vol1/@appcenter/subhub` 被整体替换）。
- 影响：
  1. `access_token.txt` 消失 → 下次启动生成新令牌 → 所有已下发/已保存的客户端令牌立即失效。
  2. 取回新令牌的接口 `/api/settings/access_token`（`api/settings.py:313-330`）**仅限本机**（`_is_local`，`:46-78` 只认回环）→ 远程使用者无法自助取回，只能本地/SSH 介入。
  3. `aliyun_token.json` 丢失 → 阿里云链路需重新授权。
  4. 同目录的 `app.log`（业务日志）、`data/tmdb_detail_cache.json`、`data/plan_cache.json`、`data/library_manifests/`、`data/library_overrides.json`（`services/library_audit.py:26,765-768` 读写）一并被清空 → 升级前的故障现场与用户 override 全部丢失。
- 备注：`integrations/pan123.py:51-52` 已正确处理（有 `SUBHUB_ENV` 时落在 envfile 同目录），说明该问题在别处已被意识到但未推广。
- **未实测**：未在 live 上执行升级以验证 APPDEST 替换行为；依据是 fnOS appcenter 的安装目录语义与 `cmd/main` 的路径常量。

### P0-2 全应用无任何数据库备份 / 恢复 / 完整性检查机制

- 证据：
  - 全仓 grep `backup|restore|\.bak|snapshot`：仅命中 `integrations/cd2.py:244/252/458/474/476/483/487`（CD2 远端备份 API，与本地库无关）、`core/metrics.py:58 snapshot()`（内存指标）、`api/runtime.py:122/163`、`api/cd2api.py:85-110`、`services/transfer_plan.py:98-103`。**无一处针对 `subhub.db`**。
  - `/vol3/1000/code/movies/fpk/app/core/db.py` 全文无 `backup`、无 `VACUUM`、无 `PRAGMA integrity_check`、无 `wal_checkpoint`（grep 仅命中 `:293` 的 `journal_mode=WAL`）。
  - 唯一兜底是外部 btrfs 快照；源目录存在人工兜底痕迹 `/vol3/1000/code/movies/fpk/app/data.root.bak`（`drwx---r-x root root`），且任务背景已记录历史上 `/vol1/@appcenter/subhub` 与 `/vol1/@appdata/subhub` 曾被部署删除、靠快照恢复。
- 触发条件：DB 文件损坏、误删、磁盘写满、异常断电导致 WAL 与主库不一致。
- 影响：`pan_sub`（全部订阅）、`job`（任务历史）、`transferred_item`（文件级幂等台账）、`magnet_ledger`（磁力幂等台账）不可恢复。台账丢失的直接后果是**重复转存**与**重复投递磁力**（`magnet_ledger` 的存在意义就是避免 aria2 `InfoHash already registered` 让订阅永久失败，见 `core/db.py:274-276` 注释）。
- 备注：`build_clean.py:49-75` 的打包排除包含 `*.db`，说明构建侧知道 DB 是运行时产物，但运行侧没有对应的备份责任。

---

## 二、P1（功能缺陷 / 竞态 / 启动失败 / 谎报状态）

### P1-1 `SUBHUB_DB` 缺失时回退到 APPDEST 内的库，形成双库分裂

- 证据：`/vol3/1000/code/movies/fpk/app/core/db.py:8` — `_DB = os.environ.get("SUBHUB_DB") or os.path.join(<app 目录>, "subhub.db")`。
- 触发条件：任何绕过 `cmd/main` 的启动方式（手动 `python app.py`、crontab/调试脚本、`SUBHUB_DB` 被 `.env` 覆盖）。
- 影响：进程会在 APPDEST 内新建并写入第二个 `subhub.db`，与 PKGVAR 的正式库分裂；升级时该库随 APPDEST 被替换 → 写入其中的订阅/任务静默丢失。
- **未实测**：未实际以无 `SUBHUB_DB` 方式启动。

### P1-2 `init()` 迁移非原子，且无 schema 版本标记

- 证据：
  - `/vol3/1000/code/movies/fpk/app/core/db.py:226` — `c.executescript(...)`：`executescript` 会先隐式提交外层事务，导致 `connx()`（`:62-79`）在 depth==0 建立的 `BEGIN` 失效，整段 DDL 实际逐条自动提交。
  - `:292-295` — `PRAGMA journal_mode=WAL` 包在 `try/except Exception: pass` 中，**失败静默**，无日志、无二次校验；WAL 是否真生效不可知。
  - `:297-306`、`:308-345`、`:377-405`、`:406-436` — 后续迁移分散在**多个** `connx()` 块中，其中 `:404/410/416/423/429/436` 在 `_lock` 之外。
  - 全仓无 `PRAGMA user_version` / `SCHEMA_VERSION` / 迁移版本表（grep `user_version|schema_version|migrat` 在 `core/db.py` 中零命中）。
- 触发条件：升级过程中进程被杀或断电。`cmd/main:44-57` 的 `stop_process` 只等 10 秒就 `kill -KILL`，本身就会制造这种窗口。
- 影响：留下半迁移 schema（部分列/索引已加、部分未加），只能靠幂等重跑自愈；因为没有版本标记，无法判断一个库处于哪个 schema 状态，也无法安全回滚到旧版本代码。

### P1-3 下载链路绕过全局写锁，与事务写路径并发

- 证据：
  - `/vol3/1000/code/movies/fpk/app/services/downloader.py:132-138`（`_q`）、`:141-148`（`_exec`）、`:165-175`（`_claim_dl`）全部使用 `db.conn()` 自建连接并在 `finally` 中 `close()`，**不经过** `core/db.py:9` 的 `_lock`，也不使用 `connx()`。
  - `core/db.py` 中 `with _lock, connx()` 有 24 处（`add_job` `:688-700`、`update_job` `:722-733`、`record_item` `:736+` 等），与 downloader 的写路径并发。
  - `core/db.py:12-20` `conn()` 未设置 `isolation_level`、未设 `synchronous`，事务一律 `BEGIN`（`:66`）而非 `BEGIN IMMEDIATE`。
- 触发条件：下载进度线程高频 `_set()`（`downloader.py:157-163`）与订阅/任务写入同时进行。
- 影响：两条写路径只靠 `busy_timeout=30000` 排队；回滚日志模式（WAL 静默失败时）下「读事务升级为写事务」会立即 SQLITE_BUSY，busy_timeout 对这种死锁无效 → 抛 `database is locked`；`_claim_dl` 虽用单条 `UPDATE ... WHERE status='queued'` 做了原子 CAS（`:170-175`）避免了重复下载，但其余写入无保护。

### P1-4 venv 只校验可执行性，依赖缺失时启动即崩且被判定为「启动成功」

- 证据：
  - `/vol3/1000/code/movies/fpk/cmd/install_callback:29-34` — venv 创建与 `pip install -r requirements.txt` 均以 `|| true` 收尾，失败只写 `${PKGVAR}/install.log`。
  - `/vol3/1000/code/movies/fpk/cmd/main:16-20` — `PY` 优先 `${PKGVAR}/venv/bin/python`，**只判断 `-x` 可执行**，不校验 `requests` 等依赖是否装上。
  - `/vol3/1000/code/movies/fpk/app/services/downloader.py:17`、`services/tmdb.py:7`、`services/magnet_search.py:16`、`integrations/quark.py:18`、`integrations/jiaofu.py:14` 均为**模块级** `import requests`，而 `app.py:15` 导入 `services.downloader`。
  - `/vol3/1000/code/movies/fpk/cmd/main:34-42` — `start_process` 启动后只 `sleep 1` + `kill -0`，**无论如何 `return 0`**；`:40` 仅把失败写进日志。
- 触发条件：安装/升级时 pip 网络失败、索引不可达、磁盘满 → venv 存在但缺包。
- 影响：进程在导入阶段 ImportError 退出；`cmd/main start` 仍返回 0，appcenter 认为启动成功，manifest `checkport=false` 也不会兜住 → 服务静默不可用，且失败信息只落在无轮转的 `${PKGVAR}/subhub.log` 里。

### P1-5 权限模型自相矛盾：run-as root + chown subhub + 未启用的降权开关

- 证据：
  - `/vol3/1000/code/movies/fpk/config/privilege:1-7` — `{"defaults":{"run-as":"root"},"username":"subhub","groupname":"subhub"}`。
  - `/vol3/1000/code/movies/fpk/cmd/install_callback:37` 与 `/vol3/1000/code/movies/fpk/cmd/upgrade_callback:5` — `chown -R subhub:subhub "${PKGVAR}"`。
  - `/vol3/1000/code/movies/fpk/app/app.py:668-682` — 存在 `SUBHUB_DROP_GID`/`SUBHUB_DROP_UID` 降权实现，但 `cmd/main`、`.env.example`、`install_callback` **均未设置**这两项，降权永不生效。
  - 降权发生在 `app.py:17` 的 `db.init()` 与 `accesstoken.get_token()` 写文件**之后**。
  - `/vol3/1000/code/movies/fpk/app/api/settings.py:16-41` — `_atomic_write_lines` 用 `tempfile.mkstemp` + `os.replace` 重写 `.env`，新文件属主为当前进程（root）。
  - 源目录实测混合属主：`/vol3/1000/code/movies/fpk/app/data/tmdb_detail_cache.json` 为 `-rwx---r-x root root`。
- 触发条件：(a) 现状——每次通过 UI 保存设置都会把 `${PKGVAR}/.env` 重新变成 `root:root 600`，与 chown 目标冲突；(b) 一旦有人「按设计」启用 `SUBHUB_DROP_UID=subhub`，root 期创建的 `subhub.db`、`access_token.txt`、`data/*` 归 root，subhub 无法写入 → `attempt to write a readonly database`。
- 影响：chown 只是安装/升级时刻的一次性动作，运行期不断被 root 写回；`subhub.db` 与其 `-wal`/`-shm` 会出现属主不一致（WAL 文件在 chown 之后由 root 创建）。整个 subhub 属主方案目前既不提供隔离（进程是 root），也无法安全切换。

### P1-6 日志：默认 debug、落在 APPDEST、stdout 通道无轮转

- 证据：
  - `/vol3/1000/code/movies/fpk/app/core/log.py:43-45` — `_MAX_BYTES=2MB`、`_KEEP=3`、**`_LEVEL` 默认 `"debug"`**。
  - `/vol3/1000/code/movies/fpk/app/core/log.py:83-91` — `_log_path()` = `SUBHUB_LOG` → `_PATH_OVERRIDE` → `<app 目录>/app.log`（APPDEST）；全仓无任何 `setup_logging(logfile=...)` 调用点（`setup_logging` 仅在 `core/log.py:56` 定义）。
  - `/vol3/1000/code/movies/fpk/cmd/main:21` 的 env 列表**不含 `SUBHUB_LOG`**。
  - `/vol3/1000/code/movies/fpk/cmd/main:5,23,37` — `LOG_FILE=${PKGVAR}/subhub.log`，`bash -c "${CMD}" >> "${LOG_FILE}" 2>&1 &`，`log_msg` 无限追加，**无轮转**。
  - `/vol3/1000/code/movies/fpk/cmd/install_callback:30,33` — `install.log` 同样无轮转。
  - `app.py:663/666/683`、`core/accesstoken.py:42/45` 用 `print` 输出安全告警与令牌路径 → 全部落进 `subhub.log`。
- 影响：
  1. 生产默认全量 debug 落盘（含请求路径、参数），2MB×3 的轮转在高频请求下几分钟就滚动掉，真正需要排查时现场已被覆盖。
  2. 业务日志 `app.log` 在 APPDEST → 升级即清空（与 P0-1 同源）。
  3. `subhub.log` / `install.log` 无限增长，是唯一能看到启动崩溃栈的地方，却最先被写满。
  4. 关键失败（端口占用、DB 打不开、依赖缺失）只有 `print`/`log_msg`，无任何告警通道。

### P1-7 配置「热更新」谎报：`hot_reloaded: True` 与实际固化点不符，`SUBHUB_AUTO` 有两条不一致的写路径

- 证据：
  - `/vol3/1000/code/movies/fpk/app/api/settings.py:500` — POST `/api/settings` 成功即返回 `{"restart_required": 仅当 PORT/SUBHUB_BIND 变更, "hot_reloaded": True}`。
  - `/vol3/1000/code/movies/fpk/app/core/config.py:154-178` — `reload()` 只刷新 `ENV` 与 `os.environ`。
  - `/vol3/1000/code/movies/fpk/app/core/state.py:10-17` — `HERE`、`PORT`、`AUTO`、`MIGRATE_PY`、`CD2_TOKEN`、`STRM_ROOT` 全部是**导入期常量**；大量 services 模块级常量同理。
  - `/vol3/1000/code/movies/fpk/app/api/settings.py:434-503`（POST `/api/settings`）**不更新 `AUTO_STATE`**；而 `:683-709`（`/api/auto`）在 `:707` 更新 `AUTO_STATE["auto"]`。
  - `/vol3/1000/code/movies/fpk/app/services/scheduler.py:144` 读 `AUTO_STATE["auto"]`；`app.py:683` 打印的是冻结的 `core.state.AUTO`。
- 触发条件：通过通用设置接口修改 `SUBHUB_AUTO`（或 `STRM_ROOT`、`CD2_TOKEN` 等导入期固化的键）。
- 影响：接口返回成功 + `hot_reloaded: True`，但调度器行为不变（`AUTO_STATE` 未更新）或需重启才生效（模块级常量）→ 用户以为已生效，实际未生效；`app.py:683` 的启动行还会长期显示过期的 `AUTO` 值。

### P1-8 无应用级 health / 就绪检查

- 证据：全仓 grep `health|healthz|/ping` 仅命中 `integrations/pan.py:111-160`（PanSou 上游 `/health` 探测）、`api/dashboard.py:147-148`（健康度百分比展示）与测试；`cmd/main:39-41` 启动判定只用 `kill -0` + `sleep 1`；`cmd/main:63` 的 `status` 也只是 `kill -0`；manifest `checkport=false`。
- 影响：端口被占、DB 打不开、依赖缺失、线程池死锁等状态对 appcenter 与外部监控都表现为「运行中」，故障发现依赖人工。

### P1-9 四个测试文件的 `__main__` 入口绕过 conftest，会写进真实库

- 证据：`/vol3/1000/code/movies/fpk/app/tests/test_closeout.py:118`、`tests/test_dual_process_init.py:58`、`tests/test_orphan_cleanup.py:72`、`tests/test_strm_spot_check.py:80` 均为 `if __name__ == "__main__": pytest.main([__file__, "-q"])`；而 `/vol3/1000/code/movies/fpk/app/conftest.py:5-7` 才是设置 `SUBHUB_DB=<tmp>/test.db` 的地方。
- 触发条件：有人直接 `python tests/test_xxx.py`（这四个文件专门留了这个入口，说明是被鼓励的用法）。
- 影响：`SUBHUB_DB` 未设置 → `core/db.py:8` 回退到 APPDEST 的 `subhub.db` → `fresh_db` fixture（`conftest.py:12-23`）会**删除真实库的 `-wal`/`-shm` 并执行 `db.init()` 迁移**。（`test_dual_process_init.py:20-27` 自己显式传了 `SUBHUB_DB`，是唯一安全的。）

### P1-10 CI 存在但永不触发，且依赖清单不全

- 证据：
  - `/vol3/1000/code/movies/.gitea/workflows/ci.yml` 存在（push main/master + PR + dispatch；`actions/checkout@v4`、`actions/setup-python@v5` 3.11、`pip install -r requirements-dev.txt`、`make compile`、`make test`）。
  - `/vol3/1000/code/movies` **不是 git 仓库**：`git rev-parse --show-toplevel` → `fatal: not a git repository (or any parent up to mount point /vol3)`；`git ls-files fpk/app | wc -l` → `0`。
  - `/vol3/1000/code/movies/requirements-dev.txt` 只有 `pytest>=7.0`，**缺 `requests`**，而 `tests/test_p1_correctness_v2231.py:139` `import requests`（且 `:135` 起本地起 HTTP server 做真实下载）。
  - `/vol3/1000/code/movies/Makefile` 的 `compile` 只覆盖 `app.py core/*.py services/*.py integrations/*.py api/*.py`，**不含 `tests/`、`build_clean.py`、`wizard/`**。
- 影响：933 项测试从未在 CI 中跑过；即便触发，也会因缺 `requests` 在收集/执行阶段失败。质量门实际只有本地手工 `make test`。

---

## 三、P2（可维护性 / 健壮性 / 债务）

### P2-1 `core/db.py` 大量静默异常
`/vol3/1000/code/movies/fpk/app/core/db.py` 共 68 处 `except Exception`，其中大量紧跟 `pass`：`:18-19, 41-42, 67-68, 75-76, 92-93, 213-214, 294-295, 301-302, 305-306, 312-313, 319-320, 324-325, 331-332, 336-337` 等。迁移失败、连接失败、PRAGMA 失败全部无声，无法从日志判断库是否处于预期状态。

### P2-2 无数据保留策略
`core/db.py` 仅 3 处 `DELETE FROM`（`:562` pan_sub、`:604` pan_sub 批量、`:640` job 批量）。`notif`、`job`、`transferred_item`、`magnet_ledger` 全部无限增长，无清理/归档任务。`api/dashboard.py` 已改用 `list_jobs_light(5000)` 缓解查询截断，但底层增长未解决。

### P2-3 两套连接管理策略并存
`core/db.py:50-96` `connx()` 线程本地复用且**不关闭**连接（`:56` 注释明示），长生命周期线程（scheduler、线程池）各持一条；`services/downloader.py:132-138` `_q` 每次查询新建并 `close()`。同一进程内两种策略导致 WAL 检查点时机与文件句柄行为不可预期。

### P2-4 `cmd/main` 的 stop 不校验进程身份，PORT 解析形同虚设
- `cmd/main:44-57` — `stop_process` 只读 `${PKGVAR}/app.pid` 并 `kill`，无 `/proc/<pid>/cmdline` 校验；pid 复用时可能 kill 无关进程。
- `cmd/main:13` 用 `grep -E '^PORT='` 严格匹配解析端口并通过 env 传入，但 `core/config.py:122` 的 `g()` **优先读 `.env`** → `cmd/main` 传的 `PORT` 实际被 `.env` 覆盖；`.env` 中写成 `PORT = 8788`（带空格）时 `cmd/main` 回退 8788 而应用用 `.env` 的值，两边不一致且无告警。

### P2-5 打包排除清单不完整
`/vol3/1000/code/movies/fpk/build_clean.py:49-75` 的 `EXCLUDE_FILE_PATTERNS` 含 `*.db`，但该 glob **不匹配** `subhub.db-wal` / `subhub.db-shm`；`FORBIDDEN_IN_ARTIFACT`（`:78-98`）也未覆盖 `*.db-wal`、`*.db-shm`、`app.log.lock`。`data.root.bak` 仅靠 `:33` 的目录名前缀兜住。**未实测**（未实际执行打包验证产物）。

### P2-6 远程执行关闭 SSH host key 校验
`/vol3/1000/code/movies/fpk/app/services/qbt_vps.py:126-140` — `_ssh_args()` 含 `-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null`；`services/aria2_vps.py:95-98` 同样。VPS 通道可被中间人劫持。密码经 stdin `export QBT_VPS_QBT_PASS=` 传递（`:177-207`，不进 argv，这点是对的），但 `:212-243` `_cancel_remote()` 外层 `except Exception: pass` 会吞掉取消失败。

### P2-7 硬编码开发机路径
`/vol3/1000/code/movies/fpk/app/core/state.py:16` — `MIGRATE_PY = os.environ.get("MIGRATE_PY", "/vol3/1000/code/movies/migrate.py")`；`:17` — `STRM_ROOT` 默认 `/vol2/@team/Downloads/strm/123`。换机/换盘即失效，且无「未配置」提示。

### P2-8 测试断言依赖源码文本，重构即断
`tests/test_aria2_vps.py:263`、`tests/test_b_residual_v2231.py:184-186`、`tests/test_closeout.py:114-115`、`tests/test_cloud_adapter.py:196-204`、`tests/test_cloud_dest.py:95-112`、`tests/test_config_defaults_v2231.py:212-218`（读 `static/js/pages/settings.js` 断言关键字）用 `inspect.getsource` / 文件文本做断言，验证的是「代码长什么样」而非「行为是什么」。

### P2-9 关键安全/健壮性测试覆盖过薄
- `tests/test_p0_security.py`（全文 21 行，2 个用例）只覆盖 `CD2_VERIFY_TLS` 的 `1`/`0` 两值，未覆盖非法值/缺失时 `_tls_context()` 的行为。
- `tests/test_http_disconnect_v2231.py`（全文 30 行）只断言 `h.close_connection is True`，未验证断开后连接状态与日志行为。
- 统计：`tests/*.py` 中 `assert ... is True` / `assert ...["ok"]` 形式 315 处；无零断言文件。

### P2-10 conftest 未隔离真实 `.env`
`/vol3/1000/code/movies/fpk/app/conftest.py:5-7` 未设置 `SUBHUB_ENV` → 测试导入期 `core/config.py:95-120` 会加载真实 `app/.env`（3370 字节，含生产凭据）并由 `:192-194` 注入 `os.environ`。只有 `tests/test_stage_b.py` 的 `env` fixture 清空 `config.ENV` 做了隔离。测试结果因此依赖开发机当前 `.env` 内容。

### P2-11 真实 sleep 拖慢测试
`tests/test_fix4.py:52`（`time.sleep(3)`）、`:76`（3.2s）、`tests/test_task40_reliability.py:107/121`、`tests/test_task42_p2_tx.py:66/76`、`tests/test_task46_batch_persist.py:52/91`、`tests/test_p2_batch_plan.py:52/104/136`。

### P2-12 种子配置与卸载文案不完整
- `/vol3/1000/code/movies/fpk/cmd/install_callback:7-24` 的 `.env.example` 种子与 `:12-21` 的最小兜底均未包含 `SUBHUB_LOG`、`SUBHUB_AUTO`、`TMDB_API_KEY`、`CD2_*` → 全新安装缺关键配置（默认 `SUBHUB_BIND=127.0.0.1` + `SUBHUB_REQUIRE_AUTH=1` 是安全的，但 `app.py:663-666` 的非回环告警只 `print` 到 stdout，无告警通道）。
- `/vol3/1000/code/movies/fpk/wizard/uninstall` 的 helpText 称「保留可保留下次安装时的配置(.env)与数据库(subhub.db)」，但 `access_token.txt`、`aliyun_token.json`、`.pan123_token.json`、`data/*` 都在 APPDEST，卸载时无论选 keep 还是 delete 都会丢失 → 文案与实际保留范围不符。

---

## 四、已确认无问题（本次范围内）

- `cmd/main` 不再复制包内开发 `.env`，只对已存在的 `${PKGVAR}/.env` 做 `chmod 600`（`:9-12`）；`install_callback:6-24` 只从 `.env.example` 种子生成，缺失时有无密钥的最小安全兜底。
- `build_clean.py` 对 `.env`、`*token*.json`、`*cookie*.json`、`access_token.txt`、`*.db`、`app.log*`、`*.log`、`*.pem`、`*.key`、`id_rsa*` 的排除，以及 `FORBIDDEN_DIRS_IN_ARTIFACT` 对 `tests`/`data`/`__pycache__` 的排除，逻辑自洽（除 P2-5 的 WAL/SHM 缺口）。
- `api/settings.py` 的 `.env` 写入是原子的（`mkstemp` + `fsync` + `chmod 600` + `os.replace`，`:16-41`），写前做整体校验（`:88-133`），异常时回滚内存与文件（`:487-499`；回滚路径用非原子 `open(...,"w")` 属可接受降级）。
- `api/settings.py:426-433` 对键名含 `TOKEN|PASS|KEY|SECRET|COOKIE` 的值统一返回 `***`；`/api/settings/access_token` 与 `/api/settings/access_token/reset` 均限制本机，后者还需当前令牌二次确认。
- `core/db.py:23-46` 通过 `(st_dev, st_ino)` 检测 DB 文件被替换并重建线程本地连接，测试隔离与运行时替换都能正确处理。
- `core/db.py:99-148` 的进程租约用 `pid + /proc/<pid>/stat` 第 22 字段识别 pid 复用，`cleanup_orphan_runs()` 在 `init()` 末尾调用（`:440`），孤儿运行态回收逻辑正确。
- `transferred_item UNIQUE(share_hash, name)` 与 `magnet_ledger UNIQUE(sid, info_hash)` 的幂等约束与索引（`:256-290`）设计合理。
- `services/qbt_vps.py:68-70/92-102` 的开关与缺配置行为明确（`QBT_VPS_ENABLED` 默认 0，缺关键键抛带键名的 `RuntimeError`，不静默回退）。
- `services/downloader.py:165-175` `_claim_dl` 的单条 `UPDATE ... WHERE status='queued'` 原子 CAS 抢占，能防多进程重复下载。
- 933 项测试可完整收集（`pytest --collect-only -q` 合计 933，无收集错误），无零断言文件。

---

## 五、建议修复顺序

1. P0-1：把 `access_token.txt` / `aliyun_token.json` / `data/*` 迁到 `SUBHUB_ENV` 同目录（照 `integrations/pan123.py:51-52` 的既有做法），并在升级回调中做一次迁移。
2. P0-2：加一个每日 `sqlite3 backup` + `PRAGMA integrity_check` 的定时任务，产物放 PKGVAR 并保留 N 份；至少把 `wal_checkpoint(TRUNCATE)` 接进停机路径。
3. P1-4：`cmd/main` 在选 venv 前做一次 `python -c "import requests"` 探测，失败则回退系统 python 并 `exit 1`；`start_process` 改为等待健康信号而非 `kill -0`。
4. P1-5：确定唯一属主方案——要么 run-as subhub 并把 `db.init()`/token 生成放到降权之后，要么删掉 chown 与 `SUBHUB_DROP_*` 死代码。
5. P1-1/P1-2：`SUBHUB_DB` 缺失时直接报错退出；`init()` 加 `PRAGMA user_version` 并把迁移收进单个 `BEGIN IMMEDIATE` 事务。
6. P1-9/P1-10：删掉四个 `__main__` 入口或在其中显式设置 `SUBHUB_DB`；把 `requests` 加进 `requirements-dev.txt`，`make compile` 覆盖 `tests/`。

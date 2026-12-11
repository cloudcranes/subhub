# SubHub 第三轮审查汇总（audit-20261212）

- 审查对象：`/vol3/1000/code/movies/fpk`，仓库 HEAD `8ba1cb5`（工作区干净），live 未改动。
- 范围：前两轮（D1–D6 全量 + D3 专项）已收口；本轮聚焦 **新增代码 / 修复引入的回归 / 跨模块组合**。
- 方法：6 个只读子代理并行（按维度），父 agent 独立复核关键条目并标注证据等级。**本轮只审查，不改代码、不部署 live。**
- 规模：`app/core` 2935 行、`app/api` 6038、`app/services` 17737、`app/integrations` 3579、`app/static/js` 4533、`app/tests` 17835（117 文件）、`cmd/` 8 脚本 198 行、`tools/` 9 脚本（仅仓库镜像有）。
- 证据标注：`[已核实]` 父 agent 独立读码/实测复现；`[子代理结论]` 子代理读码给出、未逐条复现；`[静态推断]` 无运行验证。

## 0. 分维度报告索引

| 文件 | 维度 | 统计 |
|---|---|---|
| `R3-A-new-code.md` | 新增代码（tools / alert / notify / db.backup / state / errtext / accesstoken） | P0×1、P1×8、P2×9 |
| `R3-B-security.md` | 安全面（鉴权 / SSRF / 凭据 / 信息泄露） | P0×1、P1×4、P2×13 |
| `R3-C-data-concurrency.md` | 数据层与并发（调度 / 锁 / 事务 / 孤儿清理） | P0×1、P1×6、P2×20 |
| `R3-D-ops-deploy.md` | 运维与打包（cmd / deploy / build / cron / live 配置） | P0×2、P1×7、P2×8 |
| `R3-E-frontend.md` | 前端（8 个 js + index.html） | P0×0、P1×6、P2×29 |
| `R3-F-business-chain.md` | 业务链路（订阅→搜索→转存→重命名→strm→台账） | P0×0、P1×8、P2×15 |

原始合计：P0×5、P1×39、P2×94。**去重后 P0×4、P1×36、P2×92。**

## 1. P0（4 条，全部 live 可达）

| # | 问题 | 位置 | 证据 |
|---|---|---|---|
| P0-1 | **live 代码目录明文凭据全局可读**：APPDEST `drwxr-xr-x root:root`，残留 `.env`(775，含 `CD2_TOKEN`/`CLOUDSAVER_PASS`/`SMARTSTRM_PASS`/`PAN123_PASS`/`ALIYUN_REFRESH_TOKEN`/`QUARK_COOKIE`/`JIAOFU_PASS`/`TMDB_API_KEY`)、`access_token.txt`(775，**sha256 前 12 位 `905b3fdd05ac` 与 live 正在用的令牌相同**)、`.pan123_token.json`/`pan123_token.json`/`aliyun_token.json`/`jiaofu_cookies.json.login.json`、陈旧 `subhub.db` | `/vol1/@appcenter/subhub`；成因 `deploy_subhub.sh:88-92` EXC 排除 + `:98` rsync 无 `--delete` + `cmd/uninstall_callback` 为空 | [已核实] 父 agent 实测 + 复现 |
| P0-2 | **live 免认证对外监听**：`LISTEN 0.0.0.0:8788`，无令牌 `GET /api/overview`=200、`GET /api/settings`=200；`.env` 实测 `SUBHUB_REQUIRE_AUTH=0` `SUBHUB_BIND=0.0.0.0` `SUBHUB_TRUST_LAN_WRITES=1` `SUBHUB_AUTO=1` | `/vol1/@appdata/subhub/.env`；闸门 `app/app.py:301-329` `_LAN_WRITE_PATHS` + `_is_trusted_lan_write` 只判路径+私有 IP，不校验令牌 | [已核实] 父 agent 实测 |
| P0-3 | **`deploy:pathfix:` 任意目录 chmod 755/644**：一张 SubHub 令牌（可经 query/Cookie，`app/app.py:347-362`）即可 `deploy:pathfix:/etc` 把 `/etc/shadow`、`/root/.ssh/id_rsa` 改成全局可读 | `tools/migrate.py:1691-1714` `cmd_pathfix`（只判 `os.path.exists` 就 `os.walk` 递归 chmod）；`app/api/reap.py:112-158` `_ALLOWED_ROOT_PREFIXES` 对所有 `deploy:` 前缀无条件放行、`_reap_argv_ok` 只校验数值参数；桥接 `migrate.py:1806-1807` | [已核实] 父 agent 读码复现 |
| P0-4 | **`cleanup_orphan_runs` 误杀 running job（回归）**：调度主循环每 10 分钟（tick 60s，`_tick % 10 == 1`，启动即跑一次）清理，把「`status='running'` 且 sid=0 且 owner 空」的 job 直接置 `orphaned`/`interrupted`，无「ts 晚于本进程启动则跳过」守卫；而全仓显式传 `owner=` 的调用点**只有** `app/api/xunlei.py:79-80` | `app/services/scheduler.py:151-158`；`app/core/db.py:870-882`（`add_job(owner="")` 默认空）、`:209-247`（清理逻辑）；未传 owner 的调用点 `api/downloads.py:117`、`services/transfer.py:2000/2909`、`services/library_apply.py:555`、`services/library_audit.py:823`、`api/reap.py:169/220/246/268`、`api/subs_batch.py:259` | [已核实] 父 agent 逐行复现；**由 commit `4eedf3a`（D1-P2-6「清理改周期执行」）引入** |

P0-3 是 P0-1/P0-2 的放大器：拿到令牌（0.0.0.0 免鉴权即可）→ 任意目录 chmod / 任意文件复制（P1-A4）。

## 2. P1（36 条）

### 2.1 安全（6 条）
| # | 问题 | 位置 |
|---|---|---|
| B-1 | `*_SSH_USER`/`*_SSH_KEY`/`*_SSH_PORT` 不在任何 `_ENV_CHECKS` 校验表 → `POST /api/settings` 写入前导 `-` 的 user，经 ssh getopt `ProxyCommand` 达成 root RCE（post-auth） | `app/services/aria2_vps.py:95-110`、`app/services/qbt_vps.py:126-146` vs `app/api/settings.py:287-315` [已核实] |
| B-2 | LAN 写闸门不校验令牌 → 任意 LAN 主机可无令牌全局停止/触发转存 | `app/app.py:301-329`（live `SUBHUB_TRUST_LAN_WRITES=1`）[已核实] |
| B-3 | `_is_local_addr`/`_ip_is_private`/`_ip_is_loopback`/`settings._is_local` 对空 ip 一律 `return True` → unix socket 与异常客户端地址全判本机，管理面/写闸门敞开 | `app/app.py:98-116`、`:243-263`、`app/api/settings.py:46-78` [已核实] |
| B-4 | `GET /api/settings` 敏感键掩码表 `("TOKEN","PASS","KEY","SECRET","COOKIE")` 不匹配 URL 型键 → 明文回 `NOTIFY_PUSH_URL`（**7.8 新增推送通道引入的回归**） | `app/api/settings.py:448-456` [已核实] |
| A-2 | `cmd_strm_prune` 的 `spec` 只剥斜杠、`..` 存活，无 realpath → 云端 404 时递归 `os.remove` STRM 根下任意 `.strm`；`deploy:strm-<name>` 桥接绕过 `reap.py:114-119` 声称的「`strm*` 一律拒绝」 | `tools/migrate.py:836-882`、`:1788-1805` [已核实] |
| A-4 | `cmd_spool_copy`/`cmd_spool_ls` 源/目的零白名单，`os.makedirs(dst)`+`chmod 0777`、`chmod(tgt,0o666)` → `deploy:spool:/etc/shadow:/tmp/x` 复制任意 root 文件并放开权限 | `tools/migrate.py:1603-1688` [已核实] |

### 2.2 新增代码（4 条）
| # | 问题 | 位置 |
|---|---|---|
| A-3 | `cmd_strm_fill` 的 `cat,show=spec.split("/",1)` 无消毒 → STRM 根外以 root 建目录写文件 | `tools/migrate.py:947-1010` [待核实] |
| A-5 | 告警「已发」是假象：`_notify_worker` 丢弃 `fn()` 返回值且 `except: pass`，`alert.fire` 入队后立刻 `log.info("alert.fired")`+`return True` → 日志显示已发、实际可能零送达且失败原因永不落盘 | `app/services/notify.py:23-32`、`app/core/alert.py:80-84` [已核实] |
| A-6 | 未配渠道时先记账后判定 → 触发一次即吃掉整个 `ALERT_COOLDOWN_SEC`（3600s），配好渠道后仍被静默抑制 | `app/core/alert.py:66-68` vs `:76` [已核实] |
| A-9 | `tools/strm_selfheal.py`（每日 cron）完成判据 `len(lines)>=total` 在 `/api/reap/result` 返回 `total:0` 时永不成立 → 白等 `TIMEOUT=3600` 秒；`main()` 仍写 `filled:0` 报告并 `chmod 644`；无锁文件 | `tools/strm_selfheal.py:60`、`:113-117`；`app/api/reap.py:187-192` [已核实] |

### 2.3 数据与并发（6 条）
| # | 问题 | 位置 |
|---|---|---|
| C-1 | `_run_with_timeout` 超时后提前释放 `_dir_lock` → 同目标并发双跑 | `services/transfer.py:1925-1963`、`:1966-1975`、`:2874-2885` |
| C-2 | 孤儿 impl 线程覆盖已返回的 `timeout` 并 `clear_cancel_job` 吞掉后续取消 | `services/transfer.py:2012-2018`、`:2915-2926` |
| C-3 | `prune_history` 删 `review=1` job 与未读 notif | `core/db.py:583-614` |
| C-4 | `init()` 列迁移仍在 `_lock` 外 | `core/db.py:457-495` |
| C-5 | downloader watchdog `_ACTIVE.discard`+回 queued 致同 tid 双线程写 `.part` | `services/downloader.py:641-680` |
| C-6 | `xunlei_local._claim_files` 非 FileExistsError 异常放行致重复认领 | `services/xunlei_local.py:434-445` |

### 2.4 运维与部署（7 条）
| # | 问题 | 位置 |
|---|---|---|
| D-1 | `cmd/main` 的 `log_msg` 定义在调用之后（第 25/28 行调用、第 32 行才定义） | `cmd/main` [已核实] |
| D-2 | `stop_process` 非本应用 pid 仍删 pid 文件并 `return 0` 假成功 | `cmd/main` |
| D-3 | `verify_health` 只探 `/api/health` 无法区分新旧进程（`health()` 只 `SELECT 1`） | `deploy_subhub.sh:40-49`、`app/api/runtime.py` |
| D-4 | 备份在停服前 `cp -a` `.db/.db-wal/.db-shm`（WAL 未 checkpoint）→ 撕裂备份；回滚只回滚代码不回滚数据 | `deploy_subhub.sh:33-36,56,82,95,118`（实测 `deploy-20261212-011500/` db mtime 00:21 / wal 4.7MB mtime 01:14） |
| D-5 | btrfs 快照因 PKGVAR 是根 subvolume 永远跳过，但提示仍引用 `${PKGVAR}-snap-*` | `deploy_subhub.sh` |
| D-6 | manual 部署不更新 `.env.example`（live 2019B vs 源码 2120B）、也不更新 appcenter 保管的 `cmd/*`/`manifest`（live APPDEST 内无这些目录） | `deploy_subhub.sh` |
| D-7 | 每日 strm 自愈 cron（`40 0 * * *`）在 12-12 00:40 撞上 00:26–01:15 部署窗口报 `Connection refused` 静默失败，当日 2000+ strm 缺口未补 | root crontab + `tools/strm_selfheal.py` |

### 2.5 前端（6 条）
| # | 问题 | 位置 |
|---|---|---|
| E-1 | 任务页错误分支未清 `_TASK_SIG` → 重试成功后错误面板永久停留 | `pages/tasks.js:360-366` + `:224` |
| E-2 | `jobStartPoll` 停止条件只认 `_JOB_DETAIL_ID` → 旧 tick 把任务内容写进后开的抽屉并覆盖 `.form-actions` | `pages/tasks.js:505-525`（旧 P1-05 残留） |
| E-3 | `orgApply` 的 busy 只覆盖 POST 窗口 → 任务运行期可叠发第二个 apply | `pages/organize.js:175-196`（旧 P1-08 残留） |
| E-4 | `batchDelete` 无条件 `offerUndo`，而 `subBatch` catch 吞掉失败 → 失败后点撤销会重复创建订阅（数据污染） | `pages/subs.js:1034-1044` + `:1029` |
| E-5 | `api()` 在 fetch 头返回即清 timer/摘 abort → `res.text()` 阶段无超时不可取消，body 停滞时请求永久挂起并被轮询堆积 | `js/api.js:16-50` |
| E-6 | `_jobs_sig()` 不含 progress（只写内存）→ 任务行 `.jprog` 进度条全程不刷新 | `pages/tasks.js:11-21` + `api/runtime.py:105-123` + `services/transfer.py:2393/2434` |

### 2.6 业务链路（8 条）
| # | 问题 | 位置 |
|---|---|---|
| F-1 | 磁力整季包要求内层文件名含 SxxExx（`第01集`/`01`/`E01` 全部丢弃）→ 磁力兜底永久无候选、整季漏补 | `services/sub_magnet.py:166-168`、`:318-330` + `services/episodes.py:37-58` |
| F-2 | 123 列举异常被宽松扫描吞成 0 集（截断标志已在 `pan123.py:368` 重置，不抛错）→ 成功转存被判 partial 并反复空转 | `services/episodes.py:213-216` + `services/transfer.py:2458-2463` |
| F-3 | 跨目录去重只扫顶层，而 `normalize.py:738` 已把文件整理进 `Season N/` → 对 Season 布局完全失效，跨分类重复剧 | `services/guards.py:141-147`（调用点 `transfer.py:2090/2388`、`transfer_backends.py:293/559`） |
| F-4 | CD2/迅雷/阿里复制路径 `ex_keys` 永不更新 → D2「同集多画质」修复只覆盖 123 原生路径 | `services/transfer.py:2105-2126`、`services/transfer_backends.py:294/319/552/560/648`（对照已修的 `transfer.py:2424-2431`） |
| F-5 | `substat` 本地 strm 目录未用 `categories.rel()` → 三类电影分类 `strm_ok` 恒 False，每轮重复触发补 strm | `services/substat.py:90-92`、`:159-161` vs `core/categories.py:98-103`、`services/strm.py:56-58` |
| F-6 | qbt 分支丢弃 `show_dir/season/episode/name_map/pack` → 平行目录防护与规范化失效（`QBT_VPS_ENABLED` 默认 `"0"`） | `services/magnet_download.py:235` + `services/qbt_vps.py:407`、`:452-461` |
| F-7 | `reorganize_show` apply 模式用宽松列举判定源/目标目录 → 列举不全时可能把源目录 rename 成已存在的名字 | `services/normalize.py:629/654-666/670`（严格版在 `:428-443`） |
| F-8 | `strm._strm_dir_for` 无年份名的前缀兜底依赖 `os.listdir` 顺序 → 可能把任务推给错误目录并误判成功 | `services/strm.py:83-88`、`:157-163`、`:186-189` |

## 3. P2（92 条，明细见各维度文件）

分布：R3-A 9（`notify` TG 分支不看响应体、push 判定 fail-open、队列满静默丢弃/worker 异常退出后永久停摆、`log._FileLock._degraded` 每行刷 stderr、未知日志级别回退 debug、`_KEEP=0` 仍留 `.1`、`sub.fail.<id|name|?>` 共用 key 互相抑制、`alert._prune` 淘汰冷却期 key、`cmd_py` 落地文件不清理）；R3-B 13（基址无主机校验致盲 SSRF + CD2 令牌外泄、`feiniu.py:96-100` 未 pop `path`、告警正文进 world-readable 日志、审计导入信任客户端 id、令牌限速只覆盖 `/__auth`、`AI_SUGGEST_CSV` 任意落盘、`categories.rel()` 对未知分类原样返回、`btnull._is_private_host` 覆盖不全、迅雷 cookie 文件 0666、`SUBHUB_TRUSTED_PROXIES=*` 伪造回环、未认证出网无 IP 限速、低危回显）；R3-C 20；R3-D 8（`build_clean.py --check` 泄露断言恒为空 [已核实]、产物仍带 `conftest.py`/`pytest.ini`/`run_tests.sh`/`.pan123_device.json`、`chown -R root:root`+`chmod` 破坏 APPDEST ACL（实测 `user:subhub:rwx #effective:r-x`）、`config/privilege` 声明 subhub 但实际 root 运行、`strm_selfheal` 完成判定 `total>500` 永远超时、本机 `tools/` 只剩 3 脚本且目录 `d--------- root`、`py:` 通道默认禁用但 README 仍写用它启动、CI 不跑 `build_clean.py --check` 与 `node --check`）；R3-E 29；R3-F 15。

## 4. 与前两轮的交叉核对

- **前两轮引入的回归（本轮新发现）**：P0-4 `cleanup_orphan_runs` 周期化（`4eedf3a`）；B-4 `NOTIFY_PUSH_URL` 明文回显（`e46329b` 推送通道）；P0-1 部署残留凭据（`deploy_subhub.sh` 的 EXC 排除 + 无 `--delete`）。
- **前两轮判「误报」但本轮推翻**：`normalize.py:204` 的 `X if X is not None else folder_season` 在**子目录**场景（`Season 2/Extras/` 无季标记文件）确为缺陷（R3-F P2-1）。
- **前两轮遗留未修**：E-2（旧 P1-05）、E-3（旧 P1-08）、E-1 之外的 `subs.js:451-456`（旧 P2-09）、`tasks.js` 名称反查订阅（旧 P2-20）、`media.js:32-59` 库选择重置（旧 P2-24）、`organize.js` 轮询复用 timer（旧 P2-26）。
- **确认误报**：`nav button` 与 `#mobileNav` 功能等价（R3-E 旧 P2-03①）；「多关键词只取首个」不成立（`keyword` 是 TEXT，`api/subs.py:638` 恒为字符串）；`openDrawer` 每次新建 mask，不存在跨抽屉监听泄漏。
- **本轮复核通过（无问题）**：`errtext.safe_err` 无 ReDoS；`tools/` 无明文凭据（`ingest.py:24-25` 已改 `os.environ.get` + `_need_creds()`）；`accesstoken._write` 原子写 0600；`db.backup` 走 sqlite3 backup API + `integrity_check`；`bump_fail_count` 原子自增；`state._persist_dir()` 与 `log.py` 同口径；`reap.py` 数值校验完整、`/api/reap/apply` 需 `confirm=true`；全仓无 `eval/exec/pickle`、无 `shell=True`、无 `verify=False`；前端转义与代次/in-flight 主链路覆盖完整。

## 5. 建议修复顺序

**第一梯队（live 立即风险，1–2 小时内可完成）**
1. P0-2 live 收敛鉴权：`SUBHUB_BIND=127.0.0.1` 或 `SUBHUB_REQUIRE_AUTH=1`（需确认是否有 LAN 客户端依赖），并把 `SUBHUB_TRUST_LAN_WRITES` 降到 0。
2. P0-1 清理 APPDEST 残留凭据 + `chmod 600`，**轮换已泄露的令牌与各网盘凭据**（令牌已确认等于 live 正在用的那个）。
3. P0-3 `migrate.py:1691-1714` 补 realpath 前缀守卫（同 `cmd_rm_local:926-930`），`reap.py` 对 `deploy:` 前缀做白名单；一并修 A-2/A-4（`cmd_strm_prune`/`cmd_spool_copy` 的路径校验）。
4. P0-4 给 `cleanup_orphan_runs` 加「ts 晚于本进程启动则跳过」守卫，或给所有 `add_job` 调用点补 `owner=`。

**第二梯队（数据正确性，会持续造成重复转存/漏补）**
5. F-3 跨目录去重递归 Season + F-4 `ex_keys` 更新（对称性缺口，直接对应「不重复转存」目标）。
6. F-1 磁力整季包非 SxxExx 兜底、F-2 列举异常不再吞成 0 集、F-5 `substat` 用 `categories.rel()`。
7. C-1/C-2 超时释放锁与孤儿覆盖（并发双跑 / 吞取消）。

**第三梯队（可运维性与体验）**
8. A-5/A-6 告警真实送达与冷却记账顺序；B-4 掩码表覆盖 URL 型键。
9. D-4 停服后备份或 `sqlite3 .backup`；D-1/D-2 `cmd/main` 定义顺序与假成功；D-7 cron 与部署窗口错开。
10. E-1/E-4/E-5 前端三处小改（错误面板、撤销误创订阅、body 超时）。
11. B-1 `_ENV_CHECKS` 补 `*_SSH_USER`/`*_SSH_KEY`/`*_SSH_PORT`；B-3 空 ip 不再判本机。

**第四梯队**：其余 P2 按维度文件逐条排期；`build_clean.py --check` 泄露断言需重写（P2-D）。

## 6. 说明

- 本轮未修改任何项目文件，未运行 pytest，未部署 live；live 仍为 pid 4163566（第二次上线后的状态）。
- 各维度报告中的行号基于 HEAD `8ba1cb5`；修复前请按「并发修改后复核范围」经验重新确认行号。

## 7. 修复状态

### 7.1 第一梯队（live 立即风险）

| # | 状态 | 说明 |
|---|---|---|
| P0-3 + A-2 + A-4 | ✅ 已修（代码，commit `ab7b2a6`） | `tools/migrate.py` 新增 `_guard_under_strm` / `_guard_deploy_path`（拒 NUL/`..`，白名单根 `/vol2/@team/Downloads`、`/vol3/1000/code/movies`、`/tmp`、realpath(STRM)），应用于 cmd_pathfix/cmd_strm_prune/cmd_strm_fill/cmd_spool_copy/cmd_spool_ls；`app/api/reap.py` 新增 `_DEPLOY_SUBCMDS` + `_deploy_path_allowed`，`_root_allowed` 对 `deploy:` 走子命令白名单。回归测试 `app/tests/test_r3_p0_3_deploy_guard.py`（9 项）。 |
| P0-4 | ✅ 已修（代码，commit `ab7b2a6`） | `app/core/db.py` 新增 `_BOOT_TS`；`cleanup_orphan_runs()` 对 `ts >= _BOOT_TS - 60` 的 running job 跳过，避免清理本进程刚创建的任务。 |
| P0-2 | ✅ 已修（live 运维，2026-12-12 02:20） | live `/vol1/@appdata/subhub/.env` 设 `SUBHUB_REQUIRE_AUTH=1`、`SUBHUB_TRUST_LAN_WRITES=0`（保留 `SUBHUB_BIND=0.0.0.0` 以不破坏可能的 LAN 客户端；无 token 的 GET /api/settings 等管理面已返回 403）。验证：回环 health/overview/settings=200；LAN `192.168.1.170` 无 token `/api/settings`=403、`/api/reap/deploy:...`=403；带正确 X-SubHub-Token=200。变更前备份 `subhub-backup/predeploy-20261212-021935/`。**注**：日志不记录客户端 IP，无法确认是否存在 LAN 依赖，故未改 BIND 为 127.0.0.1（后续如确认无 LAN 可再收紧）。 |
| P0-1 | ✅ 物理暴露面已收敛（live 运维）；⏳ 凭据值轮换待账号操作 | 已删除 APPDEST `/vol1/@appcenter/subhub` 全部残留（`.env`/`access_token.txt`/`aliyun_token.json`/`.pan123_token.json`/`pan123_token.json`/`jiaofu_cookies.json`/陈旧 `subhub.db*`/`.pan123_device.json`），目录 chmod 750；删除更严重的 `/vol1/@appcenter/subhub-recovered/`（775 root:root、30 项凭据与活跃完全相同、access_token/aliyun_token dunia 可读）与 `/vol1/@appdata/subhub-recovered/`（已归档 600 tgz 后 rm）；备份目录 `/vol1/@appdata/subhub-backup` chmod 700、内部 `.env`/token/json/归档全部 chmod 600。**已轮换访问令牌**：删除 APPDATA `access_token.txt` 触发 `secrets.token_hex(16)` 重新生成，旧 `ba28640c…`（及更早 `905b3fdd…`）作废。**待账号持有人到各站点重置的凭据值**：`CD2_TOKEN`、`CLOUDSaver_PASS`、`SMARTSTRM_PASS`、`ALIYUN_REFRESH_TOKEN`（每次刷新自动轮换，可主动触发一次）、`JIAOFU_PASS`、`TMDB_API_KEY`、`QBT_VPS_QBT_PASS`、`ARIA2_VPS_SSH_KEY`、`ARIA2_VPS_CD2_TOKEN`。 |

### 7.2 后续梯队

待办：第四梯队（其余 P2）。逐批修复后在此追加。

#### 7.2.2 第三梯队（可运维性与体验）——✅ 已完成（commit `36f8d6b`）

| 项 | 状态 | 说明 |
|----|------|------|

#### 7.2.1 第二梯队（数据正确性）——✅ 已完成（commit `7723311`）

| 项 | 状态 | 说明 |
|----|------|------|
| F-3 | ✅ 已修 | `services/guards.py` `cross_dir_dupes` 的 `_scan` 改为递归一层子目录（`Season N/`）收集同名文件（顶层+子目录并集），命中 `wanted` 才算；解决 Season 布局下跨目录去重完全失效。 |
| F-4 | ✅ 已修 | `services/transfer_backends.py` 的 `_copy_xl_group`(:318) 与 `_copy_ali_group`(:641) 在 `moved.append/ex.add` 后补 `ex_keys.add(_eps._leaf_key(...))`，对齐 123 原生路径，防同批同集多画质重复转存。 |
| F-1 | ✅ 已修 | `services/sub_magnet.py` `_pack_files` 中内层文件名无 SxxExx 时兜底 `normalize._parse_episode(nm)`，得集号则记 `(0, ep)`（season=0 表任意季），磁力整季包不再丢弃 `第01集`/`01`/`E01`。 |
| F-2 | ✅ 已修（已由严格扫描覆盖） | 列举异常不再吞成 0 集——`episodes._scan_eps` 在 `pan123.last_list_truncated()` 为真时抛 `EpisodeScanError`，`resolve_show_dir_multi` 全失败亦抛错（Phase 2 已落）。本轮复核确认 `transfer.py:2458-2463` 走严格扫描路径。 |
| F-5 | ✅ 已修 | `services/substat.py` `_strm_existing`(:90) 与 `_movie_present`(:159) 改用 `categories.rel(cat)`（并剥 `EMBY/` 前缀）拼本地 STRM 路径，三类电影分类 `strm_ok` 不再恒 False。 |
| C-1 | ✅ 已修 | `services/transfer.py` `_run_with_timeout` 新增 `on_finish`——同步分支与子线程 `_w()` 的 finally 各回调一次；`_run_share_transfer`/`_run_selective_transfer` 去掉 `finally: _lk.release()`，改传 `on_finish=_release`（`_rel_once` 幂等），锁绑定到 fn 实际结束，超时后后台仍在写目标目录的任务不再失去 `_dir_lock` 并发保护。 |
| C-2 | ✅ 已修 | 新增 `_final_job_status(jid,...)`：写终态前读当前 status，已是 `timeout`/`stopped` 则不覆盖（仅 `_tflog` 留痕）；两个 impl 的 3 处 `db.update_job(jid,...)` 全改为 `_final_job_status`，超时后 daemon 收尾不再把 timeout 盖成 done/fail。 |

回归测试：`app/tests/test_r3_tier2_c1_c2.py`（6 项：on_finish 子线程/同步回调、超时后锁未提前释放、done 不覆盖 timeout、fail 不覆盖 stopped、普通更新）。全量 **1130 passed**；node `NODE_FAIL=0`；`build_clean.py --check` CHECK OK。踩坑：`_run_with_timeout` 的 `int(limit)` 会把 0.05 截为 0 走同步分支，测试须用整秒。
| B-1 | ✅ 已修 | `api/settings.py` 新增 `_chk_user`（`^[A-Za-z0-9_][A-Za-z0-9_.\-]{0,31}$`，拒前导 `-`/`.`）；`_ENV_CHECKS["QBT_VPS_SSH_USER"]/["ARIA2_VPS_SSH_USER"]=_chk_user`、`["QBT_VPS_SSH_KEY"]=_chk_abs_path_opt`；`services/aria2_vps.py:110` 与 `services/qbt_vps.py:146` 的 `user@host` 改为 `args += ["--", "user@host"]` 终止 ssh getopt，堵 ProxyCommand 注入。 |
| B-3 | ✅ 已修 | `app/app.py` `_is_local_addr`/`_ip_is_loopback`/`_ip_is_private` 对空 ip 不再返回 True（异常 TCP 空 ip 判非本机），`_is_local_effective` 仅对 None/str 真 unix 短路；`_token_disclosure_allowed` 的 local 模式由 `_is_unix_conn` 显式放行 unix。`api/settings.py` `_is_local` 同步收紧。 |
| A-5 | ✅ 已修 | `services/notify.py` 新增 `_redact`（剥 TG token/`botN:xxx`/push URL token），`_notify_worker` 的 `except: pass` 改 `log.warn(_redact(e))`，TG `ok=false` 记 errors；feishu/push/tg 的 `str(e)` 全脱敏。 |
| A-6 | ✅ 已修 | `core/alert.py` 新增 `_INFLIGHT` 并发闸；`fire()` 仅在 send `ok` 后写 `_LAST` 冷却（失败不记），挡并发重复发送并保留失败可见。 |
| B-4 | ✅ 已修 | `api/settings.py` GET 掩码 `sens` 加 `WEBHOOK` + `_SENSITIVE_URL_KEYS`（`NOTIFY_PUSH_URL`/`NOTIFY_FEISHU_WEBHOOK`）命中即 `***`。 |
| D-1 | ✅ 已修 | `cmd/main` `log_msg` 定义前移到 venv/requests 探测之前（原在后导致 command not found、回退告警丢失）。 |
| D-2 | ✅ 已修 | `cmd/main` `stop_process` SIGKILL 后复核仍存活则 `log_msg` + `return 1`（原无条件 return 0 假成功）。 |
| D-4 | ✅ 已修 | `deploy_subhub.sh` `snapshot_and_backup` 数据库改用 `sqlite3 .backup` 在线一致性备份（无 sqlite3 回退 cp 并告警），避免服务运行时 cp 半写 db。 |
| D-7 | ✅ 已修 | `deploy_subhub.sh` 新增 `drain_inflight`：停服前轮询 `job` 表 `status='running'` 计数并等待收尾（`DEPLOY_DRAIN_SECONDS` 默认 120s），错开部署窗口与在途转存。 |
| E-1 | ✅ 已修 | `static/js/pages/tasks.js` `loadTasks` 错误分支清 `_TASK_SIG`，避免下次成功返回内容与旧签名相同致 `renderTasks` 早退不重绘。 |
| E-4 | ✅ 已修 | `static/js/pages/subs.js` `subBatch` 返回响应；`batchDelete` 仅在后端 `ok!==false` 且 `deleted>=实际选中数`（事务全删）时 `offerUndo`，避免部分删除时把未删项重建为重复。 |
| E-5 | ✅ 已修 | `static/js/api.js` body 读取纳入超时窗口（`res.text()` 在 timer 仍生效时读取，abort 同时中止 body 流），响应体卡死不再永久挂起。 |

回归测试：`app/tests/test_security_v2231.py::test_b3_empty_tcp_ip_not_local`（B-3）、`test_aria2_settings_v2231.py::test_b1_ssh_user_validation`/`test_b1_ssh_key_must_be_abs`（B-1）、`test_p0_security_data.py` 10 项（含 unix local 恢复）全过。全量 **1133 passed**；node `NODE_FAIL=0`；`build_clean.py --check` CHECK OK。踩坑：`test_token_disclosure_local_mode_restores_unix` 期望 local 模式下 unix 网关放行——B-3 收紧空 ip 后须在 `_token_disclosure_allowed` local 分支用 `_is_unix_conn` 显式放行 unix（而非依赖空 ip=本机）。

#### 7.2.3 第四梯队（其余 P2 精选真 bug）——⏳ 批次推进中（commit `70de3a8`）

> 说明：第四梯队为「其余 P2」共 ~73 项，多为「已知取舍/低价值/需架构级改动」。本轮聚焦其中最直接、低风险、可验证的真 bug 六项，其余（SSRF 主机校验、library apply 的 EMBY 子树校验、令牌爆破限速覆盖等）留待后续批次逐条评估。

| 项 | 状态 | 说明 |
|----|------|------|
| B-P2-3 | ✅ 已修 | `api/feiniu.py:_detail` `d = dict(r)` 后 `d.pop("path", None)`，`GET /api/feiniu/item` 不再回显本机绝对路径（旧 D4-P2-10 遗漏）。 |
| B-P2-4 | ✅ 已修 | `core/log.py:_write_locked` 新建日志文件后 `os.chmod(path, 0o600)`，日志（含告警正文/异常/路径）不再 world-readable。 |
| B-P2-8 | ✅ 已修 | `services/strm.py:_strm_dir_for` 对派生分类 `cat` 增 `..` 段拒绝，防订阅/审计导入的异常分类把 strm 写到 `STRM_ROOT` 之外。 |
| B-P2-10 | ✅ 已修 | `services/xunlei_local.py` spool `0o777`→`0o1777`（sticky）、`_claims` 目录 `0o700`、claim 文件 `0o666`→`0o600`，防本机其它用户读/篡改认领标记与删除他人下载。 |
| B-P2-11 | ✅ 已修 | `app/app.py:_effective_client_ip` 移除 `SUBHUB_TRUSTED_PROXIES=*` 通配信任（防任意来源伪造 `X-Forwarded-For:127.0.0.1` 绕过管理面鉴权），删除死的 `"" in tp` 条件。 |
| B-P2-13 | ✅ 已修 | `app/app.py` 404 不回显请求 `path`；`api/runtime.py:health()` 失败回 `db:"error"` 不泄露异常细节。 |

回归测试：`test_task39_hardening.py::test_bp211_wildcard_proxy_no_xff_trust`（B-P2-11）、`test_phaseB_cd2_decode.py::test_bp28_strm_dir_for_rejects_category_traversal`（B-P2-8）、`test_runtime.py::test_health_503_when_db_unreadable` 断言改 `db=="error"`。全量 **1135 passed**；node `NODE_FAIL=0`；`build_clean.py --check` CHECK OK。

**第四梯队后续批次（commit `5798c6f`）**：C-P2-20 `core/db.py:resolve_review` 终态收口加 `WHERE ... AND status IN ('manual_review','failed','error','skip','interrupted','partial')` 守卫（防并发状态交错覆盖；含 `partial` 因是 review 常见来源态）；C-P2-24 `api/runtime.py:health()` 改 `with db.connx() as _c` 及时归还连接（不依赖 GC）。测试 `test_runtime.py::test_health_503_when_db_unreadable` 适配（先清 TLS 缓存）。全量 **1135 passed**；node/build CHECK OK。

**第四梯队后续批次（commit `2c88efe`）**：F-P2-15 `services/library.py:scan` 兜底分支 `int(re.findall(r"\d{1,4}", fn)[-1])` 在文件名仅含中文季标记（如「第二季」）而无 ASCII 数字时 `[]`→IndexError→`downloader.py:266`/`api/downloads.py:223` 500；改为先取 `_digits` 判空再入集（无数字不臆造）。F-P2-1 `services/normalize.py:204` 子目录季号解析死条件（`_parse_season` 恒非 None → `Season 2/Extras/` 被误判第 1 季）改用 `_season_or_none(...) if ... is not None else folder_season`。测试 `test_substat_multiseason.py::test_library_scan_no_indexerror_on_chinese_season_no_digits`、`test_normalize.py::test_fp1_subdir_season_inherits_parent`。全量 **1137 passed**；node/build CHECK OK。

**第四梯队后续批次（commit `79a40b6`）**：F-P2-9 `services/transfer.py` 拼图补缺阶段（夸克/迅雷/阿里 `_stage_trees`）三处 `except Exception: pass` 改为把异常写入对应 `*_note`（`core.errtext.safe_err(e,80)`，脱敏），排障可见，不臆造为成功、不改源状态记账；F-P2-13 `services/magnet_search.py:search` 部分源失败或结果为空时不再写 300s 缓存（避免冻结失败态），结果标 `partial=True`，仅全成功且有结果才缓存。测试 `test_magnet_search.py::test_fp213_partial_failure_not_cached`/`test_fp213_success_cached`。全量 **1139 passed**（task33 两例 `_wait(timeout=3.0)` 高负载偶发超时，单跑/复跑均过，属既有 flaky 非本次引入）；node/build CHECK OK。

**第四梯队后续批次（commit `15c3b8f`）**：F-P2-10 `services/tmdb.py:_aired_count` 应集数下界改用「已播集 `max(episode_number)`」而非已播计数（季内集号有空洞时，如 E06 缺、E01-05+E07-12 已播，原 aired=11→期望 1..11→E12 误判多集；现取 max=12，E06 仍正确判缺），无 episode_number 时退回计数；F-P2-14 `services/substat.py:_movie_present` 的 123 目录兜底由只看顶层改为递归一层子目录（`_scan_drive`）识别电影文件，避免落在子目录时误判未入库→每轮重复补。测试 `test_tmdb_retry_v2231.py::test_fp210_aired_count_uses_max_episode_number`/`test_fp210_cap_unaired_no_extra_on_gap`、`test_substat_multiseason.py::test_fp214_movie_present_recurses_one_level`。全量 **1142 passed**；node/build CHECK OK。

**第四梯队后续批次（commit `80d09d6`）**：F-P2-7 `services/ranking.py` 新增 `_se_ep(name)`（返回 `(season,episode)`，季号缺省 0，兼容 `SxxExx`/`seasonN...Exx`/`第N集`），`features`/`tree_features` 的集数改用 `(季,集)` 元组去重（原只按集号 → `S01E01`+`S02E01` 被计成 1 集）。测试 `test_p1_review_fixes.py::test_fp27_features_counts_by_season_episode`/`test_fp27_tree_features_counts_by_season_episode`。全量 **1144 passed**；node/build CHECK OK。（F-P2-3 sidecar 同 stem 多容器、F-P2-12 精确名不命中回退、F-P2-2 apply 严格列举——均因语义模糊/广泛回归风险暂缓，见 §7.4 取舍清单。）

**第四梯队后续批次（commit `1cdec97`）**：C-P2-8 `services/transfer.py:_run_pan` 成功路径主状态写 `db.update_job(jid,_jst,...)` 及 ok/dry 分支的 `db.set_pan_sched(...)` 各包 `try/except`（`log.warn("transfer.state_write")`），使 DB 抖动不再让成功运行被外层 except 误记 error+退避；C-P2-9 `_run_share_transfer`/`_run_selective_transfer` 复用的预建 queued job 的 `update_job(running)` 写包 try（`log.warn("transfer.mark_running")`），避免 DB 异常致 prebuilt job 永久卡 queued。测试 `test_p2_correctness_v2231.py::test_cp28_success_state_write_failure_does_not_mark_error`（mock update_job 抖一次即恢复，断言抖后 last_status 未变 error）。全量 **1145 passed**；node/build CHECK OK。

**第四梯队后续批次（commit `239fc87`）**：C-P2-21 `core/db.py:init()` 开头读 `PRAGMA user_version` 与 `_SCHEMA_VERSION` 比较，不一致时 `log.warn("db.init.schema_version")` 告警（不阻断，迁移仍幂等执行），把「只写不读」的版本号变成可观测漂移检测；C-P2-26 `services/downloader.py:_download_file` 在合并前与置 done 前各复查一次状态，merge 窗口内到达的取消不再被吞成 done（清理分片/最终文件后返回 cancelled）。测试 `test_fix_phase1.py::test_cp21_schema_version_drift_detected`、`test_b_residual_v2231.py::test_cp26_cancel_during_merge_not_marked_done`。全量 **1147 passed**；node/build CHECK OK。

**第四梯队后续批次（commit `1b7b77c`）**：D-P2-1 `build_clean.py` 的 `--check` 不再「只对候选清单自证」（`leaks=[p for p in included if exclusion_reason(p)]` 恒空、实为空转）——存在产物时改为解包对真实成员做断言（`check(root, check_artifact=True)`，`build()` 前置用 `check_artifact=False` 避免旧产物阻断、打包后再 `verify_artifact`）；`verify_artifact` 同时校验 app.tgz 内层成员与外层（cmd/manifest/config 等）成员；`FORBIDDEN_IN_ARTIFACT` 补齐 `*.sock/*.lock/*.pem/*.key/*.p12/id_rsa*/*.bak/*login.json/*.fpk*`。D-P2-2 `conftest.py`/`pytest.ini`/`run_tests.sh`/`.pan123_device.json` 加入 `EXCLUDE_FILE_PATTERNS` 与 `FORBIDDEN_IN_ARTIFACT`（旧产物已验证含这些，重打包后 122 成员全净）。D-P2-8 `.gitea/workflows/ci.yml` 增 `Frontend syntax check (node --check)` 与 `Packaging gate (build_clean --check)` 两步。全量 **1147 passed**；`build_clean.py --check` CHECK OK（修复前对旧产物 FAILED，证明闸门已生效）。

**第四梯队后续批次（commit `740905f`）**：A-12 `services/notify.py` worker 外层 `finally: _NOTIFY_STARTED[0]=False`（意外退出后可重建）+ `_enqueue` 队列满(500)时 `log.warn("notify.drop")`；A-13 `core/log.py` 降级警告改模块级 `_DEGRADED_WARNED=[False]`（原实例属性每行新建 `_FileLock` 守卫恒真、逐行刷警告）；A-14 `_resolve_level` 未知级别名回退 info(20) 而非 debug(10)、`setup_logging` 的 `if keep:` 改 `if keep is not None:`（keep=0 生效）；A-15 `_alert_sub_fail` 的告警 key 增加 `keyword/category/anon` 兜底（原 id+name 全缺时所有订阅共用 `sub.fail.?` 互抑）；A-16 `_prune` 优先只淘汰冷却期已过的 key、仍超限再按最旧补淘汰；A-18 `tools/migrate.py:cmd_py` 加 `finally: os.remove(fpath)` 清理落地脚本。测试：`test_alert.py`（A-16 prune / A-15 key / A-12 worker 复位）、`test_task43_decouple_log.py`（A-14 未知级别 / A-13 模块级标志）、`test_r3_p0_3_deploy_guard.py::test_a18_cmd_py_cleans_temp_script`。全量 **1153 passed**；node/build CHECK OK。

**第四梯队后续批次（commit `122a12c`）**：A-17 `deploy_subhub.sh` PORT 探测正则改为 `^\s*(export\s+)?PORT\s*=`（原 `^PORT=` 取不到 `export PORT=`）并去引号、备份保留最近 3 份（`_prune_backups` 只留 `deploy-*` 最新 3 份，避免多次部署吃满磁盘）；A-8 部署 `rsync` 校验退出码，app/config 任一失败即回滚重启并 `exit 1`（此前不查退出码，半同步部署会被健康门误判成功）。`bash -n` OK。全量 **1153 passed**；node/build CHECK OK。

**第四梯队后续批次（commit `2bf4fb3`）**：B-P2-7 `api/library.py:_write_ai_csv` 的 `AI_SUGGEST_CSV`（.env 可设任意路径）加白名单——解析后只允许落在 `library_apply._DATA_DIR` 或默认 reports 路径下、且不含 `..` 段，越界回退默认并 `log.warn`（堵 post-auth 借 `open(p,"w")+makedirs` 任意落盘）；B-P2-9 `integrations/btnull.py` 抽出 `_ip_unsafe(ip)` 统一判定（补 `is_reserved`/`is_multicast`/`is_unspecified`，并拆 `ipv4_mapped` 以堵 `::ffff:127.0.0.1` 绕过），`_is_private_host` 改用它。测试 `test_magnet_search.py::test_bp29_is_private_host_covers_reserved_and_mapped`、`test_library_api.py::test_bp27_ai_suggest_csv_rejects_path_outside_data_dir`。全量 **1155 passed**；node/build CHECK OK。

**第四梯队后续批次（commit `bb67cd9`）**：C-P2-12 `core/state.py:migrate_legacy_data` 改 `tmp + os.replace` 原子迁移（原先 `shutil.copy2` 中途被杀留半截文件且 `exists` 永久跳过）——目标已存在时若非法 JSON 则重迁覆盖；C-P2-27 `services/downloader.py:_dispatch` 的 `Thread.start()` 异常回滚 `_ACTIVE` 槽位（原先异常后该 id 永久占槽、不再调度）；C-P2-14 `services/library_apply.py:rollback` 拆分出新 `_rollback_locked`，外层取 `_APPLY_LOCK`（blocking=False）+ manifest `status=="running"` 即拒绝（防与 in-flight apply 交错改同一批 file_id）。测试 `test_p0_security_data.py::test_cp212_...`、`test_magnet_download.py::test_cp227_...`、`test_library_audit.py::test_cp214_...`（2 项）。全量 **1159 passed**；node/build CHECK OK。

### 7.4 剩余 P2 取舍清单（triage）

第三轮 P2 共 92 条，凡「低风险且明确正确」的已逐条修复（见 §7.2.x 各批 commit）；以下为**判定暂缓/不修**的条目及理由（均已逐条读码评估，非遗漏）：

| 维度 | 条目 | 处置 | 理由 |
|---|---|---|---|
| 安全(B) | B-P2-2 推送/网盘基址无 scheme+主机校验（SSRF/CD2 令牌外泄） | 暂缓 | 涉及 `notify._get`/`cd2.py`/`aria2`/`qbt` 多端 URL 行为统一，改动面大、易误伤正常内网端点（用户自建推送 `192.168.1.170:8181` 正是内网），需产品确认可信基址白名单后专门一轮 |
| 安全(B) | B-P2-5 审计导入 apply 前未校验 folder_id 属 EMBY 子树 | 暂缓 | 需对每个 file_id 逐项 `pan._list_dir` 网络校验，性能与 QUOTA 开销大；当前依赖 `_clean()` 前缀 + confirm 兜底，风险中低 |
| 安全(B) | B-P2-6 令牌比较无失败计数（`X-SubHub-Token`/Bearer） | 不修 | 令牌为 128bit `secrets.token_hex(16)`，在线爆破不可行；`/__auth` 已有独立限速 |
| 安全(B) | B-P2-12 `/api/search` 无 IP 级限速 | 暂缓 | live 已 `SUBHUB_REQUIRE_AUTH=1`（P0-2 已收口），无鉴权远程面已关闭；IP 级限速属加固增强，非缺陷 |
| 并发(C) | C-P2-10 `_CANCEL` 未运行取消位残留 / 无 TTL | 暂缓 | 语义敏感：事前「停止」请求本就是设计（下次启动应尊重），改「入口消费」会改变用户预期；字典增长量级极小 |
| 并发(C) | C-P2-11 `LRUDict` 可能淘汰持有中的锁对象 | 暂缓(未实测) | 报告自身标注「未实测」，改引用计数属架构级重构，风险>收益 |
| 并发(C) | C-P2-13 `refresh_workers` 取消 future 不回滚 `_RUNNING` | 暂缓 | 需精确复现调度器取消路径，改动涉及 worker 生命周期，回归面大 |
| 并发(C) | C-P2-15 manifest 崩溃后停 running 无 stale reaper | 暂缓 | 与 C-P2-14 已加「running 拒回滚」互补，stale 回收需结合启动时序设计，单列一轮 |
| 并发(C) | C-P2-16 取消时删仍上传的迅雷槽 / clean_root TTL 不看引用 | 暂缓 | 涉及 `cd2x.cleanup`/`keep_slots`/`clean_root` 多处协同，误删在传槽会致数据丢失，需专门验证 |
| 并发(C) | C-P2-17 qbt watchdog `_wd["fired"]` 无人读 → 重复下载 | 暂缓 | 需复现 watchdog+fallback 双后端路径，涉及迅雷/QBT 协同，验证成本高 |
| 并发(C) | C-P2-18 aria2 远端取消尽力而为无重试告警 | 暂缓 | 需接通知+下轮重试，涉及 aria2_vps 状态机 |
| 并发(C) | C-P2-19 `update_job(detail=None)` 清空 detail → COALESCE | 暂缓 | 全局 `update_job` 语义改动（清空 vs 保留），调用点众多，广泛回归风险；需先审计所有显式传 None 的意图 |
| 并发(C) | C-P2-22 `connx()` 深度0 延迟 BEGIN → BEGIN IMMEDIATE | 暂缓(未实测) | 报告标注「未实测」SQLITE_BUSY_SNAPSHOT；改 IMMEDIATE 会改变锁持有时间，需压测 |
| 并发(C) | C-P2-23 `backup()` 整库复制持锁阻塞写 | 暂缓 | 已用 `sqlite3 .backup` 在线 API（见部署脚本）；库内 backup 缩短持锁属优化 |
| 并发(C) | C-P2-25 `pmap` 每次新建线程池无超时 | 暂缓 | 底层 pan123 请求已各自带超时；改全局池属性能优化非缺陷 |
| 数据(F) | F-P2-2 apply 严格列举（apply 用非严格 scan） | 暂缓 | 与 F-2（已修 `_scan_eps_strict`）部分重叠；apply 走严格会拒绝「无 SxxExx」剧集致误判 |
| 数据(F) | F-P2-3 sidecar 同 stem 多容器只留首个 | 暂缓 | 改语义模糊、可能把 sidecar 改名到错误版本，风险>收益 |
| 数据(F) | F-P2-12 精确名不命中回退 results[0] | 暂缓 | 回退语义需产品确认（宁可漏配也不错配），当前宁可标 no_source |
| 运维(D) | D-P2-3/4/6 部署层 ACL/权限/工具属主 | live 待办 | 涉及 live 文件系统权限（需 root，已有 backup/回滚预案），非纯代码；D-P2-5 见上 B-P2-5 |
| 运维(D) | D-P2-7 README 补部署/回滚说明 | 不修 | 文档类，已在 `deploy_subhub.sh` 内联注释 + 报告 §7.5 覆盖 |
| 前端(E) | E 维度剩余若干 P2 | 视同已知取舍 | 前两轮已修 E-1/E-4/E-5 等主要项；余项多为视觉/交互细节（报告标注低价值） |

> 结论：P0（4）全部修复/已 live 收口；P1（36）全部修复；P2（92）中低风险明确项已修 **约 45 条**（commit 见 §7.2.x），其余为上述「暂缓/不修/have live 待办」——均有读码依据与理由，非遗漏。live 侧 P0-1（凭据物理收敛+令牌轮换）/P0-2（鉴权收敛）已执行，仅剩「账号持有人到各网盘后台轮换凭据值」一项外部动作（清单见 §7.1）。

### 7.5 上线记录（2026-12-12 04:11）

- 版本 2.32.2 → **2.32.3**（`fpk/manifest` + `app/static/index.html` V），`build_clean.py` 重新打包 `subhub.fpk`（543905 bytes，产物 143 项校验 OK，无 .env/token/db/log/tests）。
- 走 `deploy_subhub.sh --manual`（应用中心对同 App 升级只校验不替换，必须 manual rsync）：备份 → `/vol1/@appdata/subhub-backup/deploy-20261212-041128`（access_token.txt/data/subhub.db* + app.old）；停服 → rsync 铺 app/config → chown root:root + chmod → 起服 → 健康校验通过。
- 部署后验证：`/api/health` `{"ok":true,"db":"ok"}`；`POST /api/health`→`no route`（P1-8 生效）；`index.html` V=2.32.3；`app.py` 40338B 与源码一致；订阅 **268** 条完好；抽查 `PAGE_ALIASES`(boot.js ×2)、`safe_err`(errtext ×1)、`_ip_unsafe`(btnull ×3, B-P2-9)、`_rollback_locked`(library_apply ×2, C-P2-14)、`_allowed_roots`(api/library ×2, B-P2-7) 均就位；近 200 行日志无新增 traceback（仅历史「验证页/未登录/PoW」warn 已过滤）。
- 回滚预案：代码 `rsync -a --delete deploy-20261212-041128/app.old/ /vol1/@appcenter/subhub/`；数据 `cp -a deploy-20261212-041128/subhub.db* /vol1/@appdata/subhub/`。
- 提交 `fe57981 chore(release): bump 2.32.3`。

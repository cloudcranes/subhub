# SubHub 第四轮代码审查（R4）汇总 — 2026-12-12

## 1. 范围与方法

- **基线**：镜像仓库 `/tmp/subhub-github-1796741758` HEAD `8fbefbf`（R3 修复区间 `8ba1cb5..8fbefbf`，64 文件 +1859/-153，非测试 +1141/-150）。live 已上线 2.32.3（2026-12-12 04:11，`deploy_subhub.sh --manual`，pid 305028，监听 `0.0.0.0:8788`）。
- **源码根**：`/vol3/1000/code/movies/fpk`（**不是 git 仓库**；镜像仓库是唯一 git 事实源，布局不同：源码 `fpk/app` + 根 `migrate.py`，镜像 `app/` + `tools/migrate.py`）。
- **方法**：6 个只读子代理并行（维度见 §2），父 agent 独立复核关键条目（读码 + root 只读实测 live）。**本轮只审查，未改任何源码/配置/live，未构建、未部署。**
- **报告格式**（按用户既定偏好）：每条带 `文件:行号` + 触发条件 + 后果 + 证据等级（`[已核实]` 读码确认 / `[静态推断]` 未运行验证）；P0=崩溃/数据丢失/安全，P1=功能缺陷/竞态/泄漏，P2=可维护性；不凑数，单维度上限 40 条；末尾「已确认无问题」清单。
- **取证边界**：子代理（uid 928 Harness）无权读 `/vol1/@appdata/subhub`（`subhub:subhub 750`）与 `/vol1/@appdata/subhub-backup`（root 700），涉及 PKGVAR 内容的结论由父 agent 用 root 只读实测补齐（`sshpass -e ssh root@127.0.0.1`，仅 grep/ls/stat//proc 读取）。

## 2. 维度与原始计数

| 维度 | 报告文件 | P0 | P1 | P2 | 合计 |
|---|---|---|---|---|---|
| R4-A 修复回归 | `R4-A-regression.md` | 0 | 6 | 25 | 31 |
| R4-B 安全面 | `R4-B-security.md` | 4 | 6 | 11 | 21 |
| R4-C 数据与并发 | `R4-C-data-concurrency.md` | 3 | 11 | 13 | 27 |
| R4-D 运维/部署/打包 | `R4-D-ops.md` | 0 | 13 | 14 | 27 |
| R4-E 前端 | `R4-E-frontend.md` | 0 | 7 | 33 | 40 |
| R4-F 业务链路 | `R4-F-business-flow.md` | 2 | 12 | 19 | 33 |
| **原始合计** | | **9** | **55** | **115** | **179** |

**去重后（跨维度同一根因合并，父 agent 判定）**：**P0 6 项、P1 41 项、P2 108 项**。合并项：review 永不解除（A-P1-1 = C-02）、`sub_magnet` 兜底季号 0（A-P1-6 = F-P1-1 = F-P1-2）、`_dir_lock` 无 TTL + LRU 淘汰（A-P1-4 = C-08）、tmdb `max_ep` 口径（A-P1-5 = F-P2-7）、`_run_pan` 未接 `_final_job_status`（C-06 = F-P2-11）、`cmd/main:119` restart 吞返回值（D-P1-11 = A-P2-19）、deploy rsync 失败不回滚/不重启（D-P1-5 = A-P2-20）、`drain_inflight` 吞 sqlite3 报错（D-P1-3 = A-P2-21）、`local_strm_existing` 与 substat 口径不一致（F-P0-1 = F-P2-9）、reap 结果前端不可达（E-P1-3 = E-P1-4）。

## 3. 父 agent 独立复核结论

### 3.1 已逐行读码确认成立（关键项）

| 项 | 位置 | 复核要点 |
|---|---|---|
| **review 永不解除 + 假成功** | `app/core/db.py:1218-1226` / `:1381-1384`、`app/services/transfer.py:1904-1910` | `flag_review` 只写 `review=1, stage='manual_review'` **不改 status**；收尾把 status 写成 `done`/`fail`；`resolve_review` 白名单是 `('manual_review','failed','error','skip','interrupted','partial')`——**是 `failed` 不是 `fail`，且不含 `done`**；无 `cur.rowcount` 判定；无条件 `return {"ok": True, ...}` → UPDATE 命中 0 行，`review` 永不归零、接口每次假成功。**C-P2-20 修复引入的回归**（A-P1-1 = C-02） |
| **复核明细被覆盖 + 修正写错台账行** | `app/core/db.py:923-936` / `:1235-1268` / `:1274-1300` | `update_job` 的 `UPDATE job SET status=?, message=?, detail=?, stage=?` **无条件回写 detail（None→NULL）**（此前 R3 记录的「COALESCE 保留旧值」判断有误）；`flag_review` 写的 `{"raw_name","category","path"}` 被收尾 `db.update_job(jid, _jst, msg, res)`（`transfer.py:1628`）整块覆盖 → 复核卡片 `raw_name`/`path` 为空；`_find_review_item` **job_id 优先**（`SELECT ... WHERE job_id=? ORDER BY id DESC LIMIT 1`）→ 人工修正写进**另一个文件**的台账行。`common.update_job` 的 `detail or {}`（`services/common.py:71-79`）同样把已有 detail 覆盖成 `{}` |
| **`sub_magnet` 兜底季号 0 是死代码** | `app/services/sub_magnet.py:165-178` / `:329-332` | 兜底 `eps=[(0, int(_ep))]`；过滤 `if season_no > 0 and int(s) != season_no: continue` → 订阅带季号（常见）时兜底条目整包丢弃，**R3 F-1 对最常见场景无效**；`season_no==0` 时落 `S00Exx` 且与 `_ex_pairs`（`int(default_season or 1)`）键不等 → 去重失效重复下载 |
| **`match._title_match` 包含方向写反** | `app/services/match.py:51-63` / `:111-112` | `tn = _norm_title_ws(title)`（`title = mi.get("title")` 是**候选标题**），判据 `tn in _norm_title_ws(cand)`（`cand` 是订阅 name/keyword）→ 实现成「候选标题被订阅名包含」，原意（D2-P2-18 提交注释）是「候选标题包含剧名」。订阅「斗罗大陆」+ 候选「大陆」拿 1.0 → `SHADOW=0`+`STRICT=1` 下误转存；真正稀释场景拿不到 1.0。默认 `SHADOW=1/STRICT=0/DROP=0` 只注解，**live 当前无影响** |
| **`local_strm_existing` 不走 `categories.rel`** | `app/services/episodes.py:434-442` | `cdir = os.path.join(root, str(category).strip("/"))`，对照 `substat.py:92-96` / `strm.py:56-58` 都用 `categories.rel(cat)` 剥 `EMBY/` → 电影分类（`华语电影` → rel `电影/华语电影`）与自定义分类下恒返 None。**Tier2 F-5 只改了 substat，漏了 episodes** |
| **tmdb `max_ep` 口径冲突** | `app/services/tmdb.py:490-511` | `_val = max_ep if max_ep > 0 else aired`；函数注释自陈原意是修「空洞被误判多集」，副作用是空洞处为**未排期占位集**（有 `episode_number` 无 `air_date`）时占位集被计入应集数 → 去下载未播集。两目标互斥，需按「已播集合是否连续」择一 |
| **`_dir_lock` 无 TTL + LRU 淘汰** | `app/services/transfer.py:301` / `:322-331` / `:2024-2047`、`core/cache.py` | `_RUN_LOCKS = LRUDict(2048)` 超限 `popitem(last=False)`；C-1 把持锁时长从「主线程返回」拉长到「daemon 线程真正结束」→ fn 永不返回则锁永久持有（同目标后续全部 `skip`，需重启）；持锁期间被 LRU 淘汰则互斥失效。**C-1 放大已知 C-P2-11** |
| **downloader watchdog 无 `_ACTIVE` 守卫** | `app/services/downloader.py:648-690` / `:159-177` / `:191-197` | `if (not alive) or stale_hb:` → `_ACTIVE.discard` + 复位 `queued`，**无 `tid in _ACTIVE` 判定**，docstring 自称有（注释与实现相反）；`_dl_touch` 刷新的是 `run_started_at`（心跳语义成立）。触发需心跳中断 > `DOWNLOAD_STALL_SECONDS=1800s`，即 `_merge_parts`（无超时）阶段单个大文件合并 >30 分钟 |
| **`cd2:` root 通道 payload 零校验** | `app/api/reap.py:111` / `:216` / `:282-306`、`tools/migrate.py:1899-1902` / `:1434-1536` | `_ALLOWED_ROOT_PREFIXES=("deploy:","cd2:","strm-orphans:")` 只做前缀匹配（R3-P0-3 只加固了 `deploy:`）；`POST /api/reap/preview` **不需 `confirm`**；`cmd_cd2` 无 `--apply` 判断、以 root 执行，且实现三个未声明 op：`exportcfg`（tar CD2 配置含 `api_tokens.json`，`out` 无校验 + `chmod 0644`）、`dbexport`（整库 `con.backup()` + 0644）、`lsconfig`；`url` 返回任意云盘文件下载直链经 stdout 回传；`delete`/`move`/`rename`/`copy`/`share` 任意破坏。**live 当前不可触发（见 §5）** |
| **`cmd_spool_copy` 0777/0666 + 跟随 symlink** | `tools/migrate.py:1654-1730` | `os.chmod(dst,0o777)` / `os.chmod(tgt,0o666)` / `os.chmod(out_dir,0o777)`，全程无 `islink`/`O_NOFOLLOW`；`/tmp` 在 spool_roots 内（1777，任意本地用户可写） |
| **`STRM_ROOT` 不在 `_ENV_CHECKS`** | `app/api/settings.py:196-204` / `:490-511` / `:179` / `:569` | `_ENV_ABS_PATHS`/`_ENV_REL_PATHS` 均无该键；`_RESTART_REQUIRED_KEYS` 含它但只影响返回标记；`PROTECT` 只作用于 `/api/settings/delete`（不阻止改值）→ 改 `STRM_ROOT` 后 spool_roots/allow_root 跟随，`deploy:spool:<src>:/etc/x` 双层通过 |
| **settings 明文回令牌 / 无 `***` 写入守卫** | `app/api/settings.py:371-381` / `:490-511`、`app/app.py:295-314` | GET 回完整 `"token": tok`（闸门默认 `SUBHUB_TOKEN_DISCLOSURE=loopback`，live 未设）；POST 写入循环无「值等于 `***` 则跳过」，仅前端 `settings.js:158` 规避 |
| **`str(e)` 未脱敏** | `api/downloads.py:136`、`api/reap.py:49`、`api/settings.py:665` | 500/失败分支直接回 `str(e)`（R3 D4-P2-11 的 `safe_err` 未覆盖这三处） |
| **部署/CI/版本事实** | `.gitea/workflows/ci.yml:38`、`manifest:2`、`cmd/main:119`、`cmd/*` 回调 | CI 跑 `python3 fpk/build_clean.py --check` 但仓库根**无 `fpk/`**（D-P2-8 引入即失败）；镜像 manifest 停在 `2.32.2` vs 源码/live `2.32.3`；`restart) stop_process; start_process ;;` 吞 D-2 的 `return 1`；5 个回调 `>/dev/null 2>&1 || true` 吞全部失败；无 sqlite3 → 备份退回 `cp -a subhub.db*` 热拷贝、`drain_inflight` 整体跳过（2026-12-12 04:11 部署日志实证） |
| **残留文件** | `/vol3/1000/code/movies/` | `.xl_run_20261202-232414.py`（root:root 2500B，`cmd_xl` 无 finally 清理）、`.deploy_run.sh`（root:root 1018B）+ **91 个 `subhub.fpk.*.bak`**（`cmd_deploy` 无 `set -e`） |

### 3.2 父 agent 更正 / 降级

| 项 | 子代理原结论 | 父 agent 判定 |
|---|---|---|
| R4-D P1-10 | 「live 之所以可用，只能是 `.env` 指向工作区 `migrate.py`」 | **不成立**。root 实测 live `.env` **无 `MIGRATE_PY`**（`/proc/<pid>/environ` 亦无），APPDEST 下无 `tools/migrate.py`/`migrate.py` → `core/state.py:103` 得 `""` → `services/reap.py:12` `os.path.exists("")` False → **`/api/reap/*` 全部返回 `migrate.py not found`，root 通道在 live 完全不可用且无任何告警**（热缓存清理/strm 维护/spool/pathfix 全部静默失效）。结论改为「功能当前缺失」，修法不变 |
| R4-B P1-4 / P2-5 | 源码树副本权限 0755 暴露 | **live 不成立**。实测 live `app.log` `-rw------- root root`、`.env` `-rw------- subhub subhub`、`subhub.db` `-rwx------ subhub subhub`、APPDEST `app.sock` `srw-rw---- root root`、`subhub-backup` `drwx------ root root` |
| R4-B P0-4 | `MIGRATE_PY` 与 `STRM_ROOT` 均可经 `POST /api/settings` 注入 | **MIGRATE_PY 半边不成立**（该键不在 `config.ENV`，写入循环 `if k not in config.ENV: continue`）；`STRM_ROOT` 半边成立（热生效） |
| R4-C-03 | P0（downloader 双线程写同一文件） | **建议降级 P1**：需 `_merge_parts` 单文件合并 >30 分钟才命中 |
| R4-F P0-1 | P0（`local_strm_existing` 口径） | **建议降级 P1**：正常路径回落 `existing_episodes` 结果正确（仅多一次全量扫描），危险分支需目标顶层存在含 SxxExx 的残留文件 |
| R4-F P0-2 | P0（123 原生写入目录与去重目录不一致） | **建议降级 P1（待实测）**：`[静态推断]`，无运行证据 |
| R4-C-01 前提 | — | 父 agent 早前记录「`update_job(detail=None)` 用 COALESCE 保留旧值」**有误**，以本轮读码为准（无条件回写） |

### 3.3 未逐条复核（保留子代理结论）

R4-A P1-2/P1-3 与 P2 全部；R4-C 04..07、09..27；R4-D 全部 P2 除 P2-10/P2-12；R4-E 全部（该子代理已按既定偏好加载两条前端审查经验约束）；R4-F P0-2、P1-3..P1-10、P1-12 与全部 P2。

## 4. P0 清单（去重 + 父 agent 定级后）

| # | 项 | 位置 | live 可触发性 |
|---|---|---|---|
| P0-1 | 复核项永不解除 + 每次处置假成功 | `core/db.py:1381-1384`（+`:1218-1226`、`transfer.py:1904-1910`） | **可触发**（功能阻断 + 数据正确性） |
| P0-2 | 复核明细被收尾覆盖 + 人工修正写进错误台账行 | `core/db.py:923-936` / `:1246-1268`、`transfer.py:1628` | **可触发**（台账是审计与跨分类查重依据） |
| P0-3 | `cd2:` root 通道 payload 零校验（导出 CD2 全量凭据 / 任意云盘删除搬运 / 下载直链外带） | `api/reap.py:111`/`:216`/`:282-306`、`tools/migrate.py:1434-1536` | **当前不可触发**（`MIGRATE_PY` 缺失），补配置即刻可利用 |
| P0-4 | `cmd_spool_copy` 0777/0666 + 跟随 symlink（root 通道） | `tools/migrate.py:1654-1730` | 同 P0-3 |
| P0-5 | unix 网关路径全量免鉴权（写配置 / reap / 重启） | `app/app.py:104-107` / `:183-184`（`_is_unix_conn` 只接到 `GET /api/access_token` 一条路径） | **需前提**：fnOS 网关对非管理员开放 `/app/subhub/*`（`[静态推断]`）；`app.sock` 仅 root 可直连 |
| P0-6 | `STRM_ROOT` 可经 `POST /api/settings` 改写 → 打开 `/etc` 等任意路径搬运 | `api/settings.py:196-204` / `:490-511` | 可触发（需 mgmt 令牌；回环/受信 LAN 免令牌） |

## 5. live 现状（root 只读实测）

- `.env`：`12:STRM_ROOT=/vol2/@team/Downloads/strm/123`、`49:SUBHUB_REQUIRE_AUTH=1`、`53:SUBHUB_BIND=0.0.0.0`、`55:SUBHUB_TRUST_LAN_WRITES=0`；**无 `MIGRATE_PY`、无 `SUBHUB_TOKEN_DISCLOSURE`（默认 loopback 生效）、无 `SUBHUB_ALLOW_PY`、无 `SUBHUB_TRUSTED_PROXIES`**。
- **`MIGRATE_PY` 缺失是本轮最重要的 live 事实**：`/api/reap/*` 全部返回 `migrate.py not found` → P0-3/P0-4 潜伏，但同时意味着热缓存清理、strm 维护、spool 搬运、pathfix 在生产**功能缺失且无告警**。
- 权限：`.env` 0600 subhub、`subhub.db` 0700 subhub、`app.log` 0600 root、`subhub-backup` 0700 root、`app.sock` 0660 root、APPDEST `drwxr-xr-x root:root`。
- 进程：`root 305028 1 /vol1/@appdata/subhub/venv/bin/python .../app.py`，监听 `0.0.0.0:8788`（**root 属主 → migrate/reap 通道以 root 执行**）。
- 无 sqlite3 命令；`/vol1/@appdata/subhub` 非 btrfs subvolume（不能快照）。
- 268 条订阅完好；LAN 无令牌 `/api/settings` = 403（R3 P0-2 仍生效）。

## 6. 建议修复梯队

**第一梯队（数据/功能正确性，改动小、收益最大）**
1. P0-1 `resolve_review`：收口条件改 `WHERE id=? AND review=1`（或白名单补 `done`/`fail`），按 `cur.rowcount` 返回 `ok:False`。
2. P0-2 `update_job`：`detail=None` 时不改写 detail（或 `flag_review` 写独立列）；`_find_review_item` 改按 `detail.raw_name` 精确匹配，`job_id` 仅兜底。
3. `sub_magnet` 兜底季号改 `season_no or 1`（并让 `_ex_pairs` 口径一致）——R3 F-1 当前对最常见场景无效。
4. `match._title_match` 包含方向改正（`name_norm in cand_norm`）。
5. `episodes.local_strm_existing` 改用 `categories.rel` + 剥 `EMBY/`（与 substat/strm 抽公共 helper）；`existing_fast` 的 `drive_known` 分支在顶层存在子目录时一律回源。

**第二梯队（部署与生命周期可靠性）**
6. `deploy_subhub.sh`：DB 备份改 `python3 -c "sqlite3.backup"` + `integrity_check` 门（去掉 `|| true`）；`drain_inflight` 用 python 兜底且报错不吞成 0；rsync 失败先回滚 `app.old` 再起服（config 分支必须补 start）；停服后校验进程退出；回滚后补 `verify_health`；PORT 解析去行尾注释。
7. `cmd/main:119` `restart` 检查 `stop_process` 返回值；5 个回调去掉 `|| true`（失败写 `${PKGVAR}/install.log` + `exit 1`）；`upgrade_callback` 补幂等 `pip install -r requirements.txt`。
8. CI：`.gitea/workflows/ci.yml:38` 改 `python3 build_clean.py --check`；`--check` 无产物时先 build 再 `verify_artifact`；镜像 `manifest` bump 到 2.32.3；`/api/health` 回 `version`。
9. `MIGRATE_PY`：把 `migrate.py` 纳入产物（或安装期显式校验），并把 `migrate.py not found` 升级为启动期自检 + 前端可见告警。**注意：一旦补上 `MIGRATE_PY`，P0-3/P0-4 立即可利用，必须同批修完守卫。**

**第三梯队（可观测性 / 告警闭环）**
10. `notify._notify_worker` 改 `res = fn()`，errors 非空 `log.warn`；`alert.fire` 冷却记账移到真正发送成功之后（或 worker 侧回调）；`_enqueue` 队列满返回 `ok:False`；`_redact` 补 `NOTIFY_FEISHU_WEBHOOK`；`_ensure_worker` 的 `t.start()` 失败复位 `_NOTIFY_STARTED`。
11. `_run_pan` 状态写统一走 `_final_job_status`（或把 `timeout/stopped` 纳入 `db.update_job` 终态守卫）；`on_timeout` 也走守卫并双向生效。
12. `prune_history` 加 `AND review=0`；`library_apply` 启动期把无锁 `running` manifest 标 `interrupted`；`db.backup()` 不持进程级 `_lock`。

**第四梯队（安全收敛）**
13. `api/reap.py`：`cd2:` payload 加白名单 op + 路径守卫（或直接下线 `cd2:` 通道）；`cmd_spool_copy` 去掉 0777/0666 并加 `O_NOFOLLOW`；`STRM_ROOT` 加入 `_ENV_ABS_PATHS` 校验；`str(e)` 三处改 `safe_err`；settings POST 加 `***` 跳过守卫；掩码表补 URL 型键并排除 `*_FILE`/开关类误伤。

**第五梯队（前端 + 其余 P1/P2）**
14. `tasks.js` 轮询生命周期（跨抽屉串写、in-flight、签名改内容摘要）；`organize.js` 拆两个 timer 句柄；`reap.js` 接 `/api/reap/result` 分页（同时消掉输出互写）；`subs.js:390` `_alive` 纳入归档；后端 `/api/tasks` 套 `_slim_job`。
15. 其余 P1/P2 按维度文件分批（各文件末尾均附建议修复顺序）。

## 7. 已确认无问题（汇总，详见各维度文件）

- **R4-A**：`db._BOOT_TS` 守卫时区一致；`state.migrate_legacy_data` 原子替换；`downloader._dispatch` 槽位回滚；`library_apply.rollback` 锁序；`substat` 新口径与 live STRM 布局一致；`normalize.py:204` 无 NameError；`library.scan` 数字兜底；`strm._strm_dir_for` 纵深防御；`transfer_backends` F-4 形状匹配；`aria2_vps`/`qbt_vps` ssh `--` 分隔；`xunlei_local` 权限位；`api/reap._under` 无前缀混淆；`runtime.health` 不因写锁失败；`feiniu` B-P2-3；`build_clean` D-P2-1/2 打包侧闸门；前端 E-1/E-4/E-5。
- **R4-B**：`_MGMT_PREFIXES` 鉴权 fail-closed；`/api/health` 回环免令牌且不回显异常；配置优先级与 `reload()` 锁；日志轮转 2MB×3 与 flock；依赖仅 `requests==2.28.1`；manifest 权限声明与 live 属主一致。
- **R4-C**：单进程部署（`cmd/*` 无 db 导入）；`db.connx()` 嵌套 SAVEPOINT 语义；`record_item` 跨进程竞态兜底；`cleanup_orphan_runs` pan_sub 侧时序安全；`_h_batch_run` 无槽泄漏；`library_audit` 状态写全在 try 内；`xunlei_local` `O_CREAT|O_EXCL` 原子认领；`reap._RESULT_LOCK` 覆盖全部结果字典读写。
- **R4-D**：`build_clean.py` 打包安全（本次产物外层 22 项 + 内层 122 项，无 `.env`/token/db/log/tests/tools/reports）；D-1/D-2 本体/A-17/`deploy:` 白名单两级防线；排空 SQL 与表结构一致；源码树与镜像业务代码逐文件一致。
- **R4-E**：静态资源 `?v=2.32.3` 缓存 busting；D5 别名路由无遮蔽/无循环；R3 P2 守卫（runtime poll、fanart URL、batchPlan 代次、tasks 签名与 `.jdur`、DISC_GEN、`hlTitle`、media 缓存键、organize 代次、settings in-flight）；全部代次+abort+finally 完备的加载器；XSS 面全部经 `esc`/`attr`/`attrJS`（3 处可疑点因后端强制安全类型降级）；前端读取字段与后端回包全线一致。
- **R4-F**：`episodes.existing_episodes`/`_scan_eps_strict`/`plan_missing`/`plan_puzzle` 自洽；`strm._strm_count_for`/`_has_strm` 口径一致；`categories.rel`/`base`/`_normalize`；`library_audit` `scan_error` 早返回不误报缺集；`sub_magnet` 调度语义（失败返 None 不当空库）；`transfer._run_with_timeout` 三路 finally 释放锁；`transfer_backends` 目标枚举失败守卫；`magnet_search` 并发/超时/去重/排序。

## 8. 已知暂缓项（本轮无新证据，未重报）

B-P2-2/5/6/12、C-P2-10/11/13/15/16/17/18/19/22/23/25、F-P2-2/3/12、D-P2-3/4/6/7、D2-P2-7/14/17、R3 D4-P2-15/D4-P2-11（部分）/D5-P2-18。

## 9. 修复状态

### 9.1 第一梯队（已修，commit `26162ef`，全量 1179 passed / node OK / build CHECK OK）

| 项 | 位置 | 修复 |
|---|---|---|
| R4-A P1-1 / R4-C-02 | `app/core/db.py` `resolve_review` | 收尾改为 `UPDATE job SET review=0, stage='done', status='done' WHERE id=? AND review=1 AND status NOT IN ('running','queued','pending')` + rowcount 判定；0 行时返回 `{"ok": False, "code": "review_not_cleared"}`（原白名单写 `failed` 且不含 `done` → 生产命中 0 行仍返回 ok=True，复核永不解除且接口假成功） |
| R4-C-01 | `app/core/db.py` `update_job` | `detail is None` 不再把 detail 清成 NULL（改只更新 status/message/stage）；`review=1` 时用旧 detail 补齐新 detail 缺失的 `raw_name`/`category`/`path`，非复核 job 不补（收尾 `update_job(终态, msg, res)` 不再抹掉 `flag_review` 的复核线索） |
| R4-C-02 | `app/core/db.py` `_find_review_item` | 优先级改为 `raw_name+job_id` → `raw_name+sid` → `raw_name` → `name==raw_name` → `cd2_path==path` → **job_id 兜底**（原 job_id 优先会命中该 job 最后落账的行，修正写错台账行） |
| R4-F P1-1 / P1-2 | `app/services/sub_magnet.py` `plan_for_sub` | 整季包内层无 SxxExx 的兜底条目（season=0）归一到订阅季号 `int(season_no or 1)` 后再判季号与建键，不再被 `season_no > 0` 过滤丢弃（与 `_ex_pairs` 键口径一致） |
| R4-F P1-11 | `app/services/match.py` `_title_match` | 包含捷径方向改正：判「订阅名/关键词 ⊆ 候选标题」，噪声守卫也移到订阅名一侧（原方向写反，短剧名捷径永远拿不到） |
| R4-F P0-1 | `app/services/episodes.py` `local_strm_existing` | 分类改走 `categories.rel()` 并剥 `EMBY/` 前缀（与 `substat._strm_existing` / `strm._strm_dir_for` 口径一致；原直接 `os.path.join(root, category)` 在 `EMBY/电影/华语电影` 映射下恒找不到目录 → 已有 strm 被判缺失） |

回归测试：新增 `app/tests/test_r4_tier1.py`（12 项：复核解除 8 终态参数化、重跑中拒绝、二次调用如实失败、detail 保留/复核键保留/非复核不泄漏、台账行优先级与 job_id 兜底、磁力兜底季号归一、标题包含方向、`categories.rel` 目录口径）。

### 9.2 第二梯队（已修，commit `dee2d13`，全量 1199 passed / node OK / build CHECK OK）

| 项 | 位置 | 修复 |
|---|---|---|
| R4-D P1-1 | `deploy_subhub.sh` `snapshot_and_backup` | 数据库备份改 python `sqlite3.connect(src)` → `s.backup(d)` → 对备份做 `PRAGMA integrity_check`，不通过即删备份并 `die`（服务未动）；删除原「无 sqlite3 时 `cp -a subhub.db*` 热拷贝 + `|| true`」；`.env`/`access_token.txt`/`.pan123_device.json`/`*token*.json`/`*cookie*.json`/`*.login.json` 逐个 `cp -a ... \|\| die` |
| R4-D P1-3 | `deploy_subhub.sh` `drain_inflight` | 在途任务统计改用 `$_py -c` 读 `SELECT count(*) FROM job WHERE status=?`；读失败/非数字返回值 → 告警并放弃检查，不再 `\|\| echo 0` 假装「无在途任务」 |
| R4-D P1-4 | `deploy_subhub.sh` 停服后 | 新增 `/dev/tcp/127.0.0.1/$PORT` 端口释放确认循环（最多 30s）；仍监听则重新起服并 `exit 1`，不再「停服未生效就 rsync」 |
| R4-D P1-5 / P1-6 | `deploy_subhub.sh` rsync 失败与健康失败分支 | 新增 `_rollback_code()`（stop → `rsync -a --delete app.old/` 失败告警混合态 → chown/chmod → start）；app 与 **config** 两条 rsync 失败分支都改为「先回滚再起服再 `exit 1`」（原 config 分支直接 `exit 1`，把服务留在停机态）；回滚后补 `verify_health` 复核 |
| R4-D P1-13 / P2-1 | `deploy_subhub.sh` + `cmd/main` PORT 解析 | 两处统一为 `^[[:space:]]*(export[[:space:]]+)?PORT[[:space:]]*=` + `s/#.*$//` 剥行尾注释 + 去引号，并加「非数字 / 越界 1-65535 → 回退 8788 并告警」 |
| R4-D P2-4 | `deploy_subhub.sh` `EXC` | 追加 `--exclude='.env.*' '*.pem' '*.key' 'id_rsa*' '*.bak' '*.crt' '*.cer'` |
| R4-D P1-11 | `cmd/main` `restart)` | 改为 `if ! stop_process; then log_msg "restart aborted..."; exit 1; fi; start_process ;;`（原 `stop_process; start_process` 吞掉 D-2 的 `return 1`，停服失败仍启动新进程） |
| R4-D P1-12 | `cmd/install_callback`、`upgrade_callback`、`config_callback`、`upgrade_init`、`uninstall_init` | 五处 `cmd/main <动作> >/dev/null 2>&1 \|\| true` 全部改为「失败写 `${PKGVAR}/install.log`（带时间戳 ERROR）+ stderr 提示 + `exit 1`」；`upgrade_callback` 额外补幂等 `pip install -r requirements.txt`（失败只 WARN 不阻断）；`config_callback`/`upgrade_init`/`uninstall_init` 补 `PKGVAR` 定义 |
| R4-D P1-7 | `.gitea/workflows/ci.yml:38` | `python3 fpk/build_clean.py --check` → `python3 build_clean.py --check`（仓库根无 `fpk/` 子目录，该步骤自 D-P2-8 引入起必然失败） |
| R4-D P1-8 | `build_clean.py` `check()` | `if check_artifact and os.path.isfile(art)` 改为 `if check_artifact:`：有产物走 `verify_artifact`；**无产物（CI 全新 checkout）走新增 `_verify_staging()`**——按打包同一规则复制到临时目录后对副本成员做 `FORBIDDEN_DIRS_IN_ARTIFACT`/`FORBIDDEN_IN_ARTIFACT`/`REQUIRED_IN_ARTIFACT` 断言。原实现在 CI 永不执行防泄露断言（等于没有门） |
| R4-D P1-9 / P2-14 | `manifest`、`app/core/version.py`、`app/static/index.html` | 新建 `app/core/version.py`（`VERSION = "2.32.3"`）作为版本号单一事实源；`build_clean.py` 新增 `_check_version_consistency()`（manifest `version =` 与 `index.html` 的 `var V=` 必须等于 `VERSION`，否则 `check` 失败）；镜像仓库 `manifest` 由 2.32.2 同步到 2.32.3；`xunlei_trash._read_app_version()` 优先读 `core.version.VERSION`；`/api/health` 新增 `version` 字段 |

回归测试：新增 `app/tests/test_r4_tier2.py`（20 项：`/api/health` 回版本、迅雷 UA 取 `core.version`、`_check_version_consistency` 正例/manifest+index 漂移/缺 version.py、无产物时 staging 门执行、放行 `app/.env` 后 `check` 与 `_verify_staging` 必须报错、`cmd/main` restart 校验 stop 结果、PORT 剥注释、五个回调不吞失败且写 `install.log` + `exit 1`、`upgrade_callback` 补依赖安装、部署脚本一致性备份/`drain` 不吞读失败/停服确认与回滚/PORT 与排除项）。同步更新 `app/tests/test_packaging_v2231.py` 的 `_fake_tree`（补 `app/core/version.py` + manifest `version =` + `index.html` 的 `var V=`，以满足新的版本一致性门）。

### 9.3 第三梯队（已修，commit `e6e2bc6`，全量 1223 passed / node OK / build CHECK OK）

| 项 | 位置 | 修复 |
|---|---|---|
| §6-11 / R4-C P1-11 | `app/services/transfer.py` `_final_job_status` | 守卫改双向：新增模块级 `_FINAL_STATUSES`（done/fail/error/skip/skipped/partial/timeout/stopped/interrupted/orphaned）与 `_INTERRUPT_STATUSES`（timeout/stopped）；`jid` 非法（<=0 / 非数字）直接 return，不再 `db.get_job(0)`；已落定终态不被迟到的 timeout/stopped 覆盖，同时保留 C-2 正向（timeout/stopped 不被 daemon 收尾的 done/fail 覆盖）。`_run_pan` 六处终态写（`fail`/排队期 `stopped`/`timeout`/`stopped`/`_jst`/`error`）、两个 `on_timeout` lambda、重复提交 `skip` 全部改走守卫，源码内已无裸写 |
| §6-12 / R4-C P1-12 | `app/core/db.py` `prune_history` | job 裁剪 SQL 加 `AND COALESCE(review, 0) = 0`（待人工复核 job 不裁剪，否则 review 队列条目失去归属、`resolve_review` 无从关闭） |
| §6-12 / R4-C P1-12 | `app/core/db.py` `backup()` / `integrity_check()` | 去掉 `with _lock`（sqlite3 backup API 对源只读、WAL 下并发安全；持进程级锁会让全进程写入在大库备份期间全部阻塞） |
| §6-12 / R4-C P1-12 | `app/services/library_apply.py` `recover_stale_manifests()` + `app/app.py` | 启动期把仍 `status=="running"` 的 manifest 标 `interrupted`（+`interrupted_at`/`recovered="startup"`）；单进程部署下 `_APPLY_LOCK` 随进程消失，不回收则 `rollback()` 永久拒绝这些 manifest |
| §6-10 / R4-C P1-10 | `app/services/notify.py` | `_redact` 覆盖飞书 webhook（整串 + 末段 + `hook/<token>` 兜底正则）；`_notify_worker` 不再丢弃 `fn()` 返回值，业务失败（`errors` 非空 / `ok=false`）写 `log.warn("notify.failed", …)`；`_ensure_worker()` 返回 bool 且 `t.start()` 抛错时复位 `_NOTIFY_STARTED`（原标志恒 True → 队列永久停摆）；`_enqueue()` 返回 bool（队列满或 worker 不可用 → False）；`send()` 相应返回 `{"ok": False, "queued": False, "errors": ["queue_full_or_worker_down"]}`，让 `alert.fire` 不记冷却、下次可重试 |
| §6-9 / R4-D P1-9 | `app/services/reap.py` `available()`、`app/api/runtime.py` `snapshot()`、`app/app.py` 启动自检、`static/index.html` + `static/js/pages/reap.js` | `/api/runtime` 新增 `reap: {available, reason}`（**不回路径**）；启动期 `log.warn("reap.unavailable", …)`；reap 页顶部新增 `#reapwarn` 告警条（通道不可用时提示「扫描/预演/执行都会失败，请先在 .env 配置 MIGRATE_PY」）。live 当前无 `MIGRATE_PY` → `/api/reap/*` 全部失败且此前无任何告警 |

回归测试：新增 `app/tests/test_r4_tier3.py`（17 项：迟到 timeout/stopped 不覆盖七种终态、timeout 仍可覆盖 running、done 不覆盖 timeout、空 jid 不写库、transfer 源码无裸写断言、`prune_history` 保留 review=1、`backup`/`integrity_check` 在主线程持 `_lock` 时仍能完成、`recover_stale_manifests` 两项、飞书脱敏、队列满 `send` 失败、`_ensure_worker` start 失败复位、worker 记业务失败、`snapshot` 暴露 reap 可用性、`available()` 不回路径、app.py 启动自检源码断言）；同步更新 `app/tests/test_notify_push.py`（`_enqueue` 桩返回 True 以匹配新的 bool 契约）。

### 9.4 第四梯队（安全收敛，已修，commit `bf661c2`，全量 1298 passed / node OK / build CHECK OK）

| 项 | 位置 | 修复 |
|---|---|---|
| B4-P0-1 | `app/app.py` `_unix_requires_token()` / `_req_authed()` / `_mgmt_allowed()` / `handler_mgmt_denied()` / `_dispatch()` | 新增 `SUBHUB_UNIX_REQUIRE_TOKEN`（默认 `1`）：unix 连接（`handler.server.is_unix`）不再走「本机恒放行」，写闸 / mgmt 闸 / `_need` 写闸 / `/api/*` 读闸 / 首页闸全部传 `unix=` 并要求出示令牌；网关用户经既有登录页（`POST __auth`）输入一次令牌后由 Cookie `subhub_token`（Path=`SUBHUB_PREFIX`）续期。设 `0` 恢复旧行为。**未改** `_serve_unix` 的 `os.chmod(sock, 0o660)`（0600 有切断 fnOS 网关连接的风险，鉴权层修复才是真正缓解） |
| B4-P0-2 | `app/api/reap.py` `_cd2_payload_allowed()` / `_root_check()` / `handle()`；`tools/migrate.py` `cmd_cd2` | API 侧：`cd2:` payload 必须是 JSON 对象且 `op` 属于只读白名单 `mounts\|cloudapis\|tasks\|detail\|space\|list\|url`；命中 `out/dst/target/to/dest/outdir/out_dir` 或 `path/id/task_id/name/paths` 含 NUL / `..` 段一律拒。新增 `_root_check()` 返回 `(ok, 真实原因)`，preview/apply 不再固定回 `py channel disabled`。migrate 侧纵深防御：`_CD2_DISABLED_OPS`（`exportcfg`/`lsconfig`/`dbexport`）直接 `DISABLED_OP` + `return 2`（三个未声明的凭据导出 op 分支已从源码删除）；`_CD2_WRITE_OPS`（`share/copy/rename/delete/move`）无 `--apply` 则 `NEED_APPLY` + `return 2` |
| B4-P0-3 | `tools/migrate.py` `_safe_copy_file()` / `cmd_spool_copy` | 复制改为 `os.open(..., O_WRONLY\|O_CREAT\|O_TRUNC\|O_NOFOLLOW)`，源或目标是 symlink 一律 `raise OSError`（不再跟随链接写进 `/etc/passwd`、`~/.ssh/authorized_keys`）；目录权限 `0o777`→`0o755`、文件 `0o666`→`0o644`；`shutil.copy2` 调用已全部移除 |
| B4-P0-4 | `app/api/settings.py` `_is_loopback_tcp()` / `_LOCAL_ONLY_KEYS` / `_ENV_CHECKS` | `STRM_ROOT`/`MIGRATE_PY`/`PORT`/`SUBHUB_BIND` 仅本机回环 TCP 可改（`ipaddress.is_loopback`，**不采信 X-Forwarded-For**；unix 网关连接不算本机），值未变化时放行以免设置页整表回写被整体拒；`STRM_ROOT`/`MIGRATE_PY` 同时进 `_ENV_CHECKS` 的 `_chk_abs_path_opt`（`_ENV_ABS_PATHS` 只挡形态，挡不住「合法绝对路径指向敏感位置」，所以主防线是本地限定） |
| B4-P1-1 | `app/api/settings.py` `GET /api/settings/access_token` | 新增 `SUBHUB_TOKEN_DISCLOSURE=masked` 模式：回包 `token=""` + `masked_only=true`（默认保持明文以免破坏设置页显示/复制/重置流程） |
| B4-P1-2 | `app/api/settings.py` POST 写入循环 | `sv.strip() == "***"` 直接 `continue`，GET 掩码值整表回写不再把凭据覆盖成字面量 `***` |
| B4-P1-6 | `build_clean.py` `EXCLUDE_FILE_PATTERNS` / `FORBIDDEN_IN_ARTIFACT` / `KEEP_FILES` | 排除清单补 `*.login.json`、`.env.*`、`*.crt`、`*.cer`；`FORBIDDEN_IN_ARTIFACT` 补 `*.crt`/`*.cer`；新增 `KEEP_FILES = {".env.example"}` 并在 `exclusion_reason()` 顶部放行（否则 `.env.*` 会误伤必需种子） |
| B4-P2-1 / P2-2 | `app/app.py` `_token_eq()` | 所有令牌比较改 `hmac.compare_digest`（`_req_authed`/`_mgmt_allowed`/写闸/`__auth`/首页 `?token=`）；unix 语义随 `unix=` 参数一并收敛（`_is_local_addr` 与 `_is_local_effective` 不一致的问题在 unix 维度已消除） |
| B4-P2-6 / P2-7 / P2-8 | `app/api/downloads.py`、`app/api/reap.py`、`app/api/settings.py` | 500 类未预期异常全部改 `core.errtext.safe_err`（剥绝对路径、截断），源码内已无裸 `"error": str(e)` |
| B4-P2-9 | `tools/migrate.py` `cmd_pathfix` | `os.walk` 内对目录与文件先 `os.path.islink` 判定，symlink 一律跳过（不再 `os.chmod` 跟随链接改到外部文件），输出 JSON 新增 `skipped_symlinks` |

回归测试：新增 `app/tests/test_r4_tier4.py`（75 项：reap `cd2:` 只读白名单/写 op/未声明 op/写参数键/穿越与 NUL/坏 payload、`_root_check` 真实原因与 `_root_allowed` bool 语义、`handle` 不再回 `py channel disabled`；migrate `cmd_cd2` DISABLED_OP/NEED_APPLY/源码无 `tarfile.open(dst` 与 `clouddrive_data.sqlite`；`_safe_copy_file` 0644 与拒绝 symlink 源/目标（外部文件内容与权限不变）、`cmd_spool_copy` 目录 0755 文件 0644 且不跟随 dst 内 symlink、AST 级无 world-writable 权限位；`cmd_pathfix` 跳过 symlink；settings 四键 LAN/unix 拒改、回环放行、值未变化放行、非绝对路径仍被拒、`***` 跳过（`updated` 不含该键且 envfile 不含 `***`）、masked 模式与默认明文、无裸 `str(e)`；`_unix_requires_token` 默认 True / `=0` False、`_token_eq` 三态、`_req_authed`/`_mgmt_allowed` 在 `unix=True` 下必须有令牌、app.py 含 `import hmac` 与 `_unix = bool(_is_unix_conn(self)) and _unix_requires_token()`；`exclusion_reason` 命中 `x.login.json`/`.env.bak`/`.env.local`/`a.crt`/`a.cer` 且放行 `.env.example`；downloads/reap 用 `safe_err`）。同步更新既有断言到新语义：`app/tests/test_fix_phase1.py::test_reap_root_allowed_py_gate` 与 `app/tests/test_security_v2231.py::test_reap_root_whitelist`（`cd2:abc` 由 `True` 改为 `False`，并补 `cd2:{"op":"mounts"}` True / `delete` False / `exportcfg` False）。

**部署影响**：下次上线后，fnOS 网关用户首次访问需在登录页输入一次令牌（取自 live `access_token.txt`）；`SUBHUB_UNIX_REQUIRE_TOKEN=0` 可临时回退。`MIGRATE_PY` 仍未配置（`/api/reap/*` 继续返回不可用 + 前端告警条），**守卫已修完，现在补 `MIGRATE_PY` 不再放大 P0-2/P0-3**。

### 9.5 第五梯队（前端 + 其余 P1，已修，commit `8489565`，全量 1319 passed / node OK / build CHECK OK）

| 编号 | 修复 | 关键实现 |
|---|---|---|
| R4-E P1-1 | 任务抽屉轮询跨抽屉串写 / 关闭抽屉不停轮询 / 无 in-flight 守卫 | `tasks.js`：`openJobDetail` 给 `#drawerMask` 打 `data-job-id`；新增 `_jobDrawerMine(id)`；`jobStartPoll` 加 `_inflight` 守卫、await 前后各校验一次抽屉归属；新增 `_hookDrawerClose()` 包裹 `window.closeDrawer` 立即 `jobStopPoll()` |
| R4-E P1-2 | 审计轮询与整理轮询共用 `ORG.timer` 互相误杀 | `organize.js`：`ORG.timer` → `auditTimer` / `applyTimer` + `pollGen` / `applyGen`；新增 `orgStopAuditPoll` / `orgStopApplyPoll` / `orgStopPolls`；tick 内按代次丢弃过期回调 |
| R4-E P1-3 | 扫描/预演结果不可达（前端从不调用 `/api/reap/result`） | `reap.js`：新增 `_reapResultText(jid)`（`/api/reap/result?job&offset&limit=2000` 分页累积，pending 时 800ms 重试，最多 40 页）；`reapScan` / `reapPreview` 改走 `reapAsync` |
| R4-E P1-4 | 执行/清空只显示 message 尾部 300 字符、统计卡空白 | `reapAsync` 轮询结束后改取分页完整结果，取不到才回落 `result.out` / `message` |
| R4-E P1-5 | 选择态对齐丢弃归档 id → 归档批量删除/启用漏项 | `subs.js:390`：存活集改为 `SUBS ∪ SUBARCH` |
| R4-E P1-6 | `/api/tasks` 未过 `_slim_job`（任务页数 MB 响应） | `api/tasks.py`：`/api/tasks` 回包改为 `[_slim_job(j) for j in jobs]`（与 `/api/jobs` 对齐） |
| R4-E P1-7 | 签名用 `message.length`，等长 message 改写永不重绘 | `tasks.js`：新增 `_sigHash()`（djb2 + 长度），签名改内容摘要，与后端 `runtime.py` md5 意图一致 |
| R4-A P1-4 | dir 锁在 daemon 线程永久挂起时永不释放 + 持锁键被 LRU 淘汰致并发保护失效 | `services/transfer.py`：新增 `_LockTable(LRUDict)`（淘汰时跳过 `locked()` 的锁对象，全持有则不淘汰）；新增 `_LOCK_HELD_AT` / `_lock_mark` / `_lock_unmark` / `_lock_busy_note`（skip 文案带持有时长，超 `SUBHUB_LOCK_STALE_SECONDS`（默认 6h，下限 600s）写 `transfer.lock_stale` err 日志并提示「重启应用可解除」）；`_run_share_transfer` / `_run_selective_transfer` 改用 `_dir_lock_key` + 标记/摘除 |
| R4-A P1-5 | tmdb `max_ep` 口径把「未排期占位集」重新算进应集数（与 F-P2-10 互斥） | `services/tmdb.py`：`_aired_count` 改为分别收集已播/未播集号——真空洞（TMDB 无此集）取已播最大集号（F-P2-10 意图），空洞处若是未排期占位集则截断到该集之前（A-P1-5），空洞数超 `SUBHUB_TMDB_MAX_HOLE`（默认 3）退回已播计数（防高编号特番） |

回归测试：新增 `app/tests/test_r4_tier5.py`（20 项：tmdb 六种季形态、`_LockTable` 不淘汰持锁键、skip 文案带时长与陈旧告警、`/api/tasks` 瘦身且轻 detail 原样、四个前端文件的源码结构守卫）；`app/tests/test_tmdb_retry_v2231.py::test_fp210_aired_count_uses_max_episode_number` 按合并口径改写（原用例把 E06 造为**未播占位**却断言 12，现拆成「真空洞→12」与新增「占位集→5」两条）。

### 9.6 收口说明

- 本轮（audit-20261213，去重 P0×6 / P1×41 / P2×108）五个梯队全部落地并推送：T1 `26162ef`、T2 `dee2d13`、T3 `e6e2bc6`、T4 `bf661c2`、T5 `8489565`（报告同步 `74749be` / `2bc9403` / `950e8b1` / `16ed077` / 本次）。
- 剩余未修项集中在 P2（多为已知取舍 / 架构级）与 §8 已知暂缓项；`MIGRATE_PY` 仍未在 live 配置（reap 通道整体不可用，已由第三梯队加启动自检 + `/api/runtime` + 前端告警条暴露），第四梯队守卫已修完，具备随时启用的条件。
- live 未改动（本轮只改代码与报告，部署需另行执行）。

### 9.7 第六梯队（剩余 P1，已修，commit `213da17`，全量 1332 passed / node OK / build CHECK OK）

| 编号 | 修复 | 关键实现 |
|---|---|---|
| R4-C-04 | 取消落在收尾最后一段被吞成 done | `downloader.py`：新增 `_set_if_downloading()`（SQL 条件写 `WHERE id=? AND status='downloading'` + 回读判定生效），收尾 done 写入改走它；条件未命中时 `log.warn("downloader.done_skipped")` 并按实际状态返回，不再把已取消任务复活成 done |
| R4-C-07 | 孤儿线程仍存活但超 2×上限时 `_ORPHAN` 被按时间强制清除 → 同订阅双跑 | `transfer.py`：强制清除条件收紧为 `_dead or (_oth is None and _expired)`；线程存活且超期时保留标记、让出本次运行并 `log.err("transfer.orphan_alive")`，fail 文案改为「上一次运行的孤儿线程仍在执行（已超 2× 上限）…如需强制解除请重启应用」 |
| R4-C-09 | 停止请求落在收尾窗口被 `clear_cancel` 静默吞掉（无返回值、无日志） | `clear_cancel` / `clear_cancel_job` 返回「清除时是否已置位」，丢弃时 `log.warn("transfer.cancel_late")`；worker finally 与 share/selective 两个 impl finally 命中时写 `db.add_notif("warn", …)` 留痕。终态仍以实际结果为准（转存已完成时不改写终态，避免把已完成的搬运标成 stopped） |
| R4-C-11 | `status="skipped"`/`"cancelled"` 不在状态机映射与终态集合内 | `db.py`：`_STAGE_BY_STATUS["cancelled"]="skipped"`；`_TERMINAL_STAGES` 加 `skipped`；`_TERMINAL_STATUSES` 加 `skipped`/`cancelled` → `set_job_stage` 不再把已跳过/已取消 job 拉回中间态，`cleanup_orphan_runs` / 裁剪口径一致 |
| R4-F P1-12 | `PAN_TRANSFER_SOURCES` 默认值两处口径相反 | `api/downloads.py`：`_download_source_allowed` 默认由 `"123,xunlei"` 改为 `"123"`（空值回退同样只放行 123），与 `core/config._DEFAULTS` / `services.transfer._transfer_sources` 对齐（R1 起迅雷链路已废弃） |

回归测试：新增 `app/tests/test_r4_tier6.py`（13 项：状态机常量与 `set_job_stage` 拒改、条件写只命中 downloading 行、孤儿存活让出且不清标记、`clear_cancel*` 返回置位状态、下载侧白名单默认与显式配置）；`tests/test_p1_correctness_v2231.py::_patch_dl` 补 `_set_if_downloading` 桩（假 store 推进状态，与真实条件写等价）。

### 9.8 判定不改的剩余项（记录理由）

- **R4-C-10**（`db.update_job` 无终态守卫 + `common.update_job` 默认 running + `detail or {}` 覆盖）：`detail=None` 不再清空已在 T1 修；「终态守卫下沉到 `db.update_job`」与已知暂缓项 C-P2-19 同源——`update_job` 有 30+ 调用点用于正常状态推进，下沉守卫会与 `set_job_stage`、重试/重跑链路语义冲突，需先统一「谁能覆盖终态」的契约（建议单独一轮设计）。
- **R4-F P1-3 / P1-4**（`ranking._ep_num` 无年份过滤、`_se_ep` 的 `(0,e)` 与 S00 特别篇不可区分）：需先统一「季号未知」与「S00 特别篇」的表示，并同步 `eps_from_filename` / `substat` / `guards` 等多处消费端，属口径改造，会改变既有台账键。
- **R4-F P1-5 / P1-6**（123 原生路径父目录季号丢失、三后端目标目录解析规则不一致）：需把 `_leaf_key` 与三后端目录解析收敛为同一函数，牵动去重键与台账，回归面覆盖全部转存链路。
- **R4-F P1-7 / P1-8**（`guards.cross_dir_dupes` 跨季同名误去重、`reorganize_show` 收集阶段仍用宽松列举）：与 F-3/F-2 同源，需先把「严格列举」下沉为共享工具并补跨季用例。
- **R4-F P1-9**（`library_audit` 从不检查 `last_list_truncated()`）：修法明确，但需同时改 audit 消费端语义（截断 → 「未知」而非「缺集」），否则会产生新的误判；留待与 `library_apply` 一起改。
- **R4-F P1-10**（`strm.trigger_and_wait` 的 `before` 采样晚于自动 webhook → 恒判失败并白等 300s）：需与 a_task 触发时序一起设计（区分「自动 webhook 已生成」与「本次未生成」）；当前保留 `STRM_WAIT_TIMEOUT` 可调 + `partial/retry` 标记。
- **R4-D P1-10**（产物不含 `migrate.py`）：已复核改判——live 未配置 `MIGRATE_PY`，reap 通道整体不可用（T3 已加启动自检 + `/api/runtime` + 前端告警条）；把 migrate.py 纳入产物会同时引入 root 代码执行面，维持「显式配置才启用」。
- **其余 P2（108 条）**：多为已知取舍 / 架构级 / 需更大改造，判定不改（见 §8 与各维度报告）。

### 9.9 上线记录（2026-12-12，live 已部署 2.33.1）

- 方式：root 执行 `bash deploy_subhub.sh --manual`（R4-Tier2 加固后的路径）。
  - 备份：python `sqlite3.backup` + `PRAGMA integrity_check=ok`（旧路径在本机无 sqlite3 时退化成热拷贝）；`.env`/`access_token.txt`/`*token*.json`/`*cookie*.json`/`*.login.json`/`data/` 一并纳入；备份目录 `/vol1/@appdata/subhub-backup/deploy-20261212-{093647,094002}`（`_prune_backups` 保留最近 3 份）。
  - 在途任务排空（python 读库，本轮 0 个在跑）、停服后确认端口释放、rsync 铺代码、属主/权限归一、起服、健康门通过；任一环节失败自动回滚 `app.old` 并复核健康。
- 两次部署：
  - `09:36` **2.33.0**（R4 六梯队全量）—— 健康 `{"ok":true,"db":"ok","version":"2.33.0"}`。
  - 验证时发现 unix 网关 `/api/health` 被 R4-P0-1 收紧后返回 401（应用中心/网关经 `app.sock` 探活会误判服务异常）→ 新增 `_PUBLIC_API_PATHS = {"/api/health"}` 免鉴权豁免（仅 GET，只回 ok/db/uptime/version）→ `09:40` **2.33.1** 重新上线，commit `6e27bee`。
- 部署后实测（root 只读）：

| 检查 | 结果 |
|---|---|
| `/api/health`（TCP 回环） | `{"ok":true,"db":"ok","uptime":…,"version":"2.33.1"}` |
| `/api/health`（unix 无令牌） | **200**（探针豁免生效） |
| unix `/api/settings` 无令牌 | **403**（B4-P0-1 生效；2.32.3 时为 200） |
| unix `/api/settings` 带令牌 | 200；`POST __auth` 303（登录页可用） |
| unix `/` | 200 登录页「SubHub · 访问校验」；`/static/*` 200 免鉴权 |
| LAN `192.168.1.170` 无令牌 `/api/settings` | **403**（P0-2 仍生效） |
| 回环无令牌 `/api/settings` | 200 |
| `index.html` `var V` | `2.33.1`；`app.py` md5 与源码一致 |
| 数据 | `pan_sub=268`、`job=2021`、`review=0`（无丢失） |
| `/api/runtime` `reap` | `{"available": false, "reason": "MIGRATE_PY 未配置…"}`（T3 可观测性生效，前端会显示告警条） |
| 日志 | 近 30 行无 traceback/exception |

- 回滚预案：代码 `rsync -a --delete /vol1/@appdata/subhub-backup/deploy-20261212-094002/app.old/ /vol1/@appcenter/subhub/`；数据 `cp -a /vol1/@appdata/subhub-backup/deploy-20261212-094002/subhub.db* /vol1/@appdata/subhub/`（先停服）。
- 部署影响：fnOS 网关用户首次访问需在登录页输入一次令牌（取自 `access_token.txt`），Cookie `subhub_token` 后续免输；如需恢复旧行为可设 `SUBHUB_UNIX_REQUIRE_TOKEN=0`。

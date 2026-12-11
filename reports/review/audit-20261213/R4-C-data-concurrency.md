# R4-C 数据层与并发（调度/锁/事务/任务状态机/线程）— 只读审查报告

## 0. 范围与方法
- 源码根 `/vol3/1000/code/movies/fpk`（`app/core`、`app/services`、`app/api`、`cmd`、`app/app.py`）；镜像 git `/tmp/subhub-github-1796741758`，基线 HEAD `8fbefbf`（R3 修复区间 `8ba1cb5..8fbefbf`），live 2.32.3。
- 方法：纯静态读码 + 只读 `grep`/`sed`；未运行服务、未跑 pytest、未改任何文件、未做 git 写操作。
- 证据等级：`[已核实]` = 直接读到代码行；`[静态推断]` = 由代码时序推导、未实测运行。
- 部署模型 `[已核实]`：`cmd/main` 以 `exec env SUBHUB_ENV=… SUBHUB_DB=… PORT=… python3 ${APPDEST}/app.py` 单进程启动；`cmd/*` 全为 bash，`grep -ln "db.init\|core import db\|import db" cmd/*` 无命中 → 本包内不存在第二个 DB 写进程；进程内锁有效。
- 结论：**P0×3、P1×11、P2×13（共 27 条）**。R3 修复复查见 §2。

## 1. 发现

### P0

**R4-C-01 复核明细被最终状态写抹除，且人工修正会写进错误的台账行** `[已核实]`
- 位置：`app/core/db.py:923-936`（`update_job` 的 `UPDATE job SET status=?, message=?, detail=?, stage=?` **无条件回写 detail**，None→NULL）；`app/services/transfer.py:1907-1908`（`db.flag_review(jid, …, {"raw_name": raw_base, "category": category, "path": path})`）；`app/services/transfer.py:1628`（`_run_pan` 收尾 `db.update_job(jid, _jst, res.get("msg",""), res)`）与 `transfer.py:2092`（`_final_job_status(jid, …, res)`）；`app/core/db.py:1246-1268`（`_find_review_item` **job_id 优先** `SELECT * FROM transferred_item WHERE job_id=? ORDER BY id DESC LIMIT 1`）；`app/core/db.py:1286-1288`（`list_review_items` 从 `job.detail` 取 `raw_name`/`path`）。
- 触发：任一 `pan_run`/`pan_transfer` 任务中某个视频未生成规范名（集号解析失败）→ `flag_review` 写入 detail → 该 run 无论成功/超时/停止，收尾都会用 `res` 覆盖 `job.detail`。同 job 多个待复核文件时，`flag_review` 自身也只保留最后一个。
- 后果：复核卡片 `raw_name`/`path` 为空（`db.py:1286-1287` 读到空串），运维看不到是哪个文件；`_find_review_item` 退化为「该 job 最后一条 transferred_item」，`resolve_review` 把人工修正的 name/season/episode 写进**另一条文件**的台账行（台账是审计与跨分类查重依据）。
- 建议：`update_job` 增加 `detail=None` 时不改写 detail 的分支（或 `flag_review` 写入独立 `review_detail` 列）；`_find_review_item` 改为按 `job.detail.raw_name` 精确匹配，`job_id` 仅作兜底。

**R4-C-02 待复核项永不解除且每次处置都返回成功（C-P2-20 回归）** `[已核实]`
- 位置：`app/core/db.py:1218-1226`（`flag_review` 只写 `review=1, stage='manual_review'`，**不改 status**）；`app/services/transfer.py:1619-1631`（正常收尾把 status 写成 `done`）；`app/core/db.py:1381-1383`（收口 `UPDATE job SET review=0, stage='done', status='done' WHERE id=? AND status IN ('manual_review','failed','error','skip','interrupted','partial')`）；`app/core/db.py:1384`（**无条件** `return {"ok": True, …}`）。
- 触发：`pan_run` 正常完成（`_jst="done"`）+ 期间有文件被 `flag_review` → 复核卡片出现 → 运维处置。
- 后果：收口 UPDATE 因 `status='done'` 不在白名单而 0 行命中，`review` 永不归零，`review_count()`（`db.py:1172-1176`）永久不为 0，接口每次返回 ok:True（假成功），用户反复处置无效。
- 建议：`flag_review` 同时把 status 置为 `manual_review`（并让 `_run_pan` 收尾不覆盖 review），或把收口条件改为 `review=1` 而非 status 白名单，并按 `cur.rowcount` 返回 ok。

**R4-C-03 downloader watchdog 复位导致同一任务双线程并发写同一文件** `[静态推断]`
- 位置：`app/services/downloader.py:647-688 _reap_stalled_downloads()`（心跳超 `DOWNLOAD_STALL_SECONDS` 默认 1800s → `with _LK: _ACTIVE.discard(r["id"])` + `UPDATE download_task SET status='queued', run_owner=NULL WHERE id=? AND status='downloading'`）；`downloader.py:701-721 _merge_parts()`（整文件顺序 copy，**无超时**）；`downloader.py:891-900`（心跳 `_dl_touch` 只在 `while any(t.is_alive())` 监控循环内调用，循环结束后进入合并阶段即停心跳）；`downloader.py:595-619 _dispatch()`；`downloader.py:159-177 _claim_dl()`（CAS `WHERE id=? AND status='queued'`）；`downloader.py:1002-1005`（finally `_release_dl(tid, _owner)`，`owner=db.current_owner()` 是**进程级**字符串）。
- 触发：大文件多连接下载进入合并阶段，合并耗时 > 1800s（或监控循环提前退出导致心跳中断）→ watchdog 把任务复位 queued 并丢弃 `_ACTIVE` → `_dispatch` 为同一 tid 再起线程 → `_claim_dl` CAS 成功。
- 后果：两个线程同时写同一 `save_path`/`.partN`（文件损坏、重复下载、状态错乱）；`_release_dl(tid, _owner)` 用同一进程级 owner，任意一线程退出都会清掉另一线程的租约，租约在同进程内不提供互斥。`downloader.py:649-652` 的注释声称「同进程内 `_ACTIVE` 若仍持有则该 id 在本进程被跳过」，与实现相反。
- 建议：watchdog 复位前先判 `tid in _ACTIVE`（同进程持有则跳过）；合并阶段继续 `_dl_touch` 或给 `_merge_parts` 加超时；`_release_dl`/`_claim_dl` 的 owner 改为线程级唯一 token。

### P1

**R4-C-04 C-P2-26 残留窗口：取消落在最后一段仍被吞** `[已核实]`
- 位置：`app/services/downloader.py:959`（`_st_post` 复查 cancelled）→ `downloader.py:966`（`os.path.getsize(path)`）→ `downloader.py:967`（`_set(tid, status="done", …)`）。
- 触发：cancel 落在 959 与 967 之间；`control()` 已写 `cancelled` 并删分片（`downloader.py:562-583`）。
- 后果：worker 随后把 status 覆盖成 `done`，取消被吞，任务显示完成但 `downloaded`/分片状态不一致。
- 建议：把 done 写入改为 `UPDATE … WHERE id=? AND status='downloading'`，或把复查与写 done 放进同一事务/同一临界段。

**R4-C-05 `prune_history` 会删掉待复核与中断记录** `[已核实]`
- 位置：`app/core/db.py:605-636`（`DELETE FROM job WHERE status NOT IN ('queued','running','downloading') AND id NOT IN (SELECT id FROM job ORDER BY id DESC LIMIT ?)`，默认 `job_keep=2000`）；`app/app.py:806-847 _db_backup_loop()`（备份成功后每日调用 `db.prune_history()`）。
- 触发：非活跃 job 超过 2000 条后，每日裁剪。
- 后果：`review=1`（待人工复核）、`orphaned`、`skipped`、`interrupted` 的 job 被静默删除，复核项凭空消失；`transferred_item.job_id`、`magnet_ledger.job_id` 无外键，指向被删 job 后成孤儿（R4-C-01 的错行问题更难追溯）。
- 建议：裁剪条件加 `AND review=0`，或先把待复核 job 归档到独立表。

**R4-C-06 `_run_pan` 未接入 `_final_job_status`，超时后状态可被孤儿线程覆盖** `[已核实]`
- 位置：`app/services/transfer.py:1582`（主线程写 `timeout`，try 包裹）；`transfer.py:1499-1541 _worker`（daemon 线程继续执行 `_transfer`，内部会调 `common.update_job(..., status="running")` 与各类 `db.update_job`）；`_final_job_status`（`transfer.py:1942-1963`）**仅**被 `_run_share_transfer_impl`（`transfer.py:2087-2096`）与 `_run_selective_transfer_impl`（`transfer.py:3016-3025`）使用。
- 触发：`_run_pan` 墙钟超时（默认 21600s）后主线程写 timeout，孤儿线程仍在跑并继续写状态。
- 后果：C-2 的终态保护对调度主路径完全无效，job 可从 `timeout` 被改回 `running`/`done`；UI 与退避逻辑（`next_retry`）失真。
- 建议：`_run_pan` 的所有状态写统一走 `_final_job_status`，或把 `timeout/stopped` 纳入 `db.update_job` 的终态守卫。

**R4-C-07 超时后主线程释放运行锁 + `_ORPHAN` 强制清除 + 租约同 owner 可重入 → 同订阅双跑** `[已核实]`
- 位置：`app/services/transfer.py:1782`（finally 中 `lk.release()`，超时后主线程即释放 `_sub_lock`，孤儿线程仍在写）；`transfer.py:1381-1393`（`if _dead or (_nowt - _ots) > 2 * _limit0:` 清 `_ORPHAN/_LEASE_KEEP/_COOLDOWN/_ORPHAN_THREAD`，**线程仍 alive 但超 2×run_max_seconds（默认 12h）也会被清**）；`transfer.py:1394-1399`（孤儿在跑才 fail）；`app/core/db.py:732-741 claim_pan_sub_run`（`OR run_owner=?` → 同进程同 owner 可无条件重入）；`app/core/db.py:743-749 release_pan_sub_run`（同 owner 可清掉新运行的租约）。
- 触发：某次运行超时留下存活孤儿线程，超过 2×上限后再次调度该订阅。
- 后果：`_sub_lock` 已释放、`_ORPHAN` 被清、租约可重入 → 两个线程同时对同一订阅转存/写台账/写目标目录，产生重复入库与台账双写。
- 建议：`_ORPHAN` 清除条件改为「线程已死」或「线程已死/已确认放弃」，不按时间强制清除；`claim_pan_sub_run` 去掉 `OR run_owner=?` 的同 owner 重入，改为按 run token 区分。

**R4-C-08 `_dir_lock` 绑 daemon 线程且无 TTL，`LRUDict` 会淘汰持有中的锁** `[已核实]`
- 位置：`app/services/transfer.py:301`（`_RUN_LOCKS = LRUDict(2048)`）；`transfer.py:322-331 _sub_lock`（get-or-create `threading.Lock()`，无 TTL、无清理）；`transfer.py:2024-2047` / `2956-2989`（C-1：锁释放交给 `_run_with_timeout` 的 `on_finish`，即 daemon 线程真正结束时）；`app/core/cache.py:11-80 LRUDict.__setitem__`（超限 `self._d.popitem(last=False)` 淘汰最久未访问项）。
- 触发：① 目标目录转存的 daemon 线程挂死（网络挂起且无超时）→ 锁永久不释放；② 运行中锁对象超过 2048 个 key 被 LRU 淘汰 → 同 key 再次 `_sub_lock` 会新建锁对象。
- 后果：① 该 `category|target_name|share_code` 之后所有提交都命中 `transfer.py:2026-2029` 写 `skip`（"同一目标正在转存中"），永久无法转存；② 淘汰后互斥失效，两个提交可同时进入 `_run_share_transfer_locked`（已知 C-P2-11 被 C-1 放大）。
- 建议：给 `_RUN_LOCKS` 加引用计数/TTL 与持有者登记（持有中的 key 不可淘汰），并给 `_run_with_timeout` 的 daemon 线程加看门狗（超时后标记锁可抢占）。

**R4-C-09 停止请求被 `clear_cancel` 时序吞掉** `[已核实]`
- 位置：`app/services/transfer.py:1419-1438`（排队期取消检查）→ `transfer.py:1441 clear_cancel(sid)`（检查之后才清）；`transfer.py:1522`（worker finally `clear_cancel(sid)`）先于主线程 `transfer.py:1602` 的 `is_cancelled(sid)`；`transfer.py:2084`（最后一次 `is_cancelled()`）→ `transfer.py:2096 finally clear_cancel_job(int(jid))`。
- 触发：停止请求落在上述任一窗口内（用户点「停止」的时刻与 worker 收尾竞态）。
- 后果：取消位被 pop，任务继续跑完并写 `done`/`fail`，用户看到「停止无效」，且无任何日志提示。
- 建议：`clear_cancel` 改为「检查是否已 set，若已 set 则保留并让收尾走 stopped 分支」；或收尾先读取消位再清理，并在清理前后各记一次日志。

**R4-C-10 `update_job` 无终态守卫 + `common.update_job` 默认 running + detail 恒覆盖** `[已核实]`
- 位置：`app/core/db.py:923-936`（无终态守卫；`detail` 无条件回写）；`app/services/common.py:71-79`（`def update_job(job_id, message, detail=None, status="running", coerce_int=False)` → `db.update_job(jid, status, str(message)[:480], detail or {})`）；调用方 `aria2_vps.py:362,433`、`qbt_vps.py:118`、`cd2_offline.py:16`、`xunlei_local.py:853-958`、`magnet_download.py:116-300`、`sub_magnet.py:494-546`。
- 触发：下载/离线链路的进度回调在任务已被 `cleanup_orphan_runs` 标为 `interrupted`/`orphaned`（或已被用户 `stopped`）之后迟到。
- 后果：终态被改回 `running`（UI 永久「运行中」），且 `detail or {}` 会把已有 detail 覆盖成 `{}`，丢失错误上下文与 `transferred_item` 追溯信息。
- 建议：`db.update_job` 增加终态守卫（终态只允许同终态或显式 `force=True`）；`common.update_job` 的 `detail` 默认改为 `None` 且不覆盖。

**R4-C-11 `status="skipped"` 不在状态机映射内** `[已核实]`
- 位置：`app/services/magnet_download.py:215`、`app/services/sub_magnet.py:494`（"已取消"）、`app/services/sub_magnet.py:534`；`app/core/db.py:870-889 _STAGE_BY_STATUS`（**无 skipped 以外的 cancelled/stopping/sourceerror/infra**，`skipped`→skipped 存在但 `cancelled` 缺失）；`app/core/db.py:1194-1195`（`_TERMINAL_STATUSES` 不含 `skipped`）。
- 后果：`set_job_stage`（`db.py:1198-1215`）可把 `skipped` 记录回改成中间态；`cleanup_orphan_runs` 不处理；`prune_history` 会删；`download_task` 的 `cancelled` 与 `job.status` 无映射（`_STAGE_BY_STATUS` 无 `cancelled` → 若写入则 stage 兜底 `failed`）。
- 建议：补齐 `_STAGE_BY_STATUS`/`_TERMINAL_STATUSES`（`skipped`、`cancelled`、`partial`、`error`），并在 `add_job`/`update_job` 入口对未知 status 记 warn。

**R4-C-12 `db.init()` 迁移非原子，且部分 ALTER 在锁外** `[已核实]`
- 位置：`app/core/db.py:287-478`（`with _lock, connx() as c:` 内 `c.executescript(...)` 建表——Python sqlite3 的 `executescript` 会先隐式 COMMIT 挂起事务，故后续 `PRAGMA journal_mode=WAL`（`db.py:354-357`）与各 ALTER/CREATE INDEX（`db.py:359-478`）逐条自动提交）；`app/core/db.py:479-517`（`season`/`archived`/`tmdb_id`/`filter_expr`/`run_owner`/`run_started_at` 的 ALTER **缩进在 `with _lock` 之外**，各自 `with connx()`）；`db.py:454`、`db.py:505-510`（`cols`/`_dcols` 快照，与后续 ALTER 之间存在 TOCTOU，重复加列仅 `log.err`）；`db.py:279-285`（C-P2-21：`PRAGMA user_version` 与 `_SCHEMA_VERSION` 不一致仅告警）。
- 触发：升级时进程在迁移中途被杀/断电；或第二个进程同时 init（仓库存在 `app/tests/test_dual_process_init.py` 覆盖双进程）。
- 后果：schema 半迁移，代码按新列写 → 运行期 `no such column`；`user_version` 只告警不阻断，脏 schema 会静默带病运行。
- 建议：把建表/ALTER 全部收进 `with _lock` 的同一事务（改用逐条 `c.execute` 而非 `executescript`），`user_version` 不一致时 fail-closed 或强制重迁；ALTER 前在同一事务内重读 `PRAGMA table_info`。

**R4-C-13 `db.backup()` 持进程级 `_lock` 做整库备份，备份窗口内所有写路径停摆** `[已核实]`
- 位置：`app/core/db.py:526-573`（`with _lock:` 内 `src.backup(dst)`，备份后另开连接做 `PRAGMA integrity_check`）；`app/app.py:806-847 _db_backup_loop()`（首次延迟 600s，之后每 24h；成功后调 `db.prune_backups(7)` 与 `db.prune_history()`）。
- 触发：每日备份；`_lock` 是无超时的 `threading.Lock()`，`busy_timeout` 对 Python 锁无效。
- 后果：备份期间所有走 `with _lock, connx()` 的写（`add_job`/`update_job`/`claim_pan_sub_run`/`touch_pan_sub_run`/`release_pan_sub_run`/`cleanup_orphan_runs`/`prune_history`）无限期阻塞；转存心跳线程（`transfer.py:1446-1473`，60s 一次）随之停摆，大库时窗口可观（具体时长未实测）。
- 建议：备份改用独立只读连接 + `sqlite3.backup` 的 `pages` 分片让出锁，或备份期间改用 `PRAGMA wal_checkpoint` + 文件拷贝；至少给 `_lock` 加超时并让心跳走无锁路径。

**R4-C-14 崩溃遗留 `running` manifest 永久无法回滚（C-P2-14 回归）** `[已核实]`
- 位置：`app/services/library_apply.py:465-467`（逐条目异常被捕获但**不写 status**）；`library_apply.py:469-471`（正常结束才写 `done`/`partial`）；`library_apply.py:495-514 rollback()`（`if str(man.get("status") or "") == "running": return {"ok": False, "error": "该 manifest 仍处 running（apply 进行中或崩溃未收尾），暂不能回滚"}`）；`library_apply.py:478-492 apply_items`（非 dry_run 非阻塞取 `_APPLY_LOCK`）。
- 触发：`apply_items` 执行中进程被杀/断电（`_APPLY_LOCK` 随进程消失，manifest 停在 `running`）。
- 后果：ops 已落盘、文件已移动，但 manifest 永久 `running` → 回滚被永久拒绝，且仓库无 stale reaper（已知 C-P2-15），只能人工改 JSON。
- 建议：启动时扫描 `status=="running"` 且无 `_APPLY_LOCK` 持有者的 manifest，标记为 `interrupted` 并允许回滚；或回滚时接受「无锁且 running」的情形并先做一次实际目录校验。

### P2

**R4-C-15 `on_timeout` 裸 `update_job` 可覆盖 daemon 刚写好的 done** `[已核实]`
- 位置：`app/services/transfer.py:2060`（`lambda _msg: db.update_job(int(job_id), "timeout", _msg, {"ok": False, "timeout": True}) if job_id else None`）与 `transfer.py:2987` 同构；`_final_job_status`（`transfer.py:1942-1963`）只挡「当前是 timeout/stopped 且新状态不是 timeout/stopped」，反向（timeout 覆盖 done）无保护。
- 触发：主线程 `t.is_alive()` 判定与 daemon 线程收尾写 done 的窗口。
- 后果：已完成的任务被改写为 `timeout`，UI 与统计失真。
- 建议：`on_timeout` 也走 `_final_job_status`，并让守卫双向生效（终态不可被 timeout 覆盖）。

**R4-C-16 stopped 分支状态写未包 try（C-P2-8/9 同类残留）** `[已核实]`
- 位置：`app/services/transfer.py:1602-1618`（`db.update_job(jid, "stopped", _mmsg, res)` 与 `db.set_pan_sched(...)` 均无 try；同文件 `transfer.py:1627-1629` 已按 C-P2-8 包 try）。
- 后果：DB 异常（如 R4-C-13 的备份持锁/磁盘满）落到 `transfer.py:1729` 的 except 写 `error`；若该写也失败，job 永久停在 `running`。
- 建议：与 1627 一致包 try + `log.warn`。

**R4-C-17 `_CANCEL` 字典无界** `[已核实]`
- 位置：`app/services/transfer.py:39`（`_CANCEL = {}`）、`transfer.py:167-173 _cancel_ev`（get-or-create Event）、`transfer.py:221-234`（`clear_cancel`/`clear_cancel_job` 仅在正常收尾 pop）。
- 后果：异常/超时路径遗留 key，长跑进程内存缓慢增长；`request_cancel` 为每个新 key 建 Event，`_h_transfer_stop` 无 id 时还会遍历 `db.list_jobs(200)` 批量 request。
- 建议：加 LRU/TTL 上限，或收尾统一在 finally 中 pop。

**R4-C-18 `state.py` 启动迁移会用旧副本覆盖已损坏的新数据** `[已核实]`
- 位置：`app/core/state.py:61-78`（目标存在时 `.json` 尝试 `json.load`，失败即继续重写；非 `.json` 一律 skip）、`state.py:75-85`（`tmp` + `shutil.copy2` + `os.replace`）。
- 触发：新版本写坏/截断的 manifest（`library_apply` 的 `_atomic_json` 之外的路径）在下次启动时被 APPDEST 旧副本覆盖。
- 后果：静默回退为升级前旧数据；`os.replace` 丢属主、会替换符号链接。
- 建议：目标 `.json` 解析失败时保留原文件并告警（改为 `skip` + `log.err`），或把损坏文件改名留证后再迁移。

**R4-C-19 `_BOOT_TS` 守卫不覆盖跨进程且 owner 为空的 running job** `[已核实]`
- 位置：`app/core/db.py:212-260`（`SELECT id, sid, owner, remote_id, ts FROM job WHERE status='running'`；`if _jts >= _BOOT_TS - 60: continue`；sid=0 看 `job.owner`，**`_jowner` 为空 → `_alive_owner=False`** → `orphaned`（有 remote_id）或 `interrupted`）；不写 owner 的建行点：`app/services/transfer.py:2078`、`app/api/subs_run.py:110`、`app/api/downloads.py:117`、`app/services/library_audit.py:822`；`db.py:218-223` 用 `time.mktime(time.strptime(...))` 解析本地时间。
- 触发：第二个实例/外部脚本启动时，主进程正在跑上述 job（ts 早于新进程 `_BOOT_TS - 60`）。
- 后果：正在运行的任务被误标 `interrupted`/`orphaned`；DST 歧义小时可能造成 ±3600s 偏差（未实测）。
- 说明：本包为单进程部署（§0），需第二实例或人工脚本才触发；`app/api/xunlei.py:79` 已传 `owner=db.current_owner()`，不受影响。
- 建议：`add_job`/`add_pan_run_jobs` 统一写 `owner=db.current_owner()`；清理时把「owner 为空」视为未知而非已死（跳过或降级为告警）。

**R4-C-20 downloader 写库绕过 `db._lock` 且显式 commit，与 `connx()` 共用线程本地连接** `[已核实]`
- 位置：`app/services/downloader.py:132-135 _q`、`downloader.py:138-143 _exec`（`c=db._tls_conn(); cur=c.execute(...); c.commit()`）；`app/core/db.py:94`（`connx()` docstring 要求「需要独占连接的调用方（如 downloader）请直接用 conn()」）。
- 现状：已 grep 全部调用方（`app/api/downloads.py:264,311,429,444,448`、`app/app.py:923`），均在 HTTP handler 层、未包 `connx()`，当前无实际危害。
- 后果（隐患）：一旦将来在 `with db.connx()` 内调用 downloader 写函数，`_exec` 的 `c.commit()` 会提前提交外层事务、破坏 SAVEPOINT 语义。
- 建议：`downloader` 改用 `db.conn()`/`connx()`，或把 docstring 与实现对齐并在 `_exec` 内断言 `_TLS.depth == 0`。

**R4-C-21 `download_task.run_started_at` 类型与写入不一致** `[已核实]`
- 位置：`app/core/db.py:511`（声明 `run_started_at REAL`）；`app/services/downloader.py:128-129`（`_now()` = `time.strftime("%Y-%m-%d %H:%M:%S")`）、`downloader.py:159-177 _claim_dl`、`downloader.py:191-197 _dl_touch`；对照 `app/core/db.py:269-273 touch_pan_sub_run` 写 `time.time()` 浮点。
- 后果：REAL 亲和性下存为 TEXT，任何数值比较失效（当前仅 `downloader.py:674` 用 strptime 解析，行为自洽）；跨表语义不同易误用。
- 建议：统一为 REAL 存 epoch，或把列改为 TEXT 并在两处注释说明。

**R4-C-22 `add_from_share` 逐条 commit 无事务，且查重不含 cancelled** `[已核实]`
- 位置：`app/services/downloader.py:230-342`（逐文件 INSERT，每条 `_exec` 独立 commit）；查重条件 `status IN ('queued','downloading','paused','done','error')`（**不含 cancelled**）。
- 后果：进程中断留下半队列；已取消任务可被同一分享重新入队（可能是期望行为，但与 `control()` 的 cancelled 语义冲突，需确认）。
- 建议：整批包一个 `connx()`；查重条件显式包含 `cancelled` 或注释说明为何排除。

**R4-C-23 `scheduler._RUNNING` 为无锁 set，`refresh_workers` 无锁替换线程池** `[已核实]`
- 位置：`app/services/scheduler.py:20-21`（`_EXEC`、`_RUNNING = set()`）、`scheduler.py:43-71 refresh_workers()`（无锁改写 `_EXEC`/`_MAX`，旧池 `shutdown(wait=False, cancel_futures=True)`）、`scheduler.py:74-127 _submit()`（「检查 `len(_RUNNING) >= _MAX` → `_RUNNING.add`」非原子；向已 shutdown 的旧池提交由 `scheduler.py:123-127` 回滚兜住）。
- 现状：`_submit` 目前只由调度线程调用（`scheduler.py:183`），暂无实际危害。
- 建议：`_RUNNING` 的检查与 add 放进同一把锁；`refresh_workers` 与 `_submit` 共用该锁。

**R4-C-24 `_submit_run` 返回 `"dup"` 为真值；`_h_transfer` 不传 sid 故无活跃去重** `[已核实]`
- 位置：`app/api/subs.py:88-127`（`if sid is not None and not _claim_active(sid): return "dup"`）；`app/api/subs_run.py:121-190`（`_submit_run(transfer._run_share_transfer, …, job_id=jid)` 与 `_run_selective_transfer` 均**不传 sid**）。
- 后果：任何 `if not _submit_run(...)` 的调用方会把 dup 当成投递成功；转存路径无订阅级去重，重复提交只靠 `_dir_lock`（R4-C-08）。
- 建议：`_submit_run` 返回布尔或三态枚举；`_h_transfer` 传 `sid`（若语义允许）。

**R4-C-25 `_h_transfer_stop` 无 id 时只覆盖最近 200 条 job** `[已核实]`
- 位置：`app/api/subs_run.py:440-448`（枚举 `db.list_jobs(200)` 中 `kind=='pan_transfer' and status=='running'`）。
- 后果：running 的 pan_transfer 超过 200 条 job 窗口时漏停（当前并发上限远小于此，属边界）。
- 建议：改为按 kind+status 直接查询（`db.list_jobs` 增加过滤参数）。

**R4-C-26 `xunlei._launch` 成功与失败返回同一元组** `[已核实]`
- 位置：`app/api/xunlei.py:117-127`（`_pool().submit(work)` 抛错分支 `return jid, False`；成功分支 `return jid, False`；docstring `app/api/xunlei.py:66-71` 说明第二元为 `reused`）。
- 后果：调用方无法从返回值区分「投递成功」与「提交线程池失败」（失败时 job 已被写成 `fail` 并 pop `_ACTIVE`），只能靠轮询 job 状态发现。
- 建议：返回三态或另加 `submitted` 字段，让 handler 能即时回 500。

**R4-C-27 `quota.refresh()` 替换信号量，占用槽不迁移、`release()` 吞 ValueError** `[已核实]`
- 位置：`app/core/quota.py:54-70 refresh()`（`with _SLOTS_LK: _SLOTS = threading.BoundedSemaphore(n)`，docstring 自承「正在占用的旧槽不迁移」）、`quota.py:88-95 release()`（`except ValueError: pass`）。
- 现状：`grep` 全仓非测试代码，**无 `quota.refresh` 生产调用方**（仅 `quota.py` 自身与测试），当前无危害。
- 后果（隐患）：若将来在运行期热更配额，旧占用永久泄漏、新信号量被多释放，配额上限失效。
- 建议：refresh 时迁移计数，或在有占用时拒绝刷新并告警。

## 2. R3 修复复查结论
| R3 项 | 结论 | 依据 |
|---|---|---|
| C-1（`_dir_lock` 由 `on_finish` 释放） | 生效，但引入新风险 | `transfer.py:2024-2047`/`2956-2989`；新风险见 R4-C-08 |
| C-2（`_final_job_status` 守卫） | 部分生效 | 仅 share/selective 两条手动路径使用；`_run_pan` 未接入（R4-C-06），反向覆盖无保护（R4-C-15） |
| R3-P0-4（`_BOOT_TS` 守卫） | 本进程 job 已保护 | `db.py:212-260`；跨进程 owner 空仍误标（R4-C-19）；pan_sub 侧无守卫但时序安全（见 §3） |
| C-P2-8/9（状态写 try 包裹） | 部分生效 | `transfer.py:1627-1629` 已包；残留 `transfer.py:1602-1618`（R4-C-16） |
| C-P2-12（state.py 原子迁移） | 生效但语义有隐患 | `state.py:75-85` tmp+`os.replace`；损坏即覆盖旧副本（R4-C-18）；DB schema 迁移仍未原子（R4-C-12） |
| C-P2-14（rollback 取锁+拒 running） | 生效但造成永久卡死 | `library_apply.py:495-514`；无 reaper（R4-C-14） |
| C-P2-20（resolve_review 状态守卫） | 回归 | 白名单与 `flag_review` 不改 status 冲突，review 永不解除且假成功（R4-C-02） |
| C-P2-21（init 读 user_version） | 仅告警，未闭环 | `db.py:279-285`；迁移非原子/锁外（R4-C-12） |
| C-P2-24（runtime.py health 用 connx） | 生效 | `app/api/runtime.py:168-179`（`with db.connx() as _c: row = _c.execute("SELECT 1").fetchone()`，异常只回 `"error"`） |
| C-P2-26（downloader 合并窗口取消） | 部分生效 | `downloader.py:914-922`、`958-965` 两道复查已加；最后一段仍可吞（R4-C-04） |
| C-P2-27（dispatch 槽位回滚） | 生效 | `downloader.py:595-619`（`Thread.start` 失败 → `_ACTIVE.discard` + `log.warn("downloader.dispatch", …)`） |

已知项未重报（C-P2-10/11/13/15/16/17/18/19/22/23/25），仅在 R4-C-08（C-P2-11 被 C-1 放大）与 R4-C-14（引用 C-P2-15）处关联提及。

## 3. 已确认无问题
- `cmd/*` 均为 bash、无 db 导入；`cmd/main` 单进程 `exec python3 app.py` → 进程内锁与线程本地连接模型成立。
- `db.connx()` 嵌套语义正确（depth==0 `BEGIN`/`commit`/`rollback`；depth>0 `SAVEPOINT sp_<depth>`/`RELEASE`/`ROLLBACK TO`，finally 复位 `_TLS.depth`）；`_apply_conn_pragmas` 设 `busy_timeout=30000`、`synchronous=NORMAL`、`foreign_keys=ON`；`_tls_conn` 按 `(st_dev, st_ino)` 重建连接。
- `record_item` 的跨进程竞态兜底正确（`INSERT OR IGNORE` + rowcount==0 回退合并更新，`db.py:940-1010`），刷新语义为字段合并而非清空。
- `cleanup_orphan_runs` 的 pan_sub 侧（`db.py:197-208`）虽无 `_BOOT_TS` 守卫且运行期每 10 分钟执行（`scheduler.py:156`），但 `_run_pan` 严格「先 `claim_pan_sub_run`（`transfer.py:1406`）后写 `last_status='running'`（`transfer.py:1477`）」，正常路径不会命中 `run_started_at IS NULL AND last_status='running'`；`stopping` 清空（`db.py:207-208`）无危害。
- `_h_batch_run` 的槽位授予与 `ready` 数量一致，异常路径统一 untrack + `_release_slots(len(ready))`，无槽泄漏（`subs_run.py:193-297`）。
- `api/downloads.py:150-158` 投递失败回写 `error`；`api/xunlei.py:117-126` 投递失败回写 `fail` 并 pop `_ACTIVE` → 不存在永久 `pending` 的 job。
- `app/api/xunlei.py:79` 建 job 时传 `owner=db.current_owner()`，其任务不会被孤儿清理误标。
- `library_audit` 的状态写全部在 try 内，且有 `audit_running()` + `_AUDIT_JOB_LK` 去重（`library_audit.py:820-849`）。
- `xunlei_local` 的每任务文件认领用 `O_CREAT|O_EXCL` 跨进程原子锁 + 进程内 `_CLAIM_LOCK`（`xunlei_local.py:374-420`），认领目录 `chmod 0700`、claim 文件 `0600`。
- `app/api/reap.py` 的 `_RESULT_LOCK` 覆盖两处结果字典读写（`reap.py:71,82,267`）。
- `quota.refresh` 无生产调用方（见 R4-C-27）。
- `scheduler._submit` 的 quota/claim/`_RUNNING` 回滚路径完整（`scheduler.py:74-127`）。

## 父 agent 独立复核（2026-12-12，读码核实）

| 条目 | 复核方式 | 结论 |
|---|---|---|
| R4-C-01 `update_job` 覆盖 detail | 读 `app/core/db.py:923-936`：`UPDATE job SET status=?, message=?, detail=?, stage=? WHERE id=?`，detail 绑定值 `json.dumps(detail) if detail is not None else None` —— **无条件回写，None→NULL**（此前 R3 记录里「COALESCE 保留旧值」的判断有误，以本轮读码为准）；读 `db.py:1235-1244`（`_review_detail` 解析 `job.detail`）与 `db.py:1274-1300`（`list_review_items` 从 `det` 取 `raw_name`/`path`，再用 `_find_review_item(c, sid, raw_name, path, job_id=...)`）；`_find_review_item`（`db.py:1246-1268`）**job_id 优先**，直接 `SELECT * FROM transferred_item WHERE job_id=? ORDER BY id DESC LIMIT 1` | **成立**。`flag_review` 写入的 `{"raw_name","category","path"}` 被收尾的 `db.update_job(jid, _jst, msg, res)`（`transfer.py:1628`）整块覆盖 → 复核卡片 `raw_name`/`path` 为空；`_find_review_item` 退化为「该 job 最后一条台账行」→ 人工修正写进**另一个文件**的台账行（台账是审计与跨分类查重依据）。另 `common.update_job` 用 `detail or {}`（`services/common.py:71-79`）会把已有 detail 覆盖成 `{}` |
| R4-C-02 review 永不解除 | 同 R4-A P1-1（两个子代理独立命中），父 agent 已逐行确认 `flag_review` 不改 status、收尾写 `done`、白名单不含 `done`/`fail`、无 rowcount 判定、无条件 `ok:True` | **成立**，与 R4-A P1-1 同一问题，C-P2-20 回归，本轮第一优先级 |
| R4-C-03 downloader watchdog | 读 `app/services/downloader.py:648-690`：`_reap_stalled_downloads` 判据 `if (not alive) or stale_hb:` → `with _LK: _ACTIVE.discard(r["id"])` → `UPDATE download_task SET status='queued', run_owner=NULL WHERE id=? AND status='downloading'`；**无 `tid in _ACTIVE` 守卫**，而函数 docstring 自称「同进程内 `_ACTIVE` 若仍持有则该 id 在本进程被跳过」，注释与实现相反。读 `downloader.py:159-177 _claim_dl`（CAS `WHERE id=? AND status='queued'`）与 `:191-197 _dl_touch`（**刷新 `run_started_at`**，所以 `stale_hb` 是心跳语义、不是启动时间语义 —— 报告中「心跳只在监控循环内调用、合并阶段停心跳」的部分成立，但 `run_started_at` 本身是心跳字段这一点需以此为准） | **成立，但建议降级为 P1**。触发前提是心跳中断超过 `DOWNLOAD_STALL_SECONDS=1800s`：正常下载期 `_dl_touch` 持续刷新，只有 `_merge_parts`（无超时）阶段停心跳，需要单个大文件合并 >30 分钟才命中；命中后 watchdog 复位 queued + `_ACTIVE.discard` → `_dispatch` 再起线程 → `_claim_dl` CAS 成功 → 双线程写同一 `save_path`。另外 `_release_dl(tid, owner=db.current_owner())` 的 owner 是进程级字符串，同进程内两个线程互相可清租约 |
| R4-C-08 `_dir_lock` + `LRUDict(2048)` | 与父 agent 早前独立复核一致：`services/transfer.py:301` `_RUN_LOCKS = LRUDict(2048)`、`core/cache.py` 超限 `popitem(last=False)` 淘汰最久未访问项；C-1 把持锁时长从「主线程返回」拉长到「daemon 线程真正结束」 | **成立**，C-1 放大已知 C-P2-11；与 R4-A P1-4 同一根因（fn 永不返回则锁永久持有） |

补充：其余条目（R4-C-04..07、09..27）本轮**未逐行复核**，保留子代理结论与证据等级标注。

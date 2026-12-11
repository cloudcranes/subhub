# R4-A 只读审查报告：R3 修复引入的回归与新代码缺陷

审查对象：`8ba1cb5..8fbefbf`（64 文件 +1859/-153，R3 已上线 live 2.32.3）
仓库根：`/tmp/subhub-github-1796741758`（下述路径均为相对该根）
方式：只读（read/grep/glob + 只读 shell），未改任何文件、未构建、未部署、未触碰 live
结论：**P0 × 0，P1 × 6，P2 × 25**（共 31 条，均为 R3 区间新引入或修复未闭环；已修项与「判定暂缓/不修」清单未重报）
未核实前提：live `/vol1/@appdata/subhub/.env` 权限 `-rw------- subhub subhub`，本 shell 无权读取，`SUBHUB_TRUSTED_PROXIES` / `SUBHUB_REQUIRE_AUTH` / `SUBHUB_TOKEN_DISCLOSURE` 实际取值**未核实**（`sudo -n` 需口令）；涉及这三条配置的结论均标 [静态推断]。

---

## P1（功能缺陷 / 竞态 / 泄漏）

**P1-1 [已核实] `resolve_review` 状态守卫与生产实际状态不匹配 → 复核项永久无法关闭且假成功**
`app/core/db.py:1381-1384`
- 守卫：`UPDATE job SET review=0, stage='done', status='done' WHERE id=? AND status IN ('manual_review','failed','error','skip','interrupted','partial')`，**不检查 rowcount**，函数仍 `return {"ok": True, ...}`。
- 生产中 review=1 的唯一来源是 `flag_review`（`app/core/db.py:1218-1226`，只 `SET review=1, stage='manual_review'`，**不改 status**；唯一调用点 `app/services/transfer.py:1907`），随后 job 被 `_run_pan` 写成 `done`/`fail`（`app/services/transfer.py:1631`）或被 `_final_job_status` 写成 `done`/`fail`（`app/services/transfer.py:2091-2094`、`3016-3019`）。
- 触发：`done` 与 `fail` 都不在允许列表（列表里是 `failed` 不是 `fail`）→ UPDATE 命中 0 行 → `review` 恒为 1，`review_count`（`app/core/db.py:1175` `SELECT COUNT(*) FROM job WHERE review=1`）只增不减。
- 后果：`app/api/review.py:44-48` 判 `res.get("ok") is False` 不成立 → 回 HTTP 200 `ok:true`，前端显示处置成功但列表项不消失，且因状态已变（`done`）也无法再处置；人工复核队列永久堆积。全仓无任何 `update_job(..., "manual_review", ...)` 调用。
- 测试掩盖：`app/tests/test_closeout.py:17-18` 用 `add_job(..., "manual_review", ...)` 造数据，前提在生产不成立。
- 建议：`WHERE id=? AND review=1`，按 rowcount 判定，0 行返回 `ok:False`/「已被并发处置」；允许列表补 `fail`/`done`/`running`。

**P1-2 [已核实] `alert.fire` 以 `notify.send` 的入队返回值判「成功」→ 冷却仍被失败消耗 + 队列满时告警被静默吞并**
`app/core/alert.py:94-101` + `app/services/notify.py:124-135`、`84-92`
- `send()` 是异步的：`_enqueue(lambda: _send_sync(text,title))` 后立即 `return {"ok": True, "queued": True}`；`alert.fire` 用 `ok = bool(isinstance(res,dict) and res.get("ok"))` 判定并据此写 `_LAST[key]=now`。
- 后果一：A-6「等真正发送成功后再记冷却」**未生效**——真实 HTTP 失败发生在 worker 线程，`alert.fire` 永远看到 ok=True，冷却窗口照样被消耗，真实故障在冷却期内被静默抑制。
- 后果二：`_enqueue` 队列满 500 时丢弃通知（`notify.py:84-92`），`send()` 仍返回 ok:True → 告警被丢弃且冷却期内不再重试。
- 附带：`_INFLIGHT`（`alert.py:23,74-101`）因 send 立即返回，窗口仅微秒级，实际不提供并发去重。
- 建议：send 返回入队句柄/未来结果，或在 worker 侧回调记账冷却；队列满返回 ok:False。

**P1-3 [已核实] `_send_sync` 返回的 errors 列表被 worker 丢弃 → A-5 的 TG/飞书/push 业务失败判定不可观测**
`app/services/notify.py:47-64`（worker）、`153-162`（飞书 `code!=0`）、`168-182`（push `success=false`/`code!=200`）、`197-199`（TG `obj.get("ok") is False`）
- `_notify_worker` 只 `fn()` 忽略返回值，仅在抛异常时 `log.warn("notify.worker", _redact(e))`；A-5 新增的三处业务失败判定全部只写进 `errors` 列表。
- 后果：chat 不存在 / 被拉黑 / 关键词不匹配 / push 端返回失败码等业务失败仍然完全静默，修复未闭环（`_send_sync` 除 `notify.py:134` 外无其他调用方）。
- 建议：worker 改 `res = fn()`，errors 非空时 `log.warn("notify.send_failed", ...)`。

**P1-4 [已核实 + 静态推断] 目标锁在 daemon 线程永久挂起时永不释放 → 该目标此后所有转存全部 skip**
`app/services/transfer.py:2030-2047`（`_run_share_transfer`）、`2956-2990`（`_run_selective_transfer`）、`2026-2029`/`2956-2960`（acquire 失败写 skip）
- R3 把 `_lk.release()` 绑定到 `on_finish`（fn 真正结束）：`_run_with_timeout`（`1966-2021`）超时后主线程返回但 daemon 线程继续跑。
- 触发：fn 因网络挂起永不返回（这正是加墙钟上限的动因）→ on_finish 永不触发 → `_dir_lock`（`334-346`，`threading.Lock`）被永久持有。
- 后果：同 `分类|剧名|share_code` 的后续整包/选择性转存 `acquire(blocking=False)` 失败并写 `skip` job，需重启进程才恢复；默认 `RUN_MAX_SECONDS=21600`（`1204-1209`）超时后仍不释放。R3 前是主线程返回即释放（并发保护弱但不会永久卡死）。
- 建议：锁带时间戳、超期强制夺锁；或保证 fn 内所有网络调用有 timeout。

**P1-5 [已核实] tmdb F-P2-10 的 `max_ep` 口径把「未排期占位集」重新算进应集数**
`app/services/tmdb.py:496-511`（`_aired_count`）、`541-549`（`_cap_unaired`）
- `_aired_count` 改为取已播集的 `max(episode_number)`（`_val = max_ep if max_ep > 0 else aired`）；唯一消费方 `_cap_unaired` 用它算 `s["_unaired"] = max(0, total - aired)` 与 `s["episode_count"] = max(0, aired)`（应集数）。
- 与自身注释冲突：`_aired_count` 注释（`493-495`）与 `_cap_unaired` 注释（`547-548`）都写明「空 air_date 的占位集不计入已播，避免把占位集算成永久缺集」。
- 触发：季内存在编号空洞且空洞后有已播集（E01-E05 已播、E06-E09 未定档无 air_date、E10 已播）→ `max_ep=10` → 应集数=10 → 订阅补全按 E01-E10 判缺 → 去下载未播的 E06-E09；季内含高编号特番或分季连续编号时同样高估。
- R3 前：aired=6 → 应集数 6，不会补未播集。
- 建议：应集数取「已播集中的最大连续集号」或 `max(已播计数, 连续前缀长度)`，而非全局 max。

**P1-6 [已核实] sub_magnet F-1 兜底在 season_no>0 时是死代码，season_no==0 时产出 S00Exx 目标名且去重口径不一致**
`app/services/sub_magnet.py:169-176`（兜底 `eps=[(0,int(_ep))]`）、`330-332`（`if season_no > 0 and int(s) != season_no: continue`）、`81-92`（`_ex_pairs`）、`184-202`（`_target_name`）、`app/services/episodes.py:321-323`（`_label`）
- season_no>0（订阅带季号，常见）：`s=0 != season_no` → 兜底条目被丢弃，**修复无效**。
- season_no==0：条目存活 → `episodes._label((0,e))` 产出 `S00E01` → 经 `normalize._std_name(show, 0, e, ...)`（`sub_magnet.py:200`）落成目标名 → 入库文件名/季目录出现 S00；同时 `_ex_pairs` 对非元组 existing 用 `int(default_season or 1)`（季 1），与新计划季 0 不匹配 → `key in ex_pairs` 去重失效，可能重复提交已入库集。
- 建议：兜底用 `season_no or 1`（或 `_item_season`）而非硬编码 0，并让 `_ex_pairs` 与计划侧季号口径一致。

---

## P2（可维护性 / 条件性风险 / 修复未闭环）

**P2-1 [静态推断] B-3 让 unix 网关路径无条件判「本机」→ 经 fnOS 网关的任意已登录账号可免令牌写配置/执行 reap/重启**
`app/app.py:277-278` 新增前置短路 `if not client_address or isinstance(client_address, str): return True`，使 `_is_local_effective` 对 app.sock 网关连接恒为 True，而它正是写闸门（`app/app.py:603-607`，全部 POST/PUT/DELETE）与管理面（`app/app.py:406-415` + `609-610`，`_MGMT_PREFIXES`=`/api/settings` `/api/app/restart` `/api/cloudstatus` `/api/auto` `/api/sources` `/api/xunlei/trash` `/api/cd2` `/api/reap` `/api/cloud`）的判据。R3 前该路径走 `_effective_client_ip`，若 `SUBHUB_TRUSTED_PROXIES` 含 `unix`/`*` 则采信 XFF、远程来源判非回环 → 拒绝；R3 后不再受该配置覆盖。与 `_is_unix_conn` docstring（`app/app.py:284-287`：「网关路径无法证明真实来源是本机：任何已登录 fnOS 的账号（含非管理员）都会经它进来」）直接矛盾——本轮只把 `_is_unix_conn` 接到令牌下发闸门（`app/app.py:312`），未接到管理面/写闸门。触发前提：`SUBHUB_REQUIRE_AUTH` 默认关闭 + 部署经 `trim_http_cgi` 网关；默认空 `SUBHUB_TRUSTED_PROXIES` 下行为与 R3 前一致，故属条件性回归。建议：unix 网关路径不要短路为 True，按 XFF/显式配置判定。

**P2-2 [已核实] `_is_local_addr` / `_ip_is_private` / `_ip_is_loopback` 的「空 ip 不再可信」是死分支**
`app/app.py:113-116` 的 `if not ip: return False` 仅在 `client_address` 为非空 tuple/list 且首元素为空时可达；AF_INET accept 恒给 `(ip, port)`，unix socket 走 `not client_address`/str 分支已在上方 return True（`app/app.py:103-106`）。B-3 在这三个函数上无行为变化。

**P2-3 [已核实] 本地判定双实现分裂 + 注释与实现不符**
`app/api/settings.py:65` 仍 `trusted = ("*" in tp) or …`，而 `app/app.py:233` 已删除 `"*" in tp`；同一请求在 app 层判「本机放行」、在 settings 层判「非本机 403」。`app/app.py:209` 注释仍把 `*` 列为受支持取值。

**P2-4 [已核实] `deploy:pathfix:<相对路径>` 经 API 不可用**
`tools/migrate.py:~1764` 新增 `if not os.path.isabs(path): path = os.path.join(STRM, path)`，但 `app/api/reap.py:181` 先做 `real = os.path.realpath(payload.strip())`（相对进程 CWD，live app CWD 非 STRM 根）并要求落在 `strm_root` 下 → 相对载荷在 reap 侧即被拒，新分支不可达。`app/api/reap.py:161-164` 的注释只为 strm-prune/strm-fill 排除了 realpath 检查，漏了 pathfix。

**P2-5 [已核实] STRM 根双源耦合**
`app/api/reap.py:140` 用 `config.g("STRM_ROOT")`，`tools/migrate.py:47` 用硬编码 `STRM = "/vol2/@team/Downloads/strm/123"`；改配置后两层守卫语义分裂（migrate 侧为最终生效校验，fail-closed）。R3 新测试 `app/tests/test_r3_p0_3_deploy_guard.py` 用 `monkeypatch.setitem(config.ENV, "STRM_ROOT", "/vol2/@team/Downloads/strm/123")` 强制对齐，掩盖该耦合；且该测试未覆盖相对路径、`/tmp` 允许根 + 符号链接、`spool-ls`。

**P2-6 [静态推断] `/tmp` 列入 root 侧搬运允许根 + realpath 与使用之间的 TOCTOU**
`app/api/reap.py:147` 与 `tools/migrate.py` `_guard_deploy_path` 默认 allow_roots 均含 `/tmp`（1777，任何本地用户可写）。`cmd_spool_copy` 校验后执行 `os.makedirs(dst, exist_ok=True)`、`os.chmod(dst, 0o777)` 与复制，中间可被替换为指向 `/etc` 等目录的符号链接（`os.chmod` 跟随符号链接）。前提：本地非 root 账号 + 能触发 deploy 通道。

**P2-7 [静态推断] `cmd_pathfix` 对 STRM 内符号链接文件 chmod 跟随链接**
`tools/migrate.py` `cmd_pathfix` 用 `os.walk(path)`（不跟随目录符号链接）但对 `fnames` 逐个 `os.chmod(os.path.join(base, f), 0o644)`，`os.chmod` 跟随符号链接 → 可把 STRM 内指向 `/etc/shadow` 的链接目标改成 644。前提：能在 STRM 内创建符号链接。

**P2-8 [已核实] `cmd_py` 临时脚本名只有秒级时间戳**
`tools/migrate.py:~1795` `fpath = "/vol3/1000/code/movies/.py_run_%s.py" % time.strftime("%Y%m%d-%H%M%S")` 无 pid/随机数，同一秒两次并发 `py:` 调用会互相覆盖源文件并被对方 finally 删除。

**P2-9 [已核实] `_redact` 未覆盖飞书 webhook token**
`app/services/notify.py:18-38` 只处理 `NOTIFY_TG_TOKEN` 精确替换、`bot\d+:[A-Za-z0-9_\-]+` 正则、`NOTIFY_PUSH_URL` 末段（len>=8）；`NOTIFY_FEISHU_WEBHOOK`（`https://open.feishu.cn/open-apis/bot/v2/hook/<uuid>`）未脱敏，`_post_json` 抛 `HTTPError` 时 `str(e)` 含完整 URL → 飞书 webhook token 明文进 `errors`/日志（`notify.py:164`）。另 push URL 的 token 若在 query 且末段 <8 字符则漏脱敏。附带：`_TG_TOKEN_RE = None`（`notify.py:~10`）声明后从未使用，死变量。

**P2-10 [已核实] `_ensure_worker` 在 `t.start()` 失败时不复位 `_NOTIFY_STARTED`**
`app/services/notify.py:69-77` 先置 `_NOTIFY_STARTED[0]=True` 再 `t.start()`；若 `t.start()` 抛（线程资源耗尽），标志永久为 True，队列永久停摆——A-12 的 finally 复位只覆盖 worker 启动后的退出，不覆盖启动失败。

**P2-11 [静态推断] `_final_job_status` 的终态保护可被 `running` 写绕过**
`db.update_job(jid,"running")`（`app/services/transfer.py:2073-2076`、`2998-3003`）未走 `_final_job_status`；若 impl 线程在主线程写 `timeout` 之后才执行到 running 写（线程启动饥饿/GC），job 会 timeout→running，随后 `_final_job_status(jid,"done")`（`1942-1963`）读到 running 即覆盖 → 保护失效（窗口极窄）。另 `db.get_job` 抛异常时 `_cs=""` 直接放行覆盖（`1946-1950`）。

**P2-12 [已核实] `api/library.py` B-P2-7 用 `os.path.abspath`（纯词法）而非 `realpath`，符号链接可越出 DATA_DIR**
`app/api/library.py:277-284` 的 `target == r or target.startswith(r + os.sep)` 在 DATA_DIR 内存在指向外部的符号链接时被绕过（`open(target,"w")` 跟随链接），与 reap.py/migrate.py 守卫统一用 realpath 的做法不一致；`".." not in ...split(os.sep)` 在 abspath 归一后恒真，属冗余检查。

**P2-13 [已核实] btnull `_ip_unsafe` docstring 声称覆盖 6to4，实际未覆盖**
`app/integrations/btnull.py:129-133` 注释写「拆解 IPv4-mapped/6to4 等」，但只处理 `ipv4_mapped`；`2002::/16`（6to4）、`64:ff9b::/96`（NAT64）、`fec0::/10`（`is_site_local`，不在 `is_private` 内）均判为安全。实际利用需本机存在对应过渡路由，风险低，但注释与实现不符。

**P2-14 [已核实] guards.py F-3 对每个子目录强制 `cd2.list_dir(..., force=True)`**
`app/services/guards.py:147-152` 绕过缓存逐子目录打 CloudDrive2，大分类（数百剧目录 × Season N）下 `cross_dir_dupes` 每次转存触发 N+1 次 API 调用，可能拖慢转存或触发上游限流；注释写「最多下探 2 层」但实现只下探 1 层。

**P2-15 [已核实] core/log.py B-P2-4 只对新建日志文件 chmod 600**
`app/core/log.py:224-233` 仅在 `_existed` 为假时 `os.chmod(path, 0o600)`，升级前已存在的 `app.log` 仍保持原权限（含告警正文/路径）；`_DEGRADED_WARNED`（`log.py:110-111`）模块级只报一次，锁路径变更或恢复后再次失败不再提示。

**P2-16 [已核实] magnet_search F-P2-13 让「空结果/任一源报错」永不写缓存**
`app/services/magnet_search.py:323-330` `partial = bool(errors) or not items`，无结果或任一源失败时跳过 `_CACHE`，300s 缓存对这类查询失效 → 高频搜索持续打全部上游源（配额/限流压力）。

**P2-17 [已核实] ranking `_se_ep` 混合格式会重复计数**
`app/services/ranking.py:127-143` 同一集在同目录混用 `S01E01` 与 `E01`/`第01集` 时分别得 `(1,1)` 与 `(0,1)` → `episodes` 虚增，影响评分（`ranking.py:201-205`）与 `app/services/transfer.py:956`/`2763` 的「单集资源」判定（`int(v.get("episodes") or 1) <= 1`）。

**P2-18 [静态推断] xunlei_local `_claims` 改 0700 可能影响跨 uid 认领**
`app/services/xunlei_local.py:382-383` `_claims_dir` 由默认权限收紧为 `0o700`，若迅雷容器以其它 uid 运行且需读写 `_claims`，认领/落库会失败（容器 uid 未核实）。

**P2-19 [已核实] `cmd/main` D-2 的 `return 1` 被 restart 路径吞掉，且 `start_process` 因 `status` 命中直接 return 0 → 假成功**
`cmd/main:119` `restart) stop_process; start_process ;;` 不检查返回值（脚本无 `set -e`）；`cmd/main:100-108` D-2 在 SIGKILL 后仍存活时 `return 1`（**且不删 PID_FILE**）；`cmd/main:75-76` `start_process` 首行 `if status; then return 0; fi`，`status`（`49-55`）在 pid 存活且 cmdline 含 `app.py` 时返回 0 → 直接 return 0。后果：restart 报成功但仍是旧进程在跑，D-2 注释所述「否则上层会误以为已停止并继续，导致端口占用/双实例」并未闭环（变成静默不重启）。

**P2-20 [已核实] deploy_subhub.sh A-8 的「回滚」只重启服务、未还原代码；config 分支失败后服务保持停止**
`deploy_subhub.sh`（A-8 hunk）：app rsync 失败时 `log "中止部署并回滚"` 后只 `appcenter-cli start subhub`，**未用 `$BACKUP/app.old` 还原 APPDEST** → 半同步的新旧混合代码树被拉起；config rsync 失败分支只 `log` + `exit 1`，**不重启服务** → 部署后服务处于停止状态，需人工介入。

**P2-21 [已核实] deploy_subhub.sh `drain_inflight` 把 sqlite3 报错吞成 0 → 误判「已排空」直接停服**
`deploy_subhub.sh`（D-7 hunk）：`n="$(sqlite3 "$PKGVAR/subhub.db" "SELECT count(*) FROM job WHERE status='running';" 2>/dev/null || echo 0)"`；数据库繁忙/表缺失/文件不可读时 stderr 被丢弃并回退 `0` → 打印「在途任务已排空」并继续停服，D-7 的保护 fail-open 静默失效。

**P2-22 [静态推断] deploy_subhub.sh `_prune_backups` 未排除当前 `$BACKUP`**
`deploy_subhub.sh`（A-17 hunk）：`ls -1dt "$dir"/deploy-* | tail -n +4 | xargs rm -rf` 按 mtime 取前 3，未排除刚创建的 `$BACKUP`；若某旧备份目录 mtime 异常（时钟回拨、`cp -a` 保留未来时间戳）导致当前目录不在前 3，则刚生成的备份会在 rsync 前被删除，部署失去回滚点。

**P2-23 [静态推断] api.js E-5 把 body 读取纳入 20s 超时窗口 → 慢速大响应新增 abort 失败模式**
`app/static/js/api.js:7`（`API_TIMEOUT = 20000`）、`33-45`：原实现 headers 到达即清 timer，body 慢也能读完；现在 body 读取在 timer 生效期内，headers 快但 body 慢的大响应（订阅列表、任务列表、review 列表、日志 tail 等）在 20s 内读不完会被 abort 并报「请求超时」。属预期收紧，但未按响应体大小/端点区分，建议大响应端点单独放宽 `opt.timeout`。

**P2-24 [已核实] settings 掩码按词根误伤非密钥键，同时 URL 类键脱敏不全**
`app/api/settings.py:471-482`：`sens = ("TOKEN","PASS","KEY","SECRET","COOKIE","WEBHOOK")` 子串匹配 + `_SENSITIVE_URL_KEYS = {NOTIFY_PUSH_URL, NOTIFY_FEISHU_WEBHOOK}`。
- 误伤：`SUBHUB_TOKEN_DISCLOSURE`（开关值，含 TOKEN）、`JIAOFU_COOKIE_FILE`、`ARIA2_VPS_RPC_SECRET_FILE`（都是**路径**，含 COOKIE/SECRET）被返回 `***` → 设置页看不到当前开关状态与配置路径。
- 漏脱敏：`QBT_VPS_QBT_URL`、`ARIA2_VPS_RPC_URL` 不在 URL 白名单，若内嵌 `user:pass@` 则明文回显。

**P2-25 [静态推断] POST `/api/settings` 无服务端 `***` 守卫，仅靠前端跳过**
`app/api/settings.py:486-511` 对提交值不做掩码占位符过滤；唯一保护是 `app/static/js/pages/settings.js:158`（`if (orig === '***') { if (val !== '') body[k] = val; }`）。任何其它客户端（脚本/自动化）先 GET 再整包 POST 会把全部敏感键写成 `***`，密钥被破坏且写入 `.env` 落盘。建议服务端 `if sv == "***": continue`。

---

## 已确认无问题（R3 区间逐行回读，未发现问题）

- `app/core/db.py` `_BOOT_TS` 守卫（`209-225`）：`now()`（`1573-1574`，`time.strftime` 本地时间）与 `time.mktime(time.strptime(...))` 同为本地时区，**无 8h 偏移误判**；`init()` user_version 只告警（`277-288`）符合设计。
- `app/core/state.py` `migrate_legacy_data()`（`59-88`，C-P2-12）：`shutil.copy2` + `os.replace` 原子替换，`.json` 解析失败才重写，异常清理 `.tmp`。
- `app/services/downloader.py`：`_dispatch` 槽位回滚（`606-619`，C-P2-27，仅覆盖 `Thread.start()` 失败，与 `_run_one` finally `971-1005` 不重叠）；`_download_file` 两处取消复查（`~901-965`，C-P2-26）只 `_set(speed=0, eta=0)`，`_set`（`151-156`）不覆盖 status，语义正确；`_reap_stalled_downloads`（`647-688`）只复位 `downloading`。
- `app/services/library_apply.py` `rollback()`（`502-570`，C-P2-14）：`not man` 无锁返回 → `acquire(blocking=False)` → 拒 `running` → `_rollback_locked` → `finally: release()`；`_APPLY_LOCK` 为普通 Lock（`29`），无同线程重入路径。
- `app/services/substat.py`（`89-98`、`162-171`、`218-243`）：`categories.rel` 新口径与 live `/vol2/@team/Downloads/strm/123` 顶层布局（无 EMBY 层）一致，无回归。
- `app/services/normalize.py:204` 改调 `_season_or_none`（`70` 已定义），无 NameError。
- `app/services/library.py` `scan()`（`116-126`，F-P2-15）数字兜底正确。
- `app/services/strm.py` `_strm_dir_for`（`46-68`，B-P2-8）：`categories.rel` 已把绝对路径归一成相对（`base()` 走 `_EMBY + "/" + cat.strip("/")`），新增 `..` 检查属纵深防御，无绝对路径逃逸。
- `app/services/transfer_backends.py` F-4（`321-324`、`644-647`）：`items` 由 `_copy_prelude` 返回（`240`/`551`），`ex_keys` 由 `existing_fast` 定义（`287`/`557`），`_leaf_key` 入参形状与基线 `145` 一致，无 NameError/形状不匹配。
- `app/services/tmdb.py` `_aired_count` 消费方唯一（`541`），无其它按「已播计数」语义使用的地方（口径问题见 P1-5）。
- `app/services/aria2_vps.py:110` / `app/services/qbt_vps.py:146` ssh `--` 分隔正确；`qbt_vps.py:176` 的 `target` 只是展示串。
- `app/services/xunlei_local.py` spool `0o1777`（`128-133`、`823-828`）、claim 文件 `O_CREAT|O_EXCL|0o600`（`412-420`）正确（`_claims` 0700 见 P2-18）。
- `app/api/reap.py` `_under`（`real == rt or real.startswith(rt + os.sep)`）无前缀混淆；子命令白名单 + NUL/`..` 段拒绝正确。
- `app/api/runtime.py` `health()`（`168-180`）：`db.connx()` 存在（`db.py:88-118`，最外层 `BEGIN` 延迟事务 + commit/rollback，不关连接），健康检查不会因写锁失败。
- `app/api/feiniu.py` B-P2-3：`_detail`（`95-123`）`d.pop("path")`；`_poster_url`（`46-50`）只用 `posters` 不受影响；`_file_rows`（`84-92`）与分集 `path`（`117`）均只回显 basename。
- `app/api/settings.py` `_chk_user`（`317-324`）/ `_chk_abs_path_opt` 挂载正确；GET 掩码逻辑本身无越权。
- `app/core/log.py` `_resolve_level`（`51-56`）未知级别回退 info；`setup_logging` `keep` 处理正确。
- `build_clean.py` D-P2-1/D-P2-2：排除清单与 `FORBIDDEN_IN_ARTIFACT` 补齐；`verify_artifact` 同时校验 `app.tgz` 与外层成员（`_outer_members`）；`build()` 显式 `check_artifact=False`（打包前只校验候选清单）且打包后 `verify=True` 仍跑产物校验，闸门未空转；`--check` 分支（`main:353`）启用产物解包校验。
- 前端：`app/static/js/api.js` E-5 嵌套 try/finally 与「读取响应失败/请求超时」重抛逻辑正确；`app/static/js/pages/subs.js` E-4 撤销条件（`deleted >= 选中数` 且 `ok !== false`）正确；`app/static/js/pages/tasks.js` E-1 失败清 `_TASK_SIG` 正确；`app/static/index.html` 仅版本号 2.32.2→2.32.3（附 mode 0644→0755，无功能影响）。
- `app/app.py:677` 404 响应去掉 `path` 回显，无副作用。

## 建议修复优先级
第一梯队（数据/功能正确性）：P1-1（复核队列永久堆积）、P1-4（目标锁永久卡死）、P1-5（补入未播集）、P1-6（S00 命名 + 重复提交）。
第二梯队（可观测性/告警）：P1-2、P1-3。
第三梯队：P2-1（网关路径本机判定，需先确认 live `SUBHUB_TRUSTED_PROXIES`/`SUBHUB_REQUIRE_AUTH` 实际取值）、P2-19/P2-20/P2-21（部署与生命周期脚本假成功/fail-open）。

---

## 父 agent 独立复核（2026-12-12，读码核实）

| 条目 | 复核方式 | 结论 |
|---|---|---|
| P1-1 `resolve_review` 状态守卫 | 读 `app/core/db.py:1218-1226`（`flag_review` 只 `UPDATE job SET review=1, stage='manual_review'`，**不改 status**）+ `db.py:1381-1384`（白名单 `('manual_review','failed','error','skip','interrupted','partial')`——注意是 `failed` 不是 `fail`，且**不含 `done`**；无 `cur.rowcount` 判定；无条件 `return {"ok": True, ...}`）+ `app/services/transfer.py:1904-1910`（唯一 `flag_review` 调用点，随后 `_run_pan` 把 status 写成 `done`/`fail`） | **成立**。与 R4-C-02 是同一问题（两个子代理独立命中）。生产中 review=1 的 job 收尾后 status 为 `done`/`fail`，均不在白名单 → UPDATE 命中 0 行 → `review` 永不归零、`review_count()` 只增不减、接口每次假成功。这是 C-P2-20 修复引入的回归，列为本轮第一优先级 |
| P1-5 tmdb `max_ep` 口径 | 读 `app/services/tmdb.py:490-511`：`_val = max_ep if max_ep > 0 else aired`，`max_ep` 取已播集的 `max(episode_number)`；函数内注释明确写「应集数取下界应取已播集的 max(episode_number) 而非已播计数，否则季内有集号空洞时 E12 被误判多集」 | **成立（口径冲突真实存在）**。F-P2-10 的原意是修「空洞被误判多集」，但副作用是：编号空洞后有已播集、且空洞处是**未排期占位集**（有 episode_number 无 air_date）时，占位集被计入应集数 → 补全会去下载未播集。两条修复目标互斥，需要按「已播集合是否连续」择一，R4-A 建议正确 |
| P1-6 `sub_magnet` 兜底季号 0 | 读 `app/services/sub_magnet.py:165-178`（`eps = [(0, int(_ep))]`）与 `:329-332`（`if season_no > 0 and int(s) != season_no: continue`） | **成立**。season_no>0（订阅带季号，常见）时兜底条目被整包丢弃 → F-1 修复对最常见场景无效；season_no==0 时落 `S00Exx` 且与 `_ex_pairs`（`int(default_season or 1)`）键不等 → 去重失效。与 R4-F P1-1/P1-2 同一问题 |

补充：P1-2（`alert.fire` 以入队返回值判成功）、P1-3（worker 丢弃 `_send_sync` 的 errors）、P1-4（`_dir_lock` 在 daemon 线程永久挂起时永不释放）三条本轮**未逐行复核**，保留子代理结论；其中 P1-4 与父 agent 早前独立复核结论一致（`_run_with_timeout` 的 `on_finish` 绑在子线程 finally，fn 永不返回则锁永久持有）。

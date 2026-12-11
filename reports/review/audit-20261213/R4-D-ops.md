# R4-D 运维、部署、打包与 live 配置一致性 — 只读审查报告

## 一、范围与方法

- 维度：R4-D（运维 / 部署 / 打包 / live 配置一致性）。基线 HEAD `8fbefbf`，R3 修复区间 `8ba1cb5..8fbefbf`，live 2.32.3（2026-12-12 04:11 走 `--manual`）。
- 方法：只读。`read`/`grep`/`glob` + 只读 shell（`ls`/`cat`/`stat`/`diff`/`git log|show`/`python3 build_clean.py --check`）；**未执行 build_clean 打包、未写任何文件、未做 git 写操作、未部署、未动 live**。
- 能力选择：已加载 `ov-experience-memory` 并检索 `viking://user/Alanmaster/memories/experiences`（命中：订阅版本部署、飞牛 fpk 打包验证、飞牛受控发布、外挂脚本入库前密钥扫描、面板部署验证闭环；要点：NEVER 绕过受控部署入口、NEVER 覆盖生产 DB/凭据、构建成功≠部署完成、须比对校验和）。无其他匹配 skill/MCP。
- **本轮取证边界（重要）**：当前 uid=928(Harness)，`root@127.0.0.1` SSH 不可用（publickey/password 拒绝），因此 `/vol1/@appdata/subhub`（PKGVAR：`.env`/`subhub.db`/`venv`/`app.pid`）与 `/vol1/@appdata/subhub-backup/deploy-20261212-041128` **不可读**。涉及 PKGVAR 内容的结论一律标 `[静态推断]`。`/vol1/@appcenter/subhub`（live 代码）已只读核实。
- 环境事实（已核实）：**无 `sqlite3` 命令**；有 `/usr/bin/btrfs`、`/usr/local/bin/appcenter-cli`、`/var/apps/nodejs_v24/target/bin/node`。
- 树结构事实（已核实）：`/vol3/1000/code/movies` **不是 git 仓库**；唯一 git 仓库是镜像 `/tmp/subhub-github-1796741758`（HEAD `8fbefbf`，working tree 干净）。二者布局不同（源码 `fpk/app` + 根 `migrate.py`；镜像 `app/` + `tools/migrate.py`），但业务代码逐文件一致（`diff -rq app fpk/app` 仅差 `.env`/`.pan123_device.json`/`access_token.txt`/`app.log*`/`app.sock`/`data`/`jiaofu_cookies.json.lock`/`subhub.db` 这些本地运行态文件；`cmd/` 与 `migrate.py` 完全一致），唯一实质差异是 `Makefile`（`APP := app` vs `fpk/app`）与 `manifest`（2.32.2 vs 2.32.3）。
- 结果：**P0 0 项 / P1 13 项 / P2 14 项**。R3 已修项复查：D-1 正确、D-2 本体正确但调用方全吞、D-4 分支逻辑正确但本机走不到、A-17 正确、A-18 只修了 `cmd_py`（`cmd_xl` 仍漏）、D-P2-1/D-P2-2 打包侧正确但 CI 侧空转、D-P2-8 **引入即失败**。

---

## 二、P1（功能缺陷 / 竞态 / 数据风险，按严重度排序）

### P1-1 无 sqlite3 时数据库备份为热拷贝且失败不中止部署
- 位置：`deploy_subhub.sh:39-45`（`command -v sqlite3` 分支）、`:44`（`cp -a "$PKGVAR/subhub.db" "$PKGVAR/subhub.db-wal" "$PKGVAR/subhub.db-shm" "$BACKUP/" 2>/dev/null || true`）、`:49`
- 触发条件：本机**已确认无 sqlite3**，因此 2026-12-12 04:11 那次部署走的正是 44 行的 cp 分支；且 `:26-50` 的 `snapshot_and_backup` 在 **`:132` 停服之前**执行，备份时服务仍在写库。
- 后果：WAL 模式下对运行中的 `subhub.db` + `-wal` + `-shm` 做三次独立 `cp`，三个文件可能来自不同事务点，得到的备份集**不自洽**；同时 `|| true` 让 cp 失败（磁盘满 / 权限）也**不中止部署**，`:49` 只打印目录里有什么，运维无法从日志判断备份是否完整。
- 证据等级：分支走向 `[已核实]`（环境无 sqlite3 + 脚本 39-45 行已读）；备份撕裂 `[静态推断]`（备份目录 root-only 不可读，未做 integrity_check）。
- 建议修法：把 `sqlite3 .backup` 换成 `python3 - <<'EOF'`（`import sqlite3; sqlite3.connect(src).backup(sqlite3.connect(dst))`）——本机 `python3` 可用且 `tools/migrate.py:1618 cmd_dbscan` 正是用 Python 的 sqlite3；备份后立刻 `PRAGMA integrity_check` 并在失败时 `die`，不再 `|| true` 静默继续。

### P1-2 手册数据回滚指令会在服务运行时覆盖 WAL，产生损坏风险
- 位置：`deploy_subhub.sh:166`（`die "已回滚代码。数据回滚：cp -a $BACKUP/subhub.db* $PKGVAR/ 或快照 ${PKGVAR}-snap-$SNAP_TAG"`）
- 触发条件：健康校验失败走 `:161-166` 回滚分支后，运维照抄 166 行提示执行 `cp -a $BACKUP/subhub.db* $PKGVAR/`。此时 `:165` 已经 `appcenter-cli start` 把服务拉起来了，`$PKGVAR` 下存在**当前**的 `subhub.db-wal`/`-shm`。
- 后果：直接覆盖主库文件而不先停服、不先删除现存 `-wal/-shm`，SQLite 会在旧主库上重放**不属于它**的 WAL，日志与库页错配 → 库损坏 / 订阅与任务数据丢失。而本机备份本身就是 P1-1 的热拷贝，两个问题叠加时回滚等于二次破坏。
- 证据等级：`[静态推断]`（未实际执行回滚）。
- 建议修法：把 166 行改成一段可执行的回滚子命令：先 `appcenter-cli stop` + 确认进程退出 → `rm -f $PKGVAR/subhub.db-wal $PKGVAR/subhub.db-shm` → `cp -a $BACKUP/subhub.db $PKGVAR/` → `python3 -c "import sqlite3;print(sqlite3.connect('$PKGVAR/subhub.db').execute('PRAGMA integrity_check').fetchall())"` → 再 start。

### P1-3 无 sqlite3 时在途任务排空被整体跳过，每次部署强杀 running job
- 位置：`deploy_subhub.sh:117-129`，关键在 `:120`（`command -v sqlite3 >/dev/null 2>&1 || { log "⚠ 无 sqlite3，跳过在途任务排空检查"; return 0; }`）
- 触发条件：本机无 sqlite3 → 120 行直接 `return 0`，`:130` 的 `drain_inflight` 变成空操作；随后 `:132` 停服。
- 后果：D-7 修复在本机**完全不生效**——任何 `job.status='running'` 的转存/strm 任务在停服瞬间被 SIGTERM 打断，可能留下半完成目录、CD2 侧孤儿任务、ledger 与实际文件不一致。即使有 sqlite3，`:122-126` 也只是轮询等待，**不阻止排空期间新 job 启动**，且超时 120s 后仅打日志继续部署。
- 证据等级：`[已核实]`（120 行逻辑 + 环境无 sqlite3 + `core/db.py:296-299` 的 `job(... status TEXT ...)` 表结构与 122 行 SQL 一致，SQL 本身有效）。
- 建议修法：120 行改为用 `python3 -c "import sqlite3,sys;print(sqlite3.connect(sys.argv[1]).execute(\"select count(*) from job where status='running'\").fetchone()[0])" "$PKGVAR/subhub.db"` 兜底；排空期间应先置「维护中」开关阻止新 job（当前无此机制），超时后应 `die` 而不是继续。

### P1-4 停服后不校验进程/端口是否真的退出就覆盖代码
- 位置：`deploy_subhub.sh:132`（`appcenter-cli stop subhub 2>/dev/null || { [ -f "$PKGVAR/app.pid" ] && kill -TERM "$(cat "$PKGVAR/app.pid")" 2>/dev/null; sleep 3; }`）→ `:136` rsync 覆盖
- 触发条件：`appcenter-cli stop` 返回 0 但进程仍在（卡 D 状态 / 应用中心只标记停止）；或走 fallback 的 `kill -TERM` 后 `sleep 3` 不够（`cmd/main:102` 的优雅等待是 10s + SIGKILL，此处只有 3s 且无 SIGKILL）。
- 后果：旧进程存活时 rsync 覆盖 `app.py`/`core/*.py`/`services/*.py`，运行中线程/子进程（如 `services/reap.py:15` 的 `subprocess.run`、transfer 工作线程）可能加载到半新半旧的模块；随后 `:156` start 新实例 → 端口被旧进程占用 → `:161 verify_health` 失败 → 触发回滚，一次正常发布被误判为失败并回滚到旧代码。
- 证据等级：`[已核实]`（132 行无退出校验、无端口探测；对比 `cmd/main:90-113` 有完整 TERM→10s→KILL→再校验）。
- 建议修法：132 行后加「确认已停」门：循环检查 `/proc/$(cat $PKGVAR/app.pid)/cmdline` 含 `app.py` 或端口已释放，最多 15s，仍在则 `die`；fallback 分支补 `kill -KILL`。

### P1-5 rsync 失败的两条分支都不回滚，且 config 分支会把服务留在中间态
- 位置：`deploy_subhub.sh:136-139`（app rsync 失败 → `appcenter-cli start` + `exit 1`）、`:143-146`（config rsync 失败 → `exit 1`）
- 触发条件：rsync 返回非 0（23 部分传输 / 24 部分删除 / 磁盘满 / 权限）。
- 后果：136 分支**不回滚已同步的部分文件**——`$APPDEST` 里是半新半旧代码，只是把旧进程拉起来；143 分支更糟：**既不起服也不回滚**，此时服务已被 132 行停掉，停在「进程已停 + 代码半同步 + config 未同步」的中间态。A-8 修复只做到「中止」，没做到「回到已知良好状态」。
- 证据等级：`[已核实]`（136-146 原文）。
- 建议修法：两处都改成失败即 `rsync -a --delete "$BACKUP/app.old/" "$APPDEST/"` 回滚后再 `appcenter-cli start`；143 分支必须补 start（否则服务长期离线）。

### P1-6 回滚 rsync 不检查退出码，回滚后不做健康校验就宣称成功
- 位置：`deploy_subhub.sh:161-166`（`:164` `rsync -a --delete "$BACKUP/app.old/" "$APPDEST/"`，`:165` start，`:166` `die "已回滚代码…"`）
- 触发条件：健康校验失败触发回滚；回滚 rsync 因非常规文件（live 存在 `app.sock`，`srw-rw----`）或残留句柄返回非 0。
- 后果：脚本不检查 164 行退出码就 `die` 声称「已回滚代码」，实际可能是部分回滚；且回滚后**不做 `verify_health`**。叠加 `:106` 的 `rsync -a "$APPDEST/" "$BACKUP/app.old/"`（备份时同样未检查退出码），`--delete` 会把 `app.old` 里缺失的文件从 live 删掉 → 回滚目标本身可能不完整。
- 证据等级：脚本逻辑 `[已核实]`；`rsync -a` 对 socket 的具体行为 `[静态推断]`（未实测，遵守只读约束）。
- 建议修法：`:106` 与 `:164` 都加 `--exclude='*.sock' --exclude='*.lock' --exclude='app.log*'` 并 `|| die`；回滚后补一次 `verify_health`，失败则 `die "回滚后仍不健康"`。

### P1-7 CI 打包闸门路径不存在，D-P2-8 修复引入即失败
- 位置：镜像仓库 `.gitea/workflows/ci.yml` 末步 `run: python3 fpk/build_clean.py --check`（由 `1b7b77c fix(R3-Tier4): … CI 加 node/build 门(D-P2-8)` 引入，`git show 1b7b77c -- .gitea/workflows/ci.yml` 已核实原文）
- 触发条件：任何 push / PR 触发 CI。镜像仓库根目录**没有 `fpk/` 目录**，且 `git log --oneline --all -- fpk` 为空（仓库从未有过 `fpk/`）。实测 `python3 fpk/build_clean.py --check` → `python3: can't open file '/tmp/subhub-github-1796741758/fpk/build_clean.py': [Errno 2] No such file or directory`。
- 后果：自 `1b7b77c` 起 CI 最后一步必然失败 → 整条流水线红；同一提交里改的 `build_clean.py`（仓库根）才是正确路径，说明写步骤时把源码树布局误当成仓库布局。
- 证据等级：`[已核实]`（路径不存在 + 实测报错 + commit diff 原文）；「CI 已红」为 `[静态推断]`（Gitea `192.168.1.107:3000` 上无 subhub 仓库、GitHub 上也搜不到用户仓库，未能查 Actions 运行记录）。
- 建议修法：改成 `python3 build_clean.py --check`（实测在镜像根返回 `CHECK OK`）。

### P1-8 即使修好 P1-7，CI 里的产物解包断言仍永不执行（D-P2-1 空转未真正修好）
- 位置：`fpk/build_clean.py:189-217` `check(root, check_artifact)`，关键 `:199` `if check_artifact and os.path.isfile(art)`；`main:353` 让 `--check` 走 `check_artifact=True`
- 触发条件：CI 环境没有 `subhub.fpk` 产物（镜像仓库 `.gitignore` 忽略 `*.fpk`，CI 从不打包）。实测 `python3 build_clean.py --check` 输出「产物解包校验 …（无产物，跳过解包校验）」。
- 后果：`FORBIDDEN_IN_ARTIFACT`（`:91-127`，含 D-P2-1 补的 `*.sock/*.lock/*.pem/*.key/*.p12/id_rsa*/*.bak/*login.json/*.fpk*`）与 `FORBIDDEN_DIRS_IN_ARTIFACT`（`:130`）在 CI 里**一行都不会被执行**。D-P2-1 的「真解包断言」在流水线维度仍是空转。
- 证据等级：`[已核实]`（199 行原文 + 实测输出）。
- 建议修法：`--check` 在无产物时改为先 `build()` 到临时路径再 `verify_artifact`（或直接 fail）。

### P1-9 镜像仓库 manifest 版本未 bump（2.32.2），与源码/live 2.32.3 不一致
- 位置：镜像 `manifest` `version = 2.32.2`；源码 `fpk/manifest:2` `version = 2.32.3`；`fpk/app/static/index.html:13` `var V='2.32.3'`；live 实测 2.32.3。`git show fe57981 --stat` = `chore(release): bump 2.32.3 (R3 修复上线)`，**只改了 `app/static/index.html` 1 行**。
- 触发条件：从镜像仓库构建 fpk 并 `appcenter-cli install-fpk`；或日后按仓库 manifest 判断是否需要升级。
- 后果：`audit-20261210/00-summary.md:315` 已确认「`install-fpk` 对同版本已装应用只校验不替换」，版本号不变就得每次走 manual rsync。镜像 manifest 停在 2.32.2 → 从仓库出包会被当作旧版本，升级链路失效；同时仓库与 live 失去单一事实源。
- 证据等级：`[已核实]`（`diff manifest` + `git show fe57981 --stat` + 三处版本号实读）。
- 建议修法：镜像仓库补一条只改 `manifest` 的提交 `version = 2.32.3`，并把「manifest 与 `index.html` 的 `V` 必须同步」写进 CI 断言。

### P1-10 打包产物不含 `migrate.py`，但运行时 reap/deploy 通道依赖它
- 位置：`fpk/build_clean.py:36-48` `EXCLUDE_DIRS` 含 `tools`；`fpk/app/services/reap.py:11-13`（`py = MIGRATE_PY; if not os.path.exists(py): return {"ok": False, "error": "migrate.py not found: " + py}`）；`fpk/app/core/state.py:103`（`MIGRATE_PY = os.environ.get("MIGRATE_PY") or config.g("MIGRATE_PY", "")`）
- 触发条件：任何**全新安装**。本次产物实测：外层 22 项（`app.tgz cmd/{9 个} config/{privilege,resource} ICON.PNG ICON_256.PNG manifest wizard/uninstall i18n/{en-US,zh-CN}`），内层 app.tgz 122 项（`services 46, api 20, static 19, core 15, integrations 9, ui 5, config 3, proto 2, .env.example, app.py, requirements.txt`）——**无 `tools/`、无 `migrate.py`**。live `/vol1/@appcenter/subhub` 也**无 `tools/`**（已只读核实）。
- 后果：全新安装后 `MIGRATE_PY` 只能指向包外路径；当前 live 之所以可用，只能是 `.env` 指向工作区 `/vol3/1000/code/movies/migrate.py`（85656B，Harness 属主，不在产物也不在 live 代码目录）。该文件一旦被清理/移动/换机，热缓存清理、strm 维护、spool 搬运、pathfix 等 root 通道全部静默失效。
- 证据等级：产物与 live 目录 `[已核实]`；live `.env` 中 `MIGRATE_PY` 的实际取值 `[静态推断]`（PKGVAR root-only 不可读）。
- 建议修法：把 `migrate.py` 纳入产物（从 `EXCLUDE_DIRS` 移除 `tools` 并加进 `REQUIRED_IN_ARTIFACT`），或在 `install_callback` 里显式校验 `MIGRATE_PY` 可达；`services/reap.py:12` 的错误应升级为启动期自检。

### P1-11 `cmd/main restart` 忽略 stop 返回值，D-2 修复在 restart 路径被绕过
- 位置：`fpk/cmd/main:119` `restart) stop_process; start_process ;;`；对照 `:104-109`（D-2 修复本体）与 `:75-87` `start_process`
- 触发条件：`stop_process` 返回 1（`:106-108`：SIGKILL 后进程仍存活 / 无权 kill / 卡 D 状态），随后无条件 `start_process`。
- 后果：旧进程没死就起新实例 → 端口占用（新实例 `_port_ready` 失败，`:84` 记 FAILED 并可能 `:86` 删掉 PID 文件）或同端口双实例；D-2 想避免的「双实例」在 restart 路径原样存在。
- 证据等级：`[已核实]`。
- 建议修法：`:119` 改为 `stop_process || { log_msg "restart aborted: stop failed"; exit 1; }; start_process`。

### P1-12 应用中心回调链路把 stop/restart 的失败返回值全部吞掉
- 位置：`fpk/cmd/install_callback:43`（`"${APPDEST}/cmd/main" start >/dev/null 2>&1 || true`）、`fpk/cmd/upgrade_callback:7`（同上）、`config_callback` / `upgrade_init` / `uninstall_init`（`cmd/main stop|restart >/dev/null 2>&1 || true`）、`install_callback:45` / `upgrade_callback:9` 恒 `exit 0`
- 触发条件：应用中心触发安装/升级/配置变更/卸载回调。
- 后果：D-2 修好的 `stop_process return 1` 在真实调用链上**一次也生效不了**——失败被 `|| true` 吃掉，回调恒返回 0，应用中心认为成功。升级后服务可能仍跑着旧代码或根本没起来，而 UI 无任何错误。
- 证据等级：`[已核实]`（9 个 `cmd/*` 脚本全文已读；`install_init`/`config_init`/`uninstall_callback` 为空实现 `exit 0`）。
- 建议修法：回调里去掉 `|| true`，失败写 `${PKGVAR}/install.log` 并 `exit 1` 让应用中心显示异常。

### P1-13 `cmd/main` 的 PORT 解析与部署脚本不一致，且不剥引号/行尾注释
- 位置：`fpk/cmd/main:16`（`PORT="$(grep -E '^PORT=' "${PKGVAR}/.env" 2>/dev/null | tail -1 | cut -d= -f2 | tr -d '[:space:]')"`）、`:17` 兜底 8788、`:34` 注入 `exec env ... PORT='${PORT}'`、`:58-72` `_port_ready`
- 触发条件：`.env` 里 PORT 写成 `export PORT=8788`、带前导空格、`PORT = 8788`、带引号或带行尾注释。`deploy_subhub.sh:19` 的正则 `^[[:space:]]*(export[[:space:]]+)?PORT[[:space:]]*=` 更宽，两处口径不同。
- 后果：cmd/main 可能取不到值而回落 8788（与 `.env` 实际端口不符 → `_port_ready` 探测错端口，start 误判失败）；若取到带引号/注释的脏值，`app.py:878` `int(PORT)` 会抛 ValueError → 启动即崩。`core/state.py:95-98` 已有「.env PORT 与注入 PORT 不一致」告警，说明这条链路确实可能失配。
- 证据等级：`[已核实]`（16/34 行原文 + `state.py:91-98`）；具体 `.env` 写法 `[静态推断]`（PKGVAR 不可读）。
- 建议修法：cmd/main 与 deploy 脚本共用同一段解析，注入前 `[[ "$PORT" =~ ^[0-9]+$ ]] || die`。

---

## 三、P2（可维护性 / 残留 / 一致性）

### P2-1 PORT 行尾注释会让健康校验必然失败并触发假回滚
- 位置：`deploy_subhub.sh:19`（`sed -E 's/^[^=]*=//' | tr -d '[:space:]\"'`）→ `:20` `HEALTH="http://127.0.0.1:${PORT}/api/health"`；`fpk/app/core/config.py` `_load()` 同样**不解析行尾注释**
- 触发条件：`.env` 出现 `PORT=8788 # 主端口` → 19 行得到 `8788#主端口`。
- 后果：`HEALTH` 变成 `http://127.0.0.1:8788#主端口/api/health`，`curl -fsS` 必然失败 → `:161 verify_health` 判失败 → **一次完全成功的发布被回滚**。三处解析口径各不相同。
- 证据等级：`[已核实]`（三处代码原文）；实际 `.env` 是否含注释 `[静态推断]`。
- 建议修法：19 行加 `sed -E 's/#.*$//'`，拼 URL 前校验端口为纯数字。

### P2-2 备份清单不含令牌/设备文件，回滚后登录态丢失
- 位置：`deploy_subhub.sh:33-36`（`.env access_token.txt`）、`:44`（DB）、`:48`（`data/`）
- 触发条件：需要数据回滚。
- 后果：`pan123_token.json` / `.pan123_token.json` / `aliyun_token.json` / `jiaofu_cookies*.json` / `.pan123_device.json` 都不在备份里（镜像 `.gitignore` 明确列了这些是运行态密钥），回滚后 123 云盘与教父通道需重新登录，订阅链路中断。
- 证据等级：`[已核实]`。
- 建议修法：备份清单补 `*token*.json *cookie*.json .pan123_device.json`（与 `:111` 的 EXC 排除名单对称），备份目录 `chmod 700`。

### P2-3 `_prune_backups` 只保留 3 份且只在 `--manual` 分支生效
- 位置：`deploy_subhub.sh:98-104`（`rm -rf "$old"`）、`:104` 调用点；`install-fpk` 分支 `:67-84` 全程不调用
- 后果：`/vol1/@appdata/subhub-backup/` 无限增长（每份含 `app.old/` 整树 + DB + data/）；3 份窗口偏短——连续两次发布失败后第三份可能已是坏版本。`rm -rf` 目标由 `dirname "$BACKUP"` + `deploy-*` 构造，无路径越界风险。
- 证据等级：`[已核实]`。
- 建议修法：`install-fpk` 分支也调用 `_prune_backups`；保留份数改 5，并保留「最近一次健康成功」的那份。

### P2-4 rsync 排除名单与打包禁止名单不一致
- 位置：`deploy_subhub.sh:109-113` `EXC` 对比 `fpk/build_clean.py:52-88` `EXCLUDE_FILE_PATTERNS` + `:91-127` `FORBIDDEN_IN_ARTIFACT`
- 触发条件：源码目录出现 `conftest.py` / `pytest.ini` / `run_tests.sh` / `.pan123_device.json` / `*.pem` / `*.key` / `id_rsa*` / `*.bak` / `*.fpk`——这些**被 build_clean 排除，但不被 rsync 排除**。
- 后果：打包闸门拦住的敏感文件会被 manual rsync 原样同步进 live（live 现在就有 `conftest.py` 3387B、`pytest.ini`、`run_tests.sh`、`.pan123_device.json` 74B）。「打包安全」不等于「部署安全」。
- 证据等级：`[已核实]`（两份名单逐条比对 + live 实测）。
- 建议修法：EXC 与 `FORBIDDEN_IN_ARTIFACT` 统一来源，或两边各留一份并加 CI 一致性断言。

### P2-5 live `.env.example` 种子已过期
- 位置：live `.env.example` 2019B / Dec 12 00:27 vs 源码 `fpk/app/.env.example` 2120B / Dec 12 01:04；`deploy_subhub.sh:109` EXC 排除 `.env.example`；`fpk/cmd/install_callback:7-9` 只在 `${PKGVAR}/.env` 不存在时才用种子
- 后果：live 种子永远停在首次安装版本；`install_callback:12-25` 的最小安全兜底也不会被触发，因为 `.env` 已存在。
- 证据等级：`[已核实]`（两侧 size + mtime）。
- 建议修法：EXC 移除 `.env.example`（它不含密钥，`build_clean.py:133` 已列为 `REQUIRED_IN_ARTIFACT`），让种子随代码同步。

### P2-6 `upgrade_callback` 不重跑依赖安装，升级新增依赖不会进 venv
- 位置：`fpk/cmd/upgrade_callback:5-9`（只有 `chown` + `cmd/main start`）对比 `fpk/cmd/install_callback:32-39`（`venv` + `pip install -r requirements.txt`）
- 触发条件：升级且 `requirements.txt` 变更。当前只有 `requests==2.28.1`（全量 import 扫描确认非标准库只有 `requests`），属**潜伏**问题。
- 后果：venv 缺包 → `cmd/main:28-31` 回退系统 Python，若系统 Python 也没有则只打 ERROR 就继续 start；`:7` 的 `|| true` 让失败对应用中心不可见。
- 证据等级：`[已核实]`。
- 建议修法：`upgrade_callback` 补幂等的 `pip install -r requirements.txt`，失败 `exit 1`。

### P2-7 live 代码目录残留测试脚手架与运行态文件，无 `--delete` 永不复位
- 位置：live `/vol1/@appcenter/subhub` 实测含 `conftest.py`(3387B, Dec 11 23:46)、`pytest.ini`、`run_tests.sh`、`tests/`(4820B, Dec 9)、`.pytest_cache/`、`__pycache__/`、`.pan123_device.json`(74B)、`data.root.bak/`、`app.log`+`.1/.2/.3`、`app.log.lock`、`app.sock`；`deploy_subhub.sh:136`/`:143` 用 `rsync -a` **不带 `--delete`**
- 后果：live 长期携带测试代码与 pytest 缓存（体积与攻击面）；`data.root.bak/` 是历史迁移残留；删除某模块后 live 仍可能被旧 import 命中。
- 证据等级：`[已核实]`（live 只读 ls）。
- 建议修法：`:136` 改 `rsync -a --delete` 并把 EXC 扩到 `conftest.py pytest.ini run_tests.sh .pan123_device.json .pytest_cache data.root.bak`（先人工确认这些确实不需要）。

### P2-8 手动起服兜底与 `cmd/main` 争写同一份 `subhub.log` / `app.pid`
- 位置：`deploy_subhub.sh:156-159` 对比 `fpk/cmd/main:5-6`（`LOG_FILE="${PKGVAR}/subhub.log"`、`PID_FILE="${PKGVAR}/app.pid"`）与应用自身 `core/log.py:86-99`（写 `<PKGVAR>/app.log`，2MB×3 轮转）
- 触发条件：`appcenter-cli start` 失败走兜底分支；或之后应用中心/回调再调 `cmd/main`。
- 后果：三份日志口径（`subhub.log` 双写、`app.log` 应用写、`app.log.*` 轮转），排障易看错文件；PID 文件被两处写，`cmd/main:49-55` 的 `status()` 可能读到兜底写的 subshell pid → 误判。
- 证据等级：`[已核实]`。
- 建议修法：兜底分支改为直接调用 `"${APPDEST}/cmd/main" start`。

### P2-9 `build_clean.py` 排除目录与实际打包不一致（`reports` 未排除）
- 位置：`fpk/build_clean.py:36-48` `EXCLUDE_DIRS`（`__pycache__ .pytest_cache .git .idea .vscode tests data node_modules tools`）+ `:31-33` `_is_excluded_dir`（额外排除 `data`/`data.*`）；**`reports` 不在其中**
- 触发条件：`fpk/reports/**` 存在（当前有 `audit-20261210/`、`audit-20261212/`）。
- 后果：`select_files` 把 `fpk/reports/**` 计入「入选」，但 fnpack 实际不打包 → 打包前计数与产物成员数对不上。本次产物外层 22 项已确认无 `reports/`，属「计数虚高」而非泄露。
- 证据等级：`[已核实]`。
- 建议修法：`EXCLUDE_DIRS` 补 `reports`。

### P2-10 `cmd_xl` 临时脚本无 finally 清理（A-18 只修了 `cmd_py`），且实测有残留
- 位置：`/vol3/1000/code/movies/migrate.py:1591-1616` `cmd_xl`：`:1607` `runner = "/vol3/1000/code/movies/.xl_run_%s.py" % ts` → `:1608-1609` 写入 → `:1610-1612` `subprocess.Popen([... "python3", runner ...], start_new_session=True)`，**全程无 `finally` / 无 `os.remove`**。对比 `cmd_py:1792-1817` 的 `finally: os.remove(fpath)`（A-18 已修，根目录实测无 `.py_run_*` 残留）。
- 触发条件：手动 root 执行 `migrate.py reap --root xl:<json>`。
- 后果：每次调用永久留一个 `.xl_run_<ts>.py`。**实测残留**：`/vol3/1000/code/movies/.xl_run_20261202-232414.py`（2500B，`----------` root:root，Dec 2 23:24）。另 `:1610` 的 `out = open(log,"w")` 句柄父进程不关闭，detached 进程无 PID 跟踪、无超时。
- 证据等级：`[已核实]`（代码 + 残留文件实读）。
- 建议修法：与 `cmd_py` 同样加 `try/finally: os.remove(runner)`；记录 detached pid。

### P2-11 `XL_RUNNER` 硬编码工作区路径并一次性绕过全局 `PAN_XL=0`
- 位置：`migrate.py:1538-1549` `XL_RUNNER`：`SUBHUB_ENV`/`SUBHUB_DB` 硬编码 `/vol1/@appdata/subhub/*`、`sys.path.insert(0, "/vol3/1000/code/movies/fpk/app")`、`config.ENV["PAN_XL"]="1"` + `os.environ["PAN_XL"]="1"`、`PAN_XL_TIMEOUT` 默认放大到 21600
- 触发条件：手动 root 执行 `cmd_xl`。**Web 侧不可达**：`api/reap.py:111` `_ALLOWED_ROOT_PREFIXES = ("deploy:", "cd2:", "strm-orphans:")` 不含 `xl:`；`:193 _root_allowed` 只放行这三个前缀 + 显式 `SUBHUB_ALLOW_PY` 的 `py:`。
- 后果：与全局策略（`fpk/app/.env.example` `PAN_XL=0`，用户既定「不使用迅雷云盘」）冲突；且强依赖工作区绝对路径，换机/改目录即失效。
- 证据等级：`[已核实]`。
- 建议修法：`PAN_XL` 开启改为显式开关（`SUBHUB_ALLOW_XL=1`）；路径改为从 `MIGRATE_PY` 推导或读环境变量。

### P2-12 `cmd_deploy` 第二条 root 部署通道的备份必然失败且残留
- 位置：`migrate.py:1370-1432`：脚本体 `set -x` **无 `set -e`**；动作 = `cp -f $INST/subhub.db $INST/subhub.db.$ver.bak`（`INST=/vol1/@appcenter/subhub`）→ `cp -f fpk/subhub.fpk subhub.fpk.$ver.bak` → `python3 fpk/build_clean.py --root fpk` → `appcenter-cli install-local -d fpk -a yes` → 4 文件 md5 → `ls -l $INST/subhub.db`
- 触发条件：手动 root 执行 `migrate.py reap --root deploy: --apply`。**Web 侧不可达**（`api/reap.py:117-123 _DEPLOY_SUBCMDS` 只含 `pathfix:/strm-prune:/strm-fill:/spool:/spool-ls:`，`:126 _deploy_path_allowed` 要求子命令在白名单内并带路径参数，裸 `deploy:` 被拒）。
- 后果：live `/vol1/@appcenter/subhub` **实测无 `subhub.db`**（DB 在 PKGVAR），第一条 `cp` 必然失败；因无 `set -e`，脚本继续 `install-local` → **在完全没有数据库备份的情况下升级**；末尾 `ls -l` 同样指向不存在路径。残留：`/vol3/1000/code/movies/.deploy_run.sh`（`-rwxr-xr-x root root 1018 Dec 9 12:30`，无 finally 清理）与根目录 **91 个 `subhub.fpk.*.bak`**。
- 证据等级：`[已核实]`（代码 + live ls + 残留文件 + bak 计数）。
- 建议修法：删除或重写 `cmd_deploy`（部署唯一入口应是 `deploy_subhub.sh`）；若保留须 `set -euo pipefail`、DB 备份改指 `$PKGVAR/subhub.db`、`.deploy_run.sh` 加 finally、`*.bak` 纳入定期清理。

### P2-13 `cmd_upload` 临时文件在非 OSError 异常下残留
- 位置：`migrate.py:269-311` `cmd_upload`：`tmp = cpath + ".dshpart"`；size mismatch 分支 `os.remove(tmp); continue`；`except OSError` 分支清理 tmp
- 触发条件：`shutil.copyfile` 抛非 `OSError`（`KeyboardInterrupt` 等），或 `os.makedirs` 失败。
- 后果：`.dshpart` 半成品残留（若目标在 STRM/媒体目录下可能被后续扫描误认）；失败只 `print` 不返回非零退出码。
- 证据等级：`[已核实]`。
- 建议修法：改成 `try: ... except BaseException: os.remove(tmp); raise`，失败返回非 0。

### P2-14 版本号缺少单一事实源，运行时无法自报版本
- 位置：`fpk/manifest:2` `2.32.3`；`fpk/app/static/index.html:13` `var V='2.32.3'`；镜像 `manifest` `2.32.2`；`README.md` 无版本号；`fpk/app/core/config.py` 与 `/api/health`（`api/runtime.py:163-183` 只返回 `ok/db/uptime`）无版本字段；`app.py:926` 启动 banner 也不含版本
- 后果：排障时只能靠 `index.html` 的 `V`（需带令牌取首页）或文件 mtime 判断版本；`/api/health` 探测不出版本，回滚/升级后无法自动比对。
- 证据等级：`[已核实]`。
- 建议修法：版本收敛到 `manifest` 为源（`build_clean.py` 生成时写入），并在 `/api/health` 返回 `version`，让 `verify_health` 顺带断言版本。

---

## 四、已确认无问题

- **`fpk/build_clean.py` 打包安全（D-P2-1 / D-P2-2）**：`EXCLUDE_FILE_PATTERNS`（`:52-88`）与 `FORBIDDEN_IN_ARTIFACT`（`:91-127`）已含全部要求模式；`FORBIDDEN_DIRS_IN_ARTIFACT`（`:130`）= `{__pycache__, .pytest_cache, tests, data}`；`REQUIRED_IN_ARTIFACT`（`:133`）= `[".env.example"]`；必需文件断言（`:207`）覆盖 `manifest`/`app/app.py`/`cmd/install_callback`；`build()`（`:309-341`）先 `check(check_artifact=False)`、打包后 `verify_artifact`（`:282-306`，双层校验）、`os.replace` 原子替换。**本次产物 `fpk/subhub.fpk`（543905B）只读解包实测**：外层 22 项 + 内层 122 项，无 `.env`/token/db/log/tests/tools/reports；可疑命名命中仅 `core/accesstoken.py`、`core/log.py`、`static/css/tokens.css`（均为合法源码）。
- **D-1**：`fpk/cmd/main:9-11` `log_msg` 已前移，`:28/:31` 的早期调用不再因未定义函数失败。
- **D-2 本体**：`fpk/cmd/main:90-113` `stop_process` 走 `TERM → 10s 轮询 → KILL → 再校验`，`:95-98` 用 `_is_our_proc`（`:38-47`，比对 `/proc/<pid>/cmdline` 含 `app.py`）避免误杀，`:106-108` SIGKILL 后仍存活则 `return 1`。缺口只在调用方（P1-11 / P1-12）。
- **A-17**：`:19` 的 PORT 正则正确处理 `export`/前导空格/`PORT = `/引号；`_prune_backups`（`:98-104`）保留 3 份、`rm -rf` 目标由 `dirname "$BACKUP"` + `deploy-*` 构造，无路径越界风险。
- **鉴权 fail-closed**：`fpk/app/core/config.py` `_DEFAULTS` 含 `SUBHUB_BIND=127.0.0.1`、`SUBHUB_REQUIRE_AUTH=1`、`SUBHUB_TRUST_LAN_WRITES=0`、`SUBHUB_TOKEN_DISCLOSURE=loopback`、`QBT_VPS_ENABLED=0`、`ARIA2_VPS_ENABLED=0`、`CD2_OFFLINE_ENABLED=0`、`CD2_VERIFY_TLS=1`、`XUNLEI_LOCAL_DOWNLOAD_ENABLED=0`、`PAN_TRANSFER_SOURCES=123`；`app.py:601` 非回环写请求需令牌、`:609` 管理路径需回环或令牌、`:612` `_need` 时写方法需令牌、`:672` `GET /api/*` 也需令牌、`:651` 令牌披露限 loopback；`:870-873` 启动打印安全告警。`/api/health` 回环免令牌（部署脚本可用）且不回显异常细节（`api/runtime.py:163-183`）。
- **配置优先级**：`core/config.py` `_build_env` 顺序为 `_DEFAULTS` < `os.environ`（仅已知键）< 项目 `.env` < `SUBHUB_ENV` 数据目录 `.env`；`safe_int()` 坏值回退默认并落 `log.err`；`reload()` 有 `_RELOAD_LOCK`、做差集清理、`os.environ.setdefault` 不覆盖真实环境变量。
- **日志与轮转**：`core/log.py:86-99` `_persist_dir()` 优先 `SUBHUB_ENV`/`SUBHUB_DB` 所在目录（= PKGVAR），默认 `<persist>/app.log`，2MB × 3，与 live 实测（`app.log` + `.1/.2/.3`）完全吻合；写入与轮转都在 `<log>.lock` 的 `fcntl.flock` 内，降级只 warn 一次。
- **依赖一致性**：`fpk/app/requirements.txt` 仅 `requests==2.28.1`，全量 import 扫描确认非标准库只有 `requests`；`migrate.py:34` 顶层也只用 stdlib。
- **manifest 与权限声明**：`os_min_version=1.2.0401`、`checkport=false`、`desktop_uidir=ui`、`desktop_applaunchname=subhub.Application`、`config/privilege` = `{"defaults":{"run-as":"root"},"username":"subhub","groupname":"subhub"}`、`config/resource` = `{"data-share":{"shares":[{"name":"subhub"}]}}`、`wizard/uninstall` 提供 keep/delete 数据选项 —— 均合理且与 live 实际属主一致。
- **`deploy:` root 通道白名单**：`api/reap.py:111` `_ALLOWED_ROOT_PREFIXES`、`:117-123` `_DEPLOY_SUBCMDS`、`:126 _deploy_path_allowed`（子命令白名单 + 拒绝 NUL 与 `..` 段 + realpath 必须落在 STRM / 迅雷下载目录 / 工作区 / `/tmp` 之内）、`:193 _root_allowed`（`py:` 需 `SUBHUB_ALLOW_PY`）构成两级防线；`migrate.py:937 _guard_deploy_path` 与 `_guard_under_strm` 做二次 realpath 校验。裸 `deploy:`（可触发 `cmd_deploy`）被正确拒绝。
- **排空 SQL 有效性**：`deploy_subhub.sh:122` 的 `SELECT count(*) FROM job WHERE status='running';` 与 `core/db.py:296-299` 的 `job(id, ts, kind, target, status, message, detail)` 表结构一致。
- **源码树与镜像仓库业务代码一致性**：`diff -rq app fpk/app` 仅差本地运行态文件（且都被 build_clean 正确排除）；`cmd/` 与 `migrate.py` 逐字节一致。
- **D-4 的 sqlite3 分支逻辑本身**：`:40-42` 的 `sqlite3 .backup` 失败会回退 cp 并打告警，逻辑正确；问题只在无 sqlite3 环境（P1-1）。
- **A-18（`cmd_py`）**：`:1792-1817` 的 `finally: os.remove(fpath)` 有效，`/vol3/1000/code/movies/` 下实测无 `.py_run_*` 残留。

---

## 五、已知暂缓项（本轮无新证据，按要求不重报）

- D-P2-3 / D-P2-4 / D-P2-6：live 文件系统 ACL / 权限 / 工具属主。
- D-P2-7：README 文档缺失。

## 六、建议修复顺序（供 R4 修复轮排期）

1. **P1-1 / P1-2 / P1-3**（部署数据安全三连）：换 `python3 sqlite3.backup` + `integrity_check` 门、修正 166 行回滚指令、排空改 `python3 -c` 兜底 —— 这三条直接决定下一次发布失败时能否安全回滚。
2. **P1-7 / P1-8 / P1-9**（CI 与版本单一事实源）：`build_clean.py --check` 路径修正、`--check` 无产物时强制产出校验、镜像 manifest bump。
3. **P1-11 / P1-12**（D-2 修复收口）：`restart` 与 5 个回调去掉 `|| true`。
4. **P1-10**（产物缺 `migrate.py`）：决定「纳入产物」还是「安装期显式校验」。
5. **P1-4 / P1-5 / P1-6**（部署脚本的中间态与回滚完整性）。
6. P2 全部（其中 P2-10 / P2-12 的残留文件清理成本最低，可顺手做）。

---

## 父 agent 独立复核（root 只读实测，2026-12-12）

| 条目 | 复核方式 | 结论 |
|---|---|---|
| P1-7 CI 路径 | `grep -n build_clean .gitea/workflows/ci.yml` → `:38 run: python3 fpk/build_clean.py --check`；镜像仓库根 `ls -d fpk` → `No such file or directory` | **成立** |
| P1-9 manifest 版本 | 镜像 `manifest:2 version = 2.32.2`；源码 `fpk/manifest:2 version = 2.32.3` | **成立** |
| P1-11 restart 吞返回值 | `cmd/main:119` `restart) stop_process; start_process ;;` | **成立** |
| P1-12 回调吞失败 | `cmd/install_callback:43`、`cmd/upgrade_callback:7`、`cmd/config_callback:5`、`cmd/upgrade_init:5`、`cmd/uninstall_init:5` 均为 `>/dev/null 2>&1 || true` | **成立** |
| P1-1 / P1-3 无 sqlite3 | 2026-12-12 04:11 实际部署日志实证：脚本打印「无 sqlite3」，数据库备份退回 `cp -a subhub.db*`，在途任务排空被跳过 | **成立**（环境事实由静态推断升级为实测） |
| P2-10 临时脚本残留 | `ls -l /vol3/1000/code/movies/.xl_run_*.py` → `---------- 1 root root 2500 Dec 2 23:24 .xl_run_20261202-232414.py` | **成立** |
| P2-12 部署通道残留 | `ls /vol3/1000/code/movies/subhub.fpk.*.bak | wc -l` → **91**；`.deploy_run.sh` = `-rwxr-xr-x root root 1018 Dec 9 12:30` | **成立** |
| **P1-10 需更正** | root 只读：`grep -nE '^(STRM_ROOT\|MIGRATE_PY)=' /vol1/@appdata/subhub/.env` → 只有 `12:STRM_ROOT=/vol2/@team/Downloads/strm/123`，**无 `MIGRATE_PY`**；`/proc/<pid>/environ` 同样无；APPDEST 下 `tools/migrate.py` 与 `migrate.py` 均不存在 | 报告中「当前 live 之所以可用，只能是 `.env` 里指向工作区 `/vol3/1000/code/movies/migrate.py`」**不成立**。live `MIGRATE_PY` 为空 → `core/state.py:103` 得 `""` → `app/services/reap.py:12` `os.path.exists("")` 为 False → **`/api/reap/*` 全部返回 `migrate.py not found`，root 通道在 live 当前完全不可用**（热缓存清理 / strm 维护 / spool 搬运 / pathfix 全部静默失效，前端只看到 `ok:false`）。结论应改为：产物与 live 均缺 `migrate.py`，且 live 未配置 `MIGRATE_PY` → 功能当前缺失且无任何告警。修法不变（纳入产物或安装期显式校验），并建议把该错误升级为启动期自检 + 前端可见告警 |

补充交叉结论：R4-B 的 B4-P0-2（`cd2:` payload 零校验）与 B4-P0-3（`cmd_spool_copy` 0777/0666 + 跟随 symlink）在 live 上同样因 `MIGRATE_PY` 缺失而**当前不可触发**，属潜伏项；一旦有人补上 `MIGRATE_PY`（部署时加环境变量或写 `.env`）即刻可利用。

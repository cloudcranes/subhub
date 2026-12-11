# R4-B 安全面审查（鉴权 / 路径穿越 / SSRF / 凭据 / 信息泄露）

- 审查对象：`/vol3/1000/code/movies/fpk`（源码树，非 git）、`/vol3/1000/code/movies/deploy_subhub.sh`、镜像仓库 `/tmp/subhub-github-1796741758`（含 `tools/migrate.py`）
- 基线：R3 修复区间 `8ba1cb5..8fbefbf`，live 已上线 2.32.3
- 性质：只读审查，未改源码/配置/live，未构建未部署
- 证据等级：`[已核实]`=父 agent 逐行读码确认；`[实测]`=父 agent 用 root 只读命令在 live 上取到实值；`[静态推断]`=未构造环境验证
- 结论：**P0 × 4、P1 × 6、P2 × 11**。核心判断：R3 的三项 P0 修复各留一个绕过口，可串成「fnOS 网关账号 → root 任意文件写 + 全量网盘凭据导出」链

---

## P0

### B4-P0-1　unix socket 网关路径全量免鉴权（R3-P0-2 的绕过口）

- 位置：`app/app.py:104-107`（`_is_local_addr`：`if not client_address: return True` / `isinstance(str): return True`）→ `app/app.py:183-184`（`_req_authed`：`if _is_local_addr(client_address): return True`）；`app/app.py:710-714`（`_UnixHTTPServer.is_unix = True`，`UnixStreamServer` 的 `client_address` 为空串）
- 触发条件：经 fnOS `trim_http_cgi` 网关访问 `/app/subhub/*`，请求落到 `APPDEST/app.sock`，`client_address` 为空串 → `_is_local_addr` 判真 → `_req_authed` 直接放行
- 关键点：R3 新增的 `_is_unix_conn` + `_token_disclosure_allowed`（`app/app.py:283-314`）**只在 `app/app.py:651-654` 的 `GET /api/access_token` 一条路径上被调用**；其余全部 `/api/*`（写库、改配置、root 执行）仍走 `_req_authed` 无条件放行。`app/app.py:650` 的注释本身就写明「网关（unix socket）路径默认拒绝：非管理员 fnOS 账号也能经网关进来」，但该判断没有推广到鉴权主路径
- 后果：`SUBHUB_REQUIRE_AUTH=1` 对网关路径实际失效 → 无需令牌即可 `POST /api/settings`、`POST /api/reap/preview`、读全部订阅与任务数据。它是 B4-P0-2/3/4 的共同前置
- 证据：代码路径 `[已核实]`；live `app.sock` 权限 `[实测]` `srw-rw---- root root`（仅 root 可直连，故利用必须经 root 属主的网关转发）；**网关是否对非管理员 fnOS 账号开放 `/app/subhub/*` 属 `[静态推断]`（本环境无法验证 fnOS 转发策略）**
- 建议：把 unix 通道改为「一律要求有效令牌」——`_req_authed` 与 `_mgmt_allowed` 前置否决项为 `_is_unix_conn(handler)`，令牌来源仍认 Cookie/Header（浏览器登录后经网关仍可用）；`app.sock` 收到 `0600`

### B4-P0-2　`cd2:` root 通道 payload 零校验（R3-P0-3 的绕过口）

- 位置：`app/api/reap.py:111` `_ALLOWED_ROOT_PREFIXES = ("deploy:", "cd2:", "strm-orphans:")`；`:216` `return low.startswith(...)` —— `cd2:` 只做前缀匹配，**JSON payload 完全不校验**（R3-P0-3 只加固了 `deploy:`，见 `:126-190` `_deploy_path_allowed`）
- 入口：`POST /api/reap/preview`（`:282-306`）**不需要 `confirm`**（只有 apply `:312` 要）；`_reap_argv_ok`（`:230-240`）只校验数值参数；`tools/migrate.py:1899-1902` `cd2:` → `cmd_cd2(args)`，**无 `--apply` 判断**
- `cmd_cd2`（`migrate.py:1434-1536`，以 **root** 执行）docstring 只声明 `mounts|cloudapis|list|space|share|copy|tasks|detail|url|rename|delete|move`，实际另有三个未声明 op：
  - `exportcfg`（`:1459-1471`）：tar `/vol1/@appshare/CloudDrive/Waytech` 下 `cloudapidata.json cloudapidata_local.json clouddriveconf.json systemsettings.json api_tokens.json config.toml machineid.txt device_token.txt` → `dst = op.get("out") or "/tmp/cd2_config.tar.gz"`（**无路径校验**）+ `os.chmod(dst, 0o644)` 世界可读
  - `dbexport`（`:1482-1494`）：`sqlite3` `con.backup()` 整份 `clouddrive_data.sqlite` → `op.get("out")`（无校验）+ `chmod 0644`
  - `lsconfig`（`:1472-1481`）：`os.scandir` 列 CD2 配置目录
- 数据外带/破坏原语：`list`（`:1499`）列任意云盘目录；`url`（`:1523`）`cd2.get_download_url(path, preview)` **返回任意云盘文件下载直链**，经 stdout → `/api/reap/result` 回给调用方（无需二次读文件）；`delete`（`:1528`）/`move`（`:1530`）/`rename`（`:1526`）/`copy`（`:1513`）/`share`（`:1511`）任意破坏或搬运
- 触发条件：一条 `POST /api/reap/preview {"root":"cd2:{\"op\":\"exportcfg\",\"out\":\"/tmp/x.tgz\"}"}`（无需 `confirm`、无需 `--apply`）
- 后果：root 身份向任意路径写文件（可覆盖 `.env`、`/etc/...`），并把 CD2 全部网盘凭据以 0644 导出到任意可读位置
- 证据：`[已核实]`（`_root_allowed` 分支、preview 无 confirm、`main()` 无 `--apply` 判断、三个 op 实现均逐行读过）；**live 当前不可触发 `[实测]`**：live `.env` 无 `MIGRATE_PY`、进程 environ 也无（`core/state.py:103` → `""`），`services/reap.py:12` `os.path.exists("")` 为 False → 整个 `/api/reap/*` 通道在 live 返回 `migrate.py not found`，APPDEST 下也无 `tools/migrate.py`/`migrate.py`。属**潜伏项**：一旦有人设置 `MIGRATE_PY`（部署时加环境变量或写 `.env`）即刻可利用
- 建议：① `cd2:` 增加与 `_deploy_path_allowed` 同构的 payload 白名单（op 枚举 + `out`/`path` 走 `_under` 校验），或直接把 `cd2:` 移出 `_ALLOWED_ROOT_PREFIXES`；② `exportcfg`/`dbexport` 的 `out` 强制固定目录 + `0600`；③ 写类 op（`delete`/`rename`/`move`/`share`/`copy`/`exportcfg`/`dbexport`）必须 `--apply`；④ `preview` 对任何有副作用的 root 一律要求 `confirm=true`

### B4-P0-3　`cmd_spool_copy` 以 root 创建 0777/0666 并跟随符号链接

- 位置：`tools/migrate.py:1654-1730`
- 触发条件：`POST /api/reap/apply {"confirm":true,"root":"deploy:spool:<src>:/tmp/<dst>"}`（`/tmp` 在 `app/api/reap.py:140-151` 的 `spool_roots` 与 `migrate.py:937-957` 的 `allow_roots` 内，且世界可写）
- 逐行确认：`os.makedirs(dst)` + `os.chmod(dst, 0o777)`（`:1680-1683`）；单文件 `shutil.copy2(src, tgt)` + `os.chmod(tgt, 0o666)`（`:1689-1690`）；目录分支 `os.chmod(out_dir, 0o777)`（`:1700-1703`）；逐文件 `shutil.copy2(sp, tp)` + `os.chmod(tp, 0o666)`（`:1717-1718`）。**全程无 `os.path.islink(tp)` 检查、无 `O_NOFOLLOW`**
- 后果：本地非特权用户先在 `/tmp/<dst>/<basename>` 预置 symlink 指向 `/etc/shadow` 或 `.env`，root 进程 `copy2` 跟随 symlink 以写模式打开 → 截断覆写任意 root 文件（本地提权）；0777/0666 本身是权限残留
- 证据：chmod 目标值与 copy 调用 `[已核实]`；symlink 竞争时序 `[静态推断]`（未构造实测）；live 触发面同 B4-P0-2 受 `MIGRATE_PY` 缺失阻断 `[实测]`
- 建议：写入改 `os.open(tp, os.O_WRONLY|os.O_CREAT|os.O_TRUNC|os.O_NOFOLLOW, 0o600)` 或写前 `islink` 即跳过；目录 `0755`、文件 `0644`；`/tmp` 移出 `allow_roots`

### B4-P0-4　`STRM_ROOT` / `MIGRATE_PY` 不在 `_ENV_CHECKS` → 可写配置击穿 R3-P0-3 双层路径白名单

- 位置：`app/api/settings.py:196-204`（`_ENV_ABS_PATHS`/`_ENV_REL_PATHS`）、`:490-511`（POST 写入循环）、`:179`（`_RESTART_REQUIRED_KEYS` 含两者）、`:569`（`PROTECT` 只作用于 `/api/settings/delete`，不阻止改值）
- 触发条件：`POST /api/settings {"STRM_ROOT": "/etc"}` —— 写入循环只做类型/长度/`_ENV_RANGES`/两个开关枚举/`_env_check_error`，`STRM_ROOT` 与 `MIGRATE_PY` 均不在 `_ENV_ABS_PATHS` → 不触发 `_chk_abs_path` 的「必须 `/` 开头、禁 `..`、禁空白控制字符」
- 后果：R3-P0-3 依赖「API 侧 `_deploy_path_allowed` + migrate 侧 `_guard_deploy_path` 双层白名单」，但**两层共用同一个可写配置**。改完后 `deploy:spool:<src>:/etc/<x>` 两层都通过 → root 任意写；`deploy:spool-ls:/etc` 列任意目录；`deploy:pathfix:`（`migrate.py:1756-1789`）对任意目录递归 chmod。`MIGRATE_PY` 决定 `app/services/reap.py:15` 的 `python3 <路径>` 执行目标 = 任意 root 代码执行
- 证据：`_ENV_CHECKS` 组装与两层白名单 `[已核实]`；live `STRM_ROOT=/vol2/@team/Downloads/strm/123` 在 `config.ENV` 中 → **可经 API 改写且热生效** `[实测]`；**`MIGRATE_PY` 半边在 live 不成立** `[实测]`：live `.env` 无该键 → 不在 `config.ENV` → `POST /api/settings` 的 `if k not in config.ENV: continue` 直接忽略，且 `core/state.py:103` 在 import 期固化，需改 `.env` + 重启才生效
- 建议：两者加入 `_ENV_ABS_PATHS`；并提升为「仅本机可改」或硬编码白名单（`MIGRATE_PY` 只允许指向 `tools/migrate.py` 的固定路径）

---

## P1

### B4-P1-1　`GET /api/settings/access_token` 本机明文下发令牌

- 位置：`app/api/settings.py:371-381`（回传**完整明文** `"token": tok`，同时还算一份 `masked`）＋ `app/app.py:651-654`（`GET /api/access_token` 同样明文）；闸门 `app/app.py:295-314` `_token_disclosure_allowed`，默认 `SUBHUB_TOKEN_DISCLOSURE=loopback`（live 未设该键 `[实测]` → 默认生效），unix 网关被拒
- 触发条件：任意能连 `127.0.0.1:8788` 的本机进程。live `.env`/`.db`/`.log` 均为 0600/0700 `[实测]`，本机其他用户读不到文件 → **HTTP 取令牌是本机低权限用户拿到 subhub 服务权限的实际路径**；盲 SSRF（B4-P2-3）亦可达
- 后果：取令牌后即可从局域网通过 `SUBHUB_REQUIRE_AUTH=1`；叠加 B4-P0-1 等价完全无鉴权
- 证据：`[已核实]`
- 建议：默认只回 `masked`；需要明文时要求请求体二次提供当前令牌（与 `POST /api/settings/access_token/reset` 的 `provided == cur` 一致）

### B4-P1-2　`POST /api/settings` 缺 `***` 兜底 → 全量回写覆盖全部凭据

- 位置：`app/api/settings.py:490-511`（`for k,v in body.items(): if k not in config.ENV: continue` → 校验 → `changed[str(k)] = sv`，**无「值等于 `***` 则跳过」判断**）＋ `:470-485`（GET 侧 `sens = ("TOKEN","PASS","KEY","SECRET","COOKIE","WEBHOOK")` + `_SENSITIVE_URL_KEYS = {"NOTIFY_PUSH_URL","NOTIFY_FEISHU_WEBHOOK"}` 命中即 `safe[k] = "***"`）
- 触发条件：任何非官方客户端/脚本做「GET → 改几个字段 → POST 全量回写」
- 后果：全部敏感键（`CD2_TOKEN`、`NOTIFY_FEISHU_WEBHOOK`、`*_SSH_KEY` 等）被写成字面量 `***`；`.env` 回滚（`_prev_env`/`_prev_os`/`_prev_text`）只在**失败**时触发，成功写入不回滚。官方 UI 已规避（`app/static/js/pages/settings.js:85` `masked = raw === '***'`、`:158` `if (orig === '***')`），服务端无兜底
- 证据：`[已核实]`（父 agent 逐行确认写入循环无该判断）
- 建议：服务端对 `str(v).strip() == "***"` 的键直接 `continue`

### B4-P1-3　`notify._redact` 未覆盖 `NOTIFY_FEISHU_WEBHOOK`

- 位置：`app/services/notify.py:21-38`（只替换 `NOTIFY_TG_TOKEN` 全文、`bot\d+:[A-Za-z0-9_\-]+`、`NOTIFY_PUSH_URL` 末段≥8 字符）＋ `:141-199`（`_post_json(fw, ...)`）
- 后果：飞书 webhook URL 自带鉴权 token，落入 `app.log`（live `app.log` 为 0600 root `[实测]`，故实际泄露面限于 root 与能读该文件的账号）
- 证据：`_redact` 覆盖范围 `[已核实]`；日志中是否已出现 webhook 文本 `[静态推断]`
- 建议：把 `NOTIFY_FEISHU_WEBHOOK` 加入 `_redact`，并加通用规则替换 `https://open.feishu.cn/open-apis/bot/v2/hook/[A-Za-z0-9\-]+`

### B4-P1-4　源码树 `app/app.log` / `subhub.db` 权限宽松（live 不成立）

- 位置：`app/core/log.py:224-231`（`open(path,"a")` 后**仅在文件新建时** `os.chmod(path, 0o600)`）
- 实测对比：源码树 `/vol3/1000/code/movies/fpk/app/app.log` 为 `0755`、`subhub.db` `0755`；**live `/vol1/@appdata/subhub/` 下 `app.log`=`-rw------- root root`、`.env`=`-rw------- subhub subhub`、`subhub.db`=`-rwx------ subhub subhub`、目录 `drwxrwx---+`、`subhub-backup`=`drwx------ root root` —— 全部已收紧 `[实测]`**
- 后果：仅影响开发树副本（本机可读 `/vol3/1000/code` 者）；live 无暴露
- 证据：`[实测]`（父 agent root 只读 `ls -l`）
- 建议：`core/log.py` 每次打开后无条件 `chmod 0600`（或进程启动 `os.umask(0o077)`）；源码树副本同步收紧

### B4-P1-5　源码树仍存明文凭据文件（R3-P0-1 只清了 APPDEST）

- 实测 `/vol3/1000/code/movies/fpk/app/` 顶层：`app/.env`(0600)、`app/.pan123_token.json`、`app/.pan123_device.json`、`app/access_token.txt`(33B)、`app/aliyun_token.json`、`app/jiaofu_cookies.json`、`app/jiaofu_cookies.json.login.json`、`app/pan123_token.json`
- 后果：`build_clean.py:53-95` 已覆盖这些模式故**未打包**（R3 二次上线产物 143 项校验 OK），风险限于本机文件读取；`access_token.txt` 若与 live 同值则 live 轮换失效
- 证据：文件存在 `[已核实]`；与 live 令牌是否同值 `[静态推断]`（未比对）
- 建议：删除源码树内全部凭据文件，只留 `app/.env.example`；`build_clean.py` 增加「检测到凭据文件即构建失败」的断言

### B4-P1-6　`build_clean.py` 的 `*.login.json` 只在禁用清单不在排除清单

- 位置：`build_clean.py:53-95`（`EXCLUDE_FILE_PATTERNS` 缺 `*.login.json`、`.env.*`、`*.crt`/`*.cer`）＋ `:99-128`（`FORBIDDEN_IN_ARTIFACT` 含 `*login.json`）＋ `:208-238` `check()`
- 后果：`select_files` 会纳入 `app/jiaofu_cookies.json.login.json`（实测存在），随后 `verify_artifact` 命中禁用清单使构建 fail-closed 中止。安全上「宁停勿漏」，但会卡发布，反向风险是维护者注释断言
- 证据：`[已核实]`
- 建议：排除清单补 `*.login.json`、`.env.*`（留 `.env.example`）、`*.crt`、`*.cer`，使排除与禁用清单对齐

---

## P2

| 编号 | 位置 | 触发条件 / 后果 | 证据 |
|---|---|---|---|
| B4-P2-1 | `app/app.py:203` `return bool(provided) and provided == token` | 非常量时间比较；`POST /__auth` 有 `_auth_fail_blocked` 限速（`:618-648`）但 API 直连不经该限速。（与已暂缓 B-P2-6「失败计数」是不同条目） | `[已核实]` |
| B4-P2-2 | `app/app.py:98-118` vs `:275-280` | `_is_local_addr` 与 `_is_local_effective` 语义不一致：TCP 空 ip 时后者判不可信、前者判可信（R3 B-3 只改了 `:112-115` 的空 ip 分支，`_req_authed` 仍用 `_is_local_addr`）——B4-P0-1 的同源根因 | `[已核实]` |
| B4-P2-3 | `app/api/settings.py:239-245` + `app/services/notify.py:96-122` | `_chk_http_url` 仅校验协议前缀，`urlopen` 无主机/内网/元数据校验、无重定向限制 → 盲 SSRF。属已暂缓 **B-P2-2** 的实例，此处仅交叉引用，新增价值是与 B4-P1-1 的组合路径 | `[已核实]` |
| B4-P2-4 | `deploy_subhub.sh:116-121` `EXC=(...)` | rsync exclude 缺 `.env.*`（除 `.env.example`）、`*.pem`/`*.key`/`id_rsa*`、`*.bak`、`*.crt`；规则缺口，非现存泄露 | `[已核实]` |
| B4-P2-5 | `deploy_subhub.sh:31-52,113` | `mkdir -p "$BACKUP"` 未显式 chmod；`app.old/` 的 rsync 未带 `EXC`；3 份备份长期留存旧令牌，与 R3-P0-1 轮换目标冲突。**live 实测备份根目录已为 `drwx------ root root`，本次不构成暴露** | 脚本 `[已核实]`；live 权限 `[实测]` |
| B4-P2-6 | `app/api/downloads.py:136` | 后台 `_work()` 的 500 分支 `code, payload = 500, {"ok": False, "error": str(e)}` 未走 `safe_err`（`:280` 才用），异常类型名与内部路径原样回客户端 | `[已核实]` |
| B4-P2-7 | `app/api/reap.py:49` | `_spawn_reap_job` 异常原文 `{"ok": False, "error": str(e), "out": ""}` 进 `_RESULTS`，可经 `/api/reap/result` 读出；与 B4-P0-4 组合可作路径探测回显 | `[已核实]` |
| B4-P2-8 | `app/api/settings.py:665` | `POST /api/app/restart` 失败回**未截断** `str(e)`；相邻 `:550/618/641/732/746/776` 已做 `[:120]` | `[已核实]` |
| B4-P2-9 | `migrate.py:1756-1789` `cmd_pathfix` | `os.chmod(base, 0o755)` / `os.chmod(join(base,f), 0o644)` 跟随 symlink，可把任意文件改成世界可读；范围受 `_guard_under_strm` 限制，但 `STRM_ROOT` 可改（B4-P0-4）后扩大 | `[静态推断]` |
| B4-P2-10 | `app/api/settings.py:371-381` 与 `app/app.py:651-654` | 两条令牌下发路径闸门实现不同（前者委托 `app._token_disclosure_allowed`，后者直接调用），修一处易漏另一处 | `[已核实]` |
| B4-P2-11 | `build_clean.py:246-261` | `_copy_selected` 用 `copy2` 保留源权限，staging 无收紧；`verify_artifact` 只查文件名模式不查权限位 | `[已核实]` |

---

## 父 agent 独立复核（live 实测，修正/推翻子代理结论）

用 root 只读命令（`sshpass -e ssh root@127.0.0.1`，仅 `grep`/`ls`/`/proc` 读取，未改任何文件）取到以下实值：

| 项 | live 实值 | 对结论的影响 |
|---|---|---|
| `STRM_ROOT` | `/vol2/@team/Downloads/strm/123`（`.env:12`） | 在 `config.ENV` → B4-P0-4 的 STRM_ROOT 半边**可经 API 改写且热生效**，成立 |
| `MIGRATE_PY` | `.env` 无该键；进程 environ 无 | `core/state.py:103` → `""` → `services/reap.py:12` `os.path.exists("")` False → **live 上 `/api/reap/*` 全部返回 `migrate.py not found`**，B4-P0-2/B4-P0-3 当前**不可触发**（潜伏项）；且不在 `config.ENV` → 无法经 `POST /api/settings` 注入，B4-P0-4 的 MIGRATE_PY 半边**不成立** |
| APPDEST migrate.py | `tools/migrate.py` 与 `migrate.py` 均不存在 | 与上一条一致：reap 通道在 live 未装配 |
| `SUBHUB_REQUIRE_AUTH` | `1`（`.env:49`） | R3-P0-2 生效；但对 unix 网关路径无效（B4-P0-1） |
| `SUBHUB_TRUST_LAN_WRITES` | `0`（`.env:55`） | LAN 免令牌写已关 |
| `SUBHUB_BIND` | `0.0.0.0`（`.env:53`） | 监听全网，鉴权是唯一边界 |
| `SUBHUB_TOKEN_DISCLOSURE` | 未设 | 默认 `loopback` 生效（B4-P1-1 成立） |
| `SUBHUB_ALLOW_PY` / `SUBHUB_TRUSTED_PROXIES` | 未设 | `cmd_py` 关闭；XFF 不采信 |
| 权限 | `app.log` `-rw------- root root`；`.env` `-rw------- subhub subhub`；`subhub.db` `-rwx------ subhub subhub`；`@appdata/subhub` `drwxrwx---+`；`subhub-backup` `drwx------ root root`；`APPDEST/app.sock` `srw-rw---- root root` | **推翻 B4-P1-4 与 B4-P2-5 的 live 影响**（那两条报的是源码树副本权限）；B4-P0-1 的利用必须经 root 属主网关转发 |

---

## 已确认无问题（子代理逐项核对，父 agent 抽验）

- **`app/app.py:511-540` `_file()` 静态资源边界**：`unquote` 后再判 `..` 段、拒绝对路径与 NUL、`realpath` 收口到 `STATIC`；`/static/*` 虽免鉴权（`:670-671` 在 `:672` 之前）但只暴露 `app/static/`。无穿越、无源码泄露
- **`app/app.py:399-403` `_is_mgmt_path`**：`path == pfx or startswith(pfx + "/")`，无 `/a/bX` 前缀混淆
- **`app/app.py:392` `_READONLY_POST_PATHS = frozenset()`**：Phase4 收紧后为空；`/api/sub/backfill` 已改 POST（`app/api/overview.py:78-80`），GET 无副作用
- **`app/app.py:211-245` XFF 信任（B-P2-11）**：已删 `*` 通配，仅显式登记的可信 peer 才采信 XFF 首段
- **`app/app.py:317-345` `_LAN_WRITE_PATHS` / `_is_trusted_lan_write`**：5 条精确路径 + `^/api/pan/subscriptions/\d+/run$`，需 `SUBHUB_TRUST_LAN_WRITES=1`（live 为 0）+ 来源私有 IP
- **`app/app.py:674-677` / `:691-704`**：404 只回 `{"error":"no route"}`（B-P2-13）；500 兜底只回 `internal server error` + `reqid`，traceback 只进日志
- **`app/api/runtime.py:150-187` `/api/health`·`/api/runtime`**：只回 `{ok, db, uptime}` / `{ok, ts, counts, jobs_sig, running, progress}`，无路径、无凭据
- **`app/api/overview.py:64-77`**：仅计数与 `db.list_jobs(5)`，均需令牌
- **`app/api/library.py:13` `_RE_MANIFEST`**（`^/api/library/manifests/([A-Za-z0-9_\-]+)$`）＋ `:256-266` `_csv_safe`（防 CSV 公式注入）＋ `:266-300` `_write_ai_csv`（含 B-P2-7 DATA_DIR 白名单回退）
- **`app/api/feiniu.py:100`**（B-P2-3 已去绝对路径回显）＋ **`:130-137` `GET /api/feiniu/poster`**：`realpath(IMG_DIR())` + `realpath(join(root, p.lstrip("/")))` + `startswith(root + os.sep)` + `isfile` + 扩展名白名单，守卫完整
- **`app/api/downloads.py:73-96` `_under_allowed_roots`**：realpath + 前缀比对，根为 `xunlei_local.spool_root` 与 `SUBHUB_FASTLOCAL_ROOTS`（后者仅 `XUNLEI_LOCAL_DOWNLOAD_ENABLED=1` 生效）
- **`app/services/xunlei_local.py` spool/claim 权限**：`ensure_spool()` `0o1777`（B-P2-10 sticky）、`_claims_dir()` `0o700`、claim 文件 `O_CREAT|O_EXCL|O_WRONLY, 0o600`；`resolve_spool_path`（`:41-52`）realpath + 边界校验；`cleanup_task_files`（`:473-500`）/`cleanup_spool_ttl`（`:501-578`）先 `_under(p, spool_r)` 再删；`_all_files`（`:580-590`）`os.walk` 不跟随 symlink 且跳过 `_claims`。无 0666/0777 残留、无穿越、无 symlink 逃逸
- **`app/services/strm.py:46-99` `_strm_dir_for`**：`:61` 拒绝 `name` 为空/`.`/`..` 及任何 `..` 段；`:64` 同样拒绝 `cat` 的 `..` 段（B-P2-8）；`name` 已 strip 前后 `/`，`os.path.join` 不会被绝对路径覆盖
- **`app/services/aria2_vps.py:95-110` / `app/services/qbt_vps.py:126-146` SSH argv**：`--` 终止选项解析 + `_chk_user`（`app/api/settings.py:319-331`）＋ `_chk_host`（禁 `@`/`/`/`//`）；密码与脚本经 stdin 送入（`aria2_vps.py:155`、`qbt_vps.py:185/245/292-294`），不进 argv。B-1/R3 的 `*_SSH_USER` 注入面已闭环
- **`app/integrations/btnull.py:129-141,157-165` `_ip_unsafe`**：拆 `ipv4_mapped`，六类地址属性任一为真即不安全；`getaddrinfo` 全部返回地址逐一判定，异常按不安全处理。B-P2-9 修复完整
- **远端搜索结果 URL 不构成 SSRF**：`transfer_backends.py:424,733`、`integrations/pan.py:263,398` 取 `url`/`link` 后立即用 `SHARE_RE`/`_ALI_RE` 提取 id，不直接请求；`integrations/aliyun.py:120,127` 用 `share_id` 走固定 API 基址
- **`app/core/accesstoken.py`**：`secrets.token_hex(16)` 生成；`_write` 用 `os.open(tmp, O_WRONLY|O_CREAT|O_TRUNC, 0o600)` + `fsync` + `chmod 0600` + `os.replace`（D1-P2-8 原子写），退化路径也 0600；`reset()` 在 `.env` 锁定 `SUBHUB_TOKEN` 时拒绝
- **`migrate.py:928-934` `_guard_under_strm`**：`real == root or startswith(root + os.sep)`，无前缀混淆。**`cmd_strm_orphans`（`:1075-1136`）**：`only` 与 `os.listdir(STRM)` 做精确相等匹配，无穿越；`--apply` 只 `shutil.move` 到 `STRM/_orphans/<ts>/<cat>`，不删除。**`cmd_py`（`:1792-1816`）** 由 `SUBHUB_ALLOW_PY` 默认关闭守住
- **前端 XSS**：`api.js:83-88` `esc`（`& < > " '`）+ `attr`；`subs.js:258-269` `attrJS`；`reap.js:13` `reapOut` 用 `textContent`、`:14-31` 全 `esc()`；`media.js:50-51` 飞牛 chip 走 `dataset`；`organize.js:63-79,163-170` 全 `esc`/`attr`/`attrJS`；`api.js:150-162` `jobsTable` 全 `esc` + `Number(j.id)`；`tasks.js:228-247` 全 `esc`；`search.js:508-532` `discDetailHTML` 全 `esc`/`attr`；`subs.js:293` `subMenu` 的 `it[0]`/`it[1]` 均为代码常量或 attrJS 包裹值。未发现 DOM XSS 入口，未发现 `eval`/`new Function`
- **日志/数据库 HTTP 可达性**：全仓只有 `_file("index.html")` 与 `/static/*` 两处文件服务，无读日志或读库的 HTTP 端点

---

## 建议修复顺序

1. **B4-P0-1**（unix 网关鉴权）——另三项 P0 的共同前置，修好后利用门槛从「任意 fnOS 网关账号」升为「令牌持有者」
2. **B4-P0-2**（`cd2:` payload 白名单 + `preview` 需 confirm + 写类 op 需 `--apply`）
3. **B4-P0-3**（`O_NOFOLLOW` + 去 0777/0666）与 **B4-P0-4**（`STRM_ROOT`/`MIGRATE_PY` 纳入 `_ENV_CHECKS`）
4. **B4-P1-1 / B4-P1-2 / B4-P1-3** 可与上一批并行
5. 其余按 B4-P1-6 → B4-P1-5 → P2 收尾

> 全部条目为只读审查产出，未修改任何源码、配置或 live 环境。

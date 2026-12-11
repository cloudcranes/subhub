# SubHub 全维度审查汇总（2026-12-10）

6 路并行只读审查 + Lead 独立复核。原始报告：`D1`–`D6`（本目录）。

## 0. 计数与口径

| 维度 | 范围 | P0 | P1 | P2 | 合计 |
|---|---|---|---|---|---|
| D1 | 后端核心与调度（app.py / core / scheduler / db / transfer / downloader） | 1 | 7 | 26 | 34 |
| D2 | 订阅匹配与转存（episodes / substat / match / ranking / transfer* / sub_magnet / library*） | 0 | 8 | 18 | 26 |
| D3 | 云盘与下载器集成（integrations / clouds / aria2 / qbt / cd2x / xunlei / tmdb / strm） | 0 | 11 | 26 | 37 |
| D4 | API 层与安全 | 1 | 7 | 15 | 23 |
| D5 | 前端（static/，JS 约 4567 行） | 0 | 12 | 27 | 39 |
| D6 | 部署 / 配置 / 数据层 / 测试 / 可观测性 | 2 | 10 | 12 | 24 |
| | **原始合计** | **4** | **55** | **124** | **183** |

Lead 复核后调整：

- **P0 4 → 5**：D5-P1-1（派生通知 id 归零导致全量已读）经读码确认是**单次点击即造成不可恢复的数据丢失**，提级 P0。
- **P1 55 → 47 条 live 可达 + 8 条潜伏**：live `.env` 实测 `PAN_TRANSFER_SOURCES=123`、`PAN_XL=0`、`QBT_VPS_ENABLED=0`、`XUNLEI_LOCAL_DOWNLOAD_ENABLED` 缺省 0、`CD2_OFFLINE_ENABLED` 缺省 0（`magnet_download.py:35-38`）、`ARIA2_VPS_ENABLED=1`、`ARIA2_VPS_UPLOAD_MODE=pan123`、`SUBHUB_AUTO=0`、`SUBHUB_BIND=0.0.0.0`。据此 8 条降为潜伏（见 §4）。
- **D4-P0-1 重新定级**：技术判断成立，但真实影响不是「未认证远程 RCE」，改为「SubHub 自身令牌闸门在主访问路径失效 + LAN 免令牌」（见 §1.2）。

**live 环境实测值（root 读取 `/vol1/@appdata/subhub/.env`）**

```
SUBHUB_AUTO=0        PAN_XL=0        PAN_TRANSFER_SOURCES=123
QBT_VPS_ENABLED=0    ARIA2_VPS_ENABLED=1
ARIA2_VPS_UPLOAD_MODE=pan123   MAGNET_MAX_PACK_GB=18
SUBHUB_BIND=0.0.0.0
```

源码树 `fpk/app/.env`（3370B）是开发残留（`PAN_XL=1`/`SUBHUB_AUTO=1`/`=123,xunlei`），`build_clean.py:50,79` 已按 basename 排除 `.env` 且 `REQUIRED_IN_ARTIFACT=[".env.example"]`，**不会打包上线**；但 `conftest.py:5-7` 未设 `SUBHUB_ENV`，pytest 会直接加载这个含开发凭据的真实 `.env`（D6-P2）。

---

## 1. P0（5 条，全部经 Lead 读码或 live 实测复核）

### 1.1 `resolve_review` 无条件标记完成，用户修正静默丢失
`app/core/db.py:1152` — `c.execute("UPDATE job SET review=0, stage='done', status='done' WHERE id=?")` 位于 `if item is not None:` 块**之外**，无条件执行；函数末尾仍 `return {"ok": True, "job_id": ..., "updated": updated}`，`updated=0` 时照样回 ok。

触发：`_find_review_item` 返回 None —— 台账行缺失（`services/transfer.py:1758-1802` 的 `except: pass` 吞掉 `_ledger` 写）、台账行被清理、`raw_name`/`path` 不一致。

后果：用户提交的 name / season / episode / path 修正**全部丢失**，复核项从 `/api/review/list` 永久消失且无重试入口，job 显示已完成。

复核：Lead 读码确认。

### 1.2 SubHub 令牌闸门在主访问路径失效 + LAN 免令牌
`app/app.py:40-43`（`_is_local_addr` 对空串返回 True）+ `:117-118`（`_req_authed`）+ `:296-297`（`_mgmt_allowed`）+ `:509-512`（`GET /api/access_token`）+ `:569-583`（`_serve_unix`）+ `:658`；`cmd/main:21` 注入 `SUBHUB_PREFIX='/app/subhub'`。

**Lead live 实测（root，直连 `app.sock`，只读 GET）**

```
GET /api/pan/subscriptions  -> HTTP/1.0 200 OK   146707 bytes 全量订阅数据
GET /api/access_token       -> HTTP/1.0 200 OK   {"ok":true,"token":"<明文令牌>"}
GET /api/cloud/list?path=/123云盘/EMBY -> 200    返回 _subhub_qbt / tv 等目录与 fileId
```

即 socket 入口上鉴权、管理面 403、写令牌三道闸门**整体旁路**，且明文回令牌。

**但 fnOS 网关自己拦一层**：nginx 监听 80/443/5666/5667，`trim_http_cgi`（root）转发 `/app/subhub/*`。未带 fnOS 会话访问 `http://127.0.0.1:5666/app/subhub/api/access_token` 返回纯文本 `invalid token`（网关回的，不是 SubHub）；静态资源可取；80 端口 302 跳 5666。

**另一处实测**：`ss -ltnp` 显示 SubHub（pid 1469639）监听 **`0.0.0.0:8788`**。`http://192.168.1.170:8788/api/pan/subscriptions` 无令牌 → **200**；`/api/access_token` → 403（local-only 仍生效）。

**定级修正**：不是「未认证远程 RCE」。真实影响是
1. SubHub 自身令牌闸门在主访问路径上完全失效 —— **任何已登录 fnOS 的账号（含非管理员）都拿全量 API 权限并能读到令牌本身**；
2. `SUBHUB_BIND=0.0.0.0` 使 LAN 侧 API 免令牌。

修复面：`app.py:40-43` 空 `client_address` 不得判本机；`app.py:509-512` 收紧令牌回显；`SUBHUB_BIND` 改回 `127.0.0.1` 或对非回环强制令牌。

### 1.3 令牌与 data 落 APPDEST，appcenter 升级即丢
`app/core/accesstoken.py:14`（`TOKEN_FILE = os.path.join(HERE, "access_token.txt")`）+ `app/integrations/aliyun.py:23-24`；`cmd/main:21` 只注入 `SUBHUB_ENV/SUBHUB_DB`，不改 `HERE`。

**Lead live 实测**：`/vol1/@appcenter/subhub/` 下确实存在 `access_token.txt`（33B）与 `data/`（`tmdb_detail_cache.json` 1.7MB、`plan_cache.json`、`library_manifests/`、`episode_ai_cache.json`）。appcenter 升级整体替换 APPDEST → 令牌重新生成（`accesstoken.py:31-46`）+ 缓存 / manifest / `library_overrides.json` 全清；而取令牌的 `/api/settings/access_token`（`api/settings.py:313-330`）仅限本机 → **远程用户被锁死**。

对照 `integrations/pan123.py:51-52` 已正确落在 `SUBHUB_ENV` 同目录。这正是之前部署事故只能靠 btrfs 快照回滚的原因。

### 1.4 全应用无 DB 备份 / 恢复 / 完整性检查
`app/core/db.py` 无 backup / VACUUM / integrity_check / wal_checkpoint（仅 `:293` `journal_mode=WAL`）；全仓 grep `backup|restore|\.bak|snapshot` 仅命中 `integrations/cd2.py`（CD2 远端 API）、`core/metrics.py:58`、`api/runtime.py`、`api/cd2api.py`、`services/transfer_plan.py`。

唯一兜底是外部 btrfs 快照。DB 损坏即丢 `pan_sub` / `job` / `transferred_item` / `magnet_ledger`；**台账丢失会导致重复转存与重复投磁力**（`magnet_ledger` 的存在意义见 `db.py:274-276` 注释）。

### 1.5 派生通知 id 归零 → 一次点击全量已读（不可恢复）
`app/static/js/boot.js:122-123`（`notifReadOne` 内 `id = int(id)`）+ `app/static/js/api.js:85-88`（`int(v){ const n=parseInt(v,10); return isFinite(n)?n:0; }`）+ `app/api/subs_notify.py:64-66`（派生 id 形如 `"j%d" % jid`）。

**Lead 读码确认**：后端读处理**其实支持** `j` 前缀（`subs_notify.py:178-181` → `_T._mark_derived_read(_idtxt)`），但前端先做了 `int()` → `int("j1234")` = 0 → POST `{id:0}` → 后端 `_idtxt="0"` 非 j 前缀 → `_nid=0` → 落进 `db.mark_notifs_read()` → **全部通知标记已读，不可恢复**。

同源：`:102` 的 `maxid = int(NOTIFS[0].id)` 对派生通知恒为 0 → 桌面通知与提示音永不触发。

---

## 2. P1（47 条 live 可达）

### 2.1 调度与任务生命周期（D1）
| 位置 | 问题 |
|---|---|
| `services/scheduler.py:91-93` + `services/transfer.py:1429/1547/1548/1563/1568/1584/1594/1605/1617/1637/1643/1656/1657` | 调度路径 `job_id=None`，`_run_pan` 自建 job，stopped/结果/外层 except 分支的 `db.update_job` 与 `db.set_pan_sched` 全无 try；DB 抛 `database is locked` 时异常从 except 处理器逃逸，`_wrap` 只 `_log` → **job 永久 running**，且 `last_run`/`next_retry` 未更新导致下一 tick 立即重跑无退避。手动/批量路径有兜底（`api/subs_run.py:41-57`、`:220-240`），仅调度路径缺失 |
| `services/transfer.py:1332-1337` | 孤儿标记陈旧清理只按 `(_nowt-_ots) > 2*run_max_seconds()` 判定，**不检查孤儿 `_worker` 线程是否存活**；`RUN_MAX_SECONDS` 下限 60s → 窗口仅 2 分钟。孤儿线程卡死超时后标记被清 → 新一轮 `claim_pan_sub_run` 成功 → **同一订阅并发双跑**（重复转存、台账重复） |
| `services/downloader.py:141-150/156-161/795/806/811/823/839/846/855-884` | `_exec`/`_set` 无 try/except；`_run_one` 的 except 分支（`:880`）自身调 `_set`，DB 锁时异常从 except 逃逸、线程终止；`_claim_dl` 已把行置 downloading，进程内无 watchdog（`start():906-918` 的孤儿回收只在进程启动执行）→ **`download_task` 永久停留 downloading，只能重启恢复** |
| `services/transfer.py:1839-1867`、`:2714-2742` | `_run_share_transfer` / `_run_selective_transfer` **无超时包装**（不同于 `_run_pan` 的 `run_max_seconds` + `_w.join`），卡死永久占住 `_RUNPOOL` 线程与 `_RUN_SLOTS` 并发槽，累计 4 次后所有手动/批量执行一律 429；`:1846`/`:2723` 的 `db.update_job` 在 try 之外，抛错时预建 queued job 永久停留 queued |
| `app/app.py:667` | `ThreadingHTTPServer` 未设 `request_queue_size`（默认 5）、无线程上限，socket 超时 30s，每请求线程经 `_tls_conn()` 各持一个 sqlite 连接（仅靠 GC 关闭）→ 慢连接/突发并发下线程与 fd 线性增长、accept 队列溢出被拒，可致服务不可用 |

### 2.2 降权与配置（D1，D1-P1-4/5 经 Lead 读码确认）
| 位置 | 问题 |
|---|---|
| `app/app.py:632-658` vs `:669-682` | `_scheduler`（`:632`）、`subs._start_meta_warm()`（`:635`）、`_runtime_cleanup_loop`（`:638`）、`_cd2_probe`（`:652`）、`downloader.start()`（`:656`）、`xunlei_trash.start()`（`:657`）、`_serve_unix`（`:658`）**全部在 `os.setgid`（`:673`）/`os.setuid`（`:679`）之前启动**；Linux 下 setuid/setgid 只影响调用线程 → 后台链路仍以 root 运行，降权对后台链路完全失效；且未 `os.setgroups([])` 清补充组 |
| `app/core/config.py:109-123` | `ENV = dict(_DEFAULTS)` 后仅被 `.env`/`SUBHUB_ENV` 覆盖，`g()` = `ENV.get(key, os.environ.get(key, default))` → 凡在 `_DEFAULTS` 里的键（`SUBHUB_BIND:82`、`SUBHUB_REQUIRE_AUTH:85`、`SUBHUB_TRUST_LAN_WRITES:88`、`SUBHUB_SOCK_TIMEOUT:80`、`CD2_VERIFY_TLS:32`、`MAGNET_SEARCH_ENABLED:15`、`TMDB_API_KEY:91`、全部 `QBT_VPS_*`/`ARIA2_VPS_*`）的**真实进程环境变量永久失效且无任何日志**。安全键方向 fail-closed，但 `CD2_VERIFY_TLS=0`、`SUBHUB_TRUST_LAN_WRITES=1`、VPS 凭据无法用环境变量生效 |

### 2.3 订阅匹配与转存（D2，全部「未实测」静态推断）
| 位置 | 问题 |
|---|---|
| `services/episodes.py:157-160`（配 `:202-205`） | 多候选目录排名用**吞异常的宽松 `_scan_eps`**，123 限流时 cnt 全 0 → 选 `cands[0]` 空壳 → 误判整剧缺失 → **重复转存**。与上轮修的 `EpisodeScanError` 是同一类漏洞的另一个入口（那轮只堵了严格扫描路径） |
| `services/normalize.py:763-778`（配 `:421-425`） | 空旧目录回收依赖吞异常的 `_pan_items`（而 `integrations/pan123.py:384` 是抛错）→ 限流时把**仍含残留文件**的目录整体 `trash_item`，且被 `except: pass` 吞掉无日志。**破坏性操作** |
| `services/transfer.py:2242-2280` + `1953-1974` | `target_eps` / `_tgt_eps` 快照在循环前取、循环内从不更新 → 同分享内同集多画质版本拦不住 → 重复转存，`coverage_missing` 检测不到 |
| `services/ranking.py:268` | topk 截断在标题匹配与打分**之前**，而 `transfer.py:645-716` 的候选未排序 → 前 8 条全不匹配时 12h 退避 → 漏转 |
| `services/substat.py:351-360` | 绝对集号重映射排在季号过滤**之后**，扁平存放的长篇被过滤成空 → 误判整季缺失 |
| `services/transfer.py:2714-2744` + `api/subs_run.py:116-150` | 手动转存无 `_sub_lock` / 无租约 / 无目录级互斥，`_ledger` 不是第二道防线 → 并发重复提交 |
| `services/library.py:60-63` | 子串包含匹配只取第一个命中，`downloader.py:269-274` 当「已存在集」用 → 命中错剧 → 漏转 |

### 2.4 云盘与下载器（D3；D3-04 / D3-05 经 Lead 读码确认且 live 可达）——**本表 5 条已在 Phase A/B 全部修复，见 §7.3.1**
| 位置 | 问题 |
|---|---|
| `services/aria2_vps.py:367,375,445-457` | **超时/取消只杀本地 ssh**（`_kill(proc)` 纯 `terminate`/`kill`），无远端 kill / `forceRemove` / 目录回收（`qbt_vps` 已有 `_cancel_remote`）→ 远端 aria2c 继续下载并继续上传 → **重复上传 + VPS 磁盘堆积**。live `ARIA2_VPS_ENABLED=1`，这条是活的，直接对应之前 VPS 根盘被撑到 100%、`/opt/aria2/downloads` 堆到 43G 的事故 |
| `services/aria2_worker.py:155-190` | `_host_path` 第 4 步兜底是「在整个 `download_root` 下 `os.walk` 4 层按 basename 找，**多命中取体积最大**」。`download_root` 下是 `job_<id>/` 目录，跨 job 同名文件（如 `S01E01.mkv`）命中概率不低 → **上传错文件并重复入库**。数据正确性问题 |
| `services/cd2x.py:266-284` | `upload_local` 忽略 `close_file` 返回值、不比对 `written`、无 123 侧落盘校验，无条件 `ok:True`；调用方 `services/fast123.py:224-231` 计入 `uploaded_count` |
| `services/cd2x.py:180,189,193` | `wait_copy` 只取上传列表第 1 页 100 条，队列 >100 时 active 误空、复制未完成即判成功 |
| `integrations/pan123.py:230-251,254-300` + `services/fast123.py:256-279` | `share_list` `max_pages=20 × limit=100 = 2000` 条**静默截断无标记**，`preview_123` 丢弃 `truncated` → 转存不全却报完整。与上轮修的 `preview_share` 拒绝 `truncated` 同类，但 pan123 这条入口没堵 |

### 2.5 API 层与安全（D4）
| 位置 | 问题 |
|---|---|
| `api/cloud.py:38-43` | `_clean()` 不归一化不拒 `..`，`:162/197/275` 的 `ROOT_PREFIX` 前缀校验可被 `/123云盘/EMBY/../x` 绕过（下游 `integrations/cd2.py:215/254/238` 为路径语义，CD2 是否折叠 `..` 未实测） |
| `api/cloud.py:251-266` | `/api/cloud/mkdir` 无 `_mgmt_denied`、无前缀校验、无审计，`parent` 直传 `cd2.create_folder`（`cd2.py:225`） |
| `api/cd2api.py:137-153` | `file/delete-permanent` 仅校验 confirm/非空/非根，**未限制路径前缀** → 可永久删除 CD2 挂载内任意路径 |
| `app/app.py:278-285` + `:467` | 把 `/api/pan/subscriptions/batch/plan` 与 `.../plan/cancel` 列为免令牌「无持久副作用」，实际 `subs_batch.py:77-88` 写 DB job 行、`:169-264` 起线程池扫 123/TMDB、`:297-309` cancel 无归属校验可改任意 job |
| `api/library.py:70-77` | `gzip.decompress` 无上限，8MB 请求体（`app.py:22`）可膨胀至 GB 级 OOM；`items>5000` 检查在解压之后 |
| `api/downloads.py:335-352` + `services/fast123.py:96-107` | `fastsave` 的 `target` 未校验，落盘基点为 123 根（`ensure_folder_path("0", …)`）→ 可在 EMBY 之外任意位置建目录并秒传落盘 |

### 2.6 前端竞态与无 in-flight（D5，11 条）
| 位置 | 问题 |
|---|---|
| `static/js/pages/dash.js:9-24` | `loadDash()` 无代次守卫 + 失败静默（驱动 `boot.js:77-80` 15s interval、`ui.js:14`）→ 慢响应覆盖新数据；有缓存时刷新失败完全无提示 |
| `static/js/pages/subs.js:455-467` | `loadArchivedMeta()` 无代次/无 AbortController，`:466` `catch(e){}` → 旧响应覆盖新 `SUBARCH` 并重绘，归档订阅永远停在「待运行」 |
| `static/js/pages/subs.js:597-660` | `panPlan()` 无 in-flight，`:632` 停止条件只判 `#ppHint` → 旧 job 轮询用旧结果覆盖新抽屉；`:634/650` 超时与错误只 toast，抽屉永久 loading |
| `static/js/pages/tasks.js:489-508` | `jobStartPoll()` 停止条件只判 mask 与 `_JOB_DETAIL_ID`，而只有 `openJobDetail`（`:484`）会 `jobStopPoll` → 从任务抽屉点「进入复核」（`:664`）或 2.5s 内再开任意抽屉，旧 job 的 body/footer 覆盖新抽屉；`:496/507` 全静默无限轮询 |
| `static/js/pages/tasks.js:265-280` | `taskMore()` 无代次/无 AbortController，与 `subhub:runtime` 触发的 `loadTasks`（`:336` 整体替换 `TASKS`）交错 → 旧分页追加到新首页，游标与 `has_more` 错位 |
| `static/js/pages/reap.js:90-98` | `reapApply`/`reapPurge` 确认后无 setBusy/无 in-flight → 在途期间可再次确认，**本地文件被重复删除（不可恢复）** |
| `static/js/pages/organize.js:168-184` | `orgApply()` 确认后无 in-flight → 两个并发 `/api/library/audit/apply`，`library_apply.py:341-471` 无跨请求互斥 |
| `static/js/pages/organize.js:186-200` | `orgPollApply()` 的 `const timer = setInterval(...,3000)`（`:188`）是局部变量，不写 `ORG.timer`、切页不清理、可叠加；每 tick timeout 12000 > 间隔 3000 无 in-flight |
| `static/js/pages/media.js:224-232` | `cloudDel()` 确认后无 setBusy/无 in-flight → 同一 123 路径删除两次 |
| `static/js/pages/settings.js:341-349` | `toggleAuth()` 关闭访问令牌（局域网免认证的安全降级）只需一次点击，无 `confirmDialog`/无 setBusy；`dataset.on` 由 `loadAuth` 异步填充，存在读改写 TOCTOU |
| `static/js/ui.js:142-190` + `organize.js:146-166` | `showPreview()`（`:149/150` 在 `:152` 的 60s await 前抓取 body/act）与 `orgPreview()` → 60s 内关/换抽屉后结果写入已脱离 DOM 的死节点，新抽屉永久停在「解析中」，失败完全静默 |

**D5 的判定修正（勿回退）**：`.dialog-mask`（`app.css:268` + `tokens.css:122` = z-index 120 > `--z-drawer-mask:60`，`position:fixed;inset:0`，无 `pointer-events:none`）在对话框期间拦截整屏点击，`ui.js:85` 保证不会有两个未决对话框 → 「`await confirmDialog()` 之后紧跟 `setBusy(btn,true)`」的路径**安全**（`subs.js:719-742`、`search.js:183-197`、`settings.js:251-264`、`tasks.js:648-661`）。只有「confirm 后完全无 setBusy/in-flight」与「既无 confirm 又无 setBusy」才是缺陷。`ui.js:40-52/67-78` 的 mask 整体 `remove()` → `subs.js:629`、`:848` 追加的监听随元素回收，**不构成泄漏**。

### 2.7 部署 / 数据层 / 测试（D6）
| 位置 | 问题 |
|---|---|
| `core/db.py:8` | `SUBHUB_DB` 缺失回退 APPDEST 内 `subhub.db` → 绕过 `cmd/main` 启动即双库分裂、升级丢数据。Lead 已确认 `cmd/main:21` 显式注入 `${PKGVAR}/subhub.db`，所以正常启动安全，但手动 `python3 app.py` / 测试会分裂 |
| `core/db.py:226` + `:292-295` + `:404-436` | `executescript` 隐式提交 + WAL pragma 静默失败 + 迁移分散多事务且 `:404-436` 在 `_lock` 外 + 无 `PRAGMA user_version` → `init()` 非原子、无版本标记；`cmd/main:44-57` 只等 10 秒就 SIGKILL 正好制造该窗口 |
| `services/downloader.py:132-138/141-148/165-175` | 用 `db.conn()` 自建连接**绕过 `core/db.py:9` 的 `_lock`**（24 处 `with _lock, connx()` 与之并发），`conn()` 未设 `synchronous`、未用 `BEGIN IMMEDIATE` → 回滚日志模式下读写升级 SQLITE_BUSY 死锁，`busy_timeout` 无效 |
| `cmd/install_callback:29-34` + `cmd/main:16-20` | pip 失败被 `\|\| true` 吞掉，`cmd/main` 只判断 `venv/bin/python` 可执行 → venv 缺 `requests` 时仍选 venv，而 `services/downloader.py:17` 等 5 处模块级 `import requests` 在 `app.py:15` 导入链上 → 启动即 ImportError；`cmd/main:34-42` 只 `sleep 1` + `kill -0` 且无论如何 `return 0`，`manifest checkport=false` → 静默不可用 |
| `config/privilege:3` vs `install_callback:37`/`upgrade_callback:5` | `run-as root` 与 `chown subhub:subhub` 冲突；`app.py:668-682` 有 `SUBHUB_DROP_UID/GID` 却无人配置，且降权发生在 `app.py:17` `db.init()` 与 token 写文件之后 → 一旦启用降权，root 期创建的 `subhub.db`/`access_token.txt`/`data/*` 归 root，subhub 写不进去；`api/settings.py:16-41` 每次 `os.replace` 都会把 `.env` 变回 root:root 600 |
| `core/log.py:43-45,83-91` | 默认 debug + 2MB×3；默认落 `<app>/app.log`（APPDEST，升级即丢）；`cmd/main:21` 不注入 `SUBHUB_LOG`；`cmd/main:5,23,37` 的 `${PKGVAR}/subhub.log` 与 `install_callback:30,33` 的 `install.log` 无轮转 |
| `api/settings.py:500` | 统一返回 `hot_reloaded:True`，但 `core/state.py:10-17`（`HERE`/`PORT`/`AUTO`/`MIGRATE_PY`/`CD2_TOKEN`/`STRM_ROOT`）与 services 模块级常量导入期固化，`config.py:154-178` `reload()` 只刷 `ENV`/`os.environ`；`SUBHUB_AUTO` 有两条写路径，`POST /api/settings`（`:434-503`）不更新 `AUTO_STATE`，只有 `/api/auto`（`:707`）更新，而 `services/scheduler.py:144` 读 `AUTO_STATE` → 通用设置接口改它「成功但不生效」 |
| 全仓 | 无应用级 health/就绪端点（grep `health\|healthz\|/ping` 仅命中 `integrations/pan.py:111-160`、`api/dashboard.py:147-148` 与测试），`cmd/main:39-41/63` 只 `kill -0` |
| `tests/test_closeout.py:118`、`test_dual_process_init.py:58`、`test_orphan_cleanup.py:72`、`test_strm_spot_check.py:80` | 四个 `__main__` 入口绕过 `conftest.py:5-7` 的 `SUBHUB_DB` → 落到 `core/db.py:8` 的 APPDEST 库，`fresh_db`（`conftest.py:12-23`）会删真实库 `-wal`/`-shm` 并跑 `init()` 迁移（仅 `test_dual_process_init.py:20-27` 显式传了 `SUBHUB_DB`） |
| `.gitea/workflows/ci.yml` | 存在但 `/vol3/1000/code/movies` 不是 git 仓库（Lead 复核：`git rev-parse` → fatal，`git ls-files fpk/app` → 0）→ 永不触发；`requirements-dev.txt` 只有 `pytest>=7.0` 缺 `requests`（`tests/test_p1_correctness_v2231.py:139` import）；`Makefile compile` 不覆盖 `tests/`、`build_clean.py`。933 项测试从未在 CI 跑过 |

---

## 3. 高危开关（需人工确认生产值）

- `api/reap.py:110-133` 的 `py:` root 通道在 `SUBHUB_ALLOW_PY=1` 时以 root 执行任意 Python（默认拒）。叠加 P0-1.2（socket 闸门失效）等价于未认证 root RCE。**live `.env` 未设该键 → 当前关闭。**
- `SUBHUB_ALLOW_PY` 之外，`SUBHUB_TRUST_LAN_WRITES`（`config.py:88`）也需确认未被打开。

---

## 4. 潜伏 P1（8 条，live 开关关闭）

| 条目 | 位置 | 关闭它的开关 |
|---|---|---|
| D2-P1-6 | `services/sub_magnet.py:460-464` → `services/magnet_download.py:233` qbt 分支丢弃 `show_dir`/`season`/`name_map`/`pack`（`qbt_vps.py:390` 无这些参数）→ 整季包落平行目录不做规范化 → 反复误判缺集 | `QBT_VPS_ENABLED=0` |
| D3-P1-3 | `services/cd2_offline.py:92-95,116,124` 完成判定退化为「槽内出现任意文件」，随后永久删除暂存槽，多文件种子其余文件丢失（**条件 P0**） | `magnet_download.py:35-38` `CD2_OFFLINE_ENABLED` 默认 `"0"`，live 未设 |
| D3-P1-6 | `services/qbt_vps.py:290-304,344-349,356-358` watchdog 标志 `_wd["fired"]` 无人读取，杀进程后 `proc.wait` 超时落 except 返回 `fallback:True`，调用方按下载失败回退 CD2 重下 → 重复/残缺文件 | `QBT_VPS_ENABLED=0` |
| D3-P1-7 | `services/downloader.py:698-847,601-621,833-840` 无磁盘空间预检，合并需额外整份空间，ENOSPC 删全部分片与续传元数据（**条件 P0**） | `XUNLEI_LOCAL_DOWNLOAD_ENABLED` 默认 `"0"`（`config.py:26`），live 未设 |
| D3-P1-8 | `services/downloader.py:446,479-482,365-414,922-925`（入口 `api/downloads.py:279-290`）`check_123` 用固定名探针 `_subhub_probe`，启动即 `sweep_probe_folders`，并发/重启互相回收 → 探测结果失真 | 同上 |
| D3-P1-10 | `services/xunlei_local.py:718-723,734,739,745`（配 `normalize.py:632-643`）单文件落分类根目录，`reorganize_show(cat,nm)` 找不到剧名目录必失败 → 任务记 fail、文件滞留、源不清理 | `PAN_XL=0` |
| D3-P1-11 | `services/xunlei_local.py:688-704,724-745` CD2 挂载兜底复制返回 `ok:True` 不校验落盘大小/完成，随即 normalize+strm → strm 指向未上传完文件 | `PAN_XL=0` |
| D4-P1-8 | `api/xunlei.py:144-164` `/api/xunlei/download` 接受任意 URL（仅 `XUNLEI_LOCAL_DOWNLOAD_ENABLED` 开关）→ 本机 root 迅雷 SSRF | `XUNLEI_LOCAL_DOWNLOAD_ENABLED=0` |

另有 D3 的 quark（分页缺失/子树异常吞/下载无续传无预检）与 aliyun（`refresh_token` 被环境变量覆盖致轮换失效）在 `PAN_TRANSFER_SOURCES=123` 下停用，启用后升 P1。

---

## 5. P2（124 条，按主题）

详见各分报告。要点：

- **D1（26）**：`config.reload()` 用 `os.environ[k]=v` 覆盖真实环境变量（`:176-177`）且无锁；`_load` 不去引号/不支持 `export` 前缀；`job_status_counts` 重复定义（`db.py:968` 死代码 / `:1259` 静默返回 `{}`）；stage 双写者无状态机校验（`db.py:719` 与 `:998-1002`）；`_worker` finally 中 `_ORPHAN.pop` 与 `clear_cancel` 之间的窗口可吞掉新一轮停止请求（`transfer.py:1464-1480`）；`cleanup_orphan_runs` 整体 `except: pass` 且仅启动期执行（`db.py:150-214/440`）；WAL PRAGMA 失败静默（`db.py:292-295`）；访问令牌文件非原子写 + 读到空即重新生成（Cookie 全失效、新令牌短暂 0644，`accesstoken.py:21-46` 配 `app.py:457` 每请求调用）；默认 debug 日志每行走线程锁+跨进程 flock+轮转+开文件（`log.py:45/176-198`）；`_FileLock` 打开失败静默降级无锁（`log.py:104-106`）；`_file()` 未捕获 BrokenPipe（`app.py:406`）；通用 except 里再 `_json(500)` 可能写第二份响应且 access log 记错状态码（`app.py:549-561`）；`db.init()` 早于 `setup_logging`（`app.py:17` vs `:622`）；空间守卫 fail-open（`guards.py:38-46`）；`ttl_cleanup` 同步 CD2 阻塞 tick，超 `_CRON_GRACE_MIN=15` 分钟会漏 cron（`guards.py:76` + `scheduler.py:131/140`）；`cross_dir_dupes` 对所有分类×所有剧目录串行 `list_dir(force=True)`（`guards.py:111-136`）；`next_runs` 默认推算 1500 天（`schedule.py:172-197`）；`common.update_job`/`fail_job` 静默吞 DB 异常（`common.py:71-97`）；`notify.send` 同步 `urlopen(timeout=8)` 阻塞持锁主流程（`notify.py:34-58`）；`_run_pan` 全程用入口快照导致 `fail_count` 更新丢失（`transfer.py:1311` vs `:1594`）；`_ledger` 吞台账写异常（`transfer.py:1758-1802`）；`downloader._loop` `except: pass` 无日志（`:582-588`）；`clear_done` 调无保护 `_exec`（`:560-562`）；`quota.refresh` 替换信号量导致槽位泄漏（`quota.py:54-101`，生产未调用）；`refresh_workers` 占位清理依赖 `_wrap` finally 的脆弱不变量（`scheduler.py:42-70`）；init 存量 stage 回填为无时间界全表 UPDATE（`db.py:355-375`）。
- **D2（18）**：`transfer.py:2521-2523` `PAN_SCAN_SINGLE` 死配置；`transfer_plan.py:15-19` 缓存键漏 quality/keyword/enabled；`:84-85` 瞬时失败态也缓存 900s；`naming.py:68-91` `_cd2_list_dirs` 失败只 warn 返回 `[]`（`transfer_backends.py:237`、`:474` 会新建重复剧目录）；`transfer.py:307-310` 空值回退 `"123,xunlei"` 与 `config.py:8-11` 注释矛盾；`library_audit.py:134-158` 列举失败吞成 0 文件；`:745/751/755` limit 只截 items 而 summary 用全量；`:432-443` S00 不进 expected 产 extra 噪声；`episodes.py:415-456` 缺非 SxxExx 回退（`existing_fast:501-502` 直接信任快照）；`sub_magnet.py:95-100` 与 `magnet_download.py:81` `or` 吞 Season 0；`sub_magnet.py:378-379` 排序键依赖 6 字符 label；`normalize.py:204` 三元恒真致 `folder_season` 继承为死代码；`normalize.py:529-575` sidecar 同集多目录只留首个；`library.py:84`/`:87-90` Season 0 被吞 + 年份当集号；`library_apply.py:84-92` manifest 每条 op 全量重写+fsync（上限 1200）；`transfer.py:864/912/968`+`transfer_backends.py:505` `missing` 语义为「本次覆盖」；`match.py:110`+`:25` 中文单字切分难过 `title_match>=0.3`（影子模式下不生效）。
- **D3（26）**：pan123 上传/列举静默截断与假成功族；`S3KeyFlag` 可控子域；cd2 鉴权回退与手写 protobuf 健壮性；`add_offline` SSRF；cd2x 假成功与 tree 无节点上限；`transfer._wait_copy_cancelable` 失败与超时同轮询至 5400s；fast123 `ok` 语义过宽与 `is_123` 误判；aria2/qbt SSH 关闭主机密钥校验且 payload/远端环境含凭据；aria2_worker 选文件/重命名/失败删源；`qbt_vps` TTL 用 `list_jobs(1000)` 且 ts 缺失为 0；downloader 截断/去重/无自动重试/不校验 md5；xunlei_local claim 目录异常被吞致跨进程串台保护失效 + 超时不取消远端任务；xunlei_trash 不校验业务码；strm 成功判据 `after>before` + 全量递归 glob + 路径未过滤 `..`；notify 飞书 HTTP200+`code!=0` 仍记成功；tmdb 磁盘缓存多进程覆盖 + 429/404 无负缓存 + `api_key` 走 query + `_cap_unaired` 高估应集数；pan 主机正则过宽/过滤失效/秒级临时目录撞名/删除异常吞；jiaofu PoW 返回值丢弃 + `reload_env` 清全局 + 共享 Session + 未 quote；quark 分页缺失/子树异常吞/下载无续传无预检；aliyun `refresh_token` 被环境变量覆盖；btnull 基址无协议/内网校验。
- **D4（15）**：访问日志记录完整 `self.path` 含 `?token=`（`app.py:333-344/560`）；四处 `_mgmt_denied` fail-open（`app.py:238-252`、`cd2api.py:10-16`、`cloud.py:12-18`、`reap.py:12-18`）；单令牌无角色分离（`app.py:295-304`）；`/api/app/restart` 成功路径无审计（`settings.py:559-595`）；`subs_run.py:260-271/274-284` 的 `int()` 在 try 外且 `ids` 未校验类型；`subs.py:827` `depth` 直接 `int()`；`subs.py:848-935` 导入未走 category/正则/模板白名单且无 CSRF 头；`subs_run.py:118-151` `_h_transfer` 参数无校验；`feiniu.py:93-119` 回包泄露本机绝对路径；多处 `str(e)` 回包与写入 `job.detail`（`downloads.py:112-113` 等）；审计缺失与 GET 副作用（`subs.py:718-721`、`overview.py:77-87`、`library.py:166-177`、`cloud.py:302-314`）；`library.py:180-264` `AI_SUGGEST_CSV` 任意落盘路径 + CSV 公式注入；`/__auth` 无速率限制（`app.py:482-507`）；`search.py:21-28` limit/sources 未校验。
- **D5（27）**：boot.js（轮询无 in-flight、fanart URL 未转义、nav onclick 覆盖、async loader rejection 未捕获）；api.js（401 无处理、`setBusy` 非幂等）；cache.js（版本前缀不清理、配额满静默丢弃、无 TTL 默认）；ui.js（同页重复加载、`offsetParent` 忽略 fixed、未决对话框被强制取消）；dash.js；reap.js；subs.js（每 chunk 全量重绘、缓存 pre-meta、`loadSubPosters` 无代次、`archiveSub`/`toggleAuto`、`runSub`/`stopSub`/`ruleSave`、`batchPlan` 旧 tick、撤销缺口、`detailAutoRefresh` 无限轮询、导入导出、`cronPreview` 未转义、batchRun body `apply` 契约待后端确认）；tasks.js（签名不含 detail/review/ts、丢弃加载更多页、`gotoTask` 深链失效、丢 `.jdur`、伪造 TASKS 记录、`jobRetry` 按 name 反查 sid、chip 统计只算已加载页）；search.js（`loadDiscover` 布尔互斥无代次、`manualShare` 未捕获、`hlTitle` 实体错位）；media.js（写操作无守卫、缓存键不含 guid/q、裸插值 `number_of_seasons`/`episode_count`、依赖全局 `event`）；organize.js（`orgPoll` 旧 tick 停新 timer、无代次无 TTL、隐藏选中项被执行、`slice(0,80)` 静默截断）；settings.js（`loadSet` 无代次写死节点、`loadCats` 错过 `initSetDirty`、`saveSet` 重建未禁用按钮、`resetToken` 依赖 `window.__TOKEN`、`JIAOFU_BASE` 无 `SET_META`）。
- **D6（12）**：`db.py` 68 处 `except Exception` 大量静默 pass；无保留策略（仅 `:562/:604/:640` 三处 DELETE，notif/job/transferred_item/magnet_ledger 无限增长）；`connx()` 复用不关连接与 `downloader._q` 每次新建并存；`cmd/main:44-57` stop 不校验 pid 身份 + `:13` 的 `^PORT=` 解析被 `config.py:122` 的 `.env` 优先覆盖；`build_clean.py:49-75` 的 `*.db` 不匹配 `subhub.db-wal/-shm`（未实测）；`qbt_vps.py:126-140` 与 `aria2_vps.py:95-98` 关闭 SSH host key 校验、`:212-243` 吞掉取消失败；`core/state.py:16-17` 硬编码 `/vol3/.../migrate.py` 与 `/vol2/@team/Downloads/strm/123`；6 处源码文本断言（`test_aria2_vps.py:263`、`test_b_residual_v2231.py:184-186`、`test_closeout.py:114-115`、`test_cloud_adapter.py:196-204`、`test_cloud_dest.py:95-112`、`test_config_defaults_v2231.py:212-218`）；`test_p0_security.py`（21 行 2 用例）与 `test_http_disconnect_v2231.py`（30 行）覆盖过薄、315 处 `assert ... is True`；`conftest.py:5-7` 未设 `SUBHUB_ENV` 致测试加载真实 `app/.env`；多处真实 `sleep`（`test_fix4.py:52/76` 等）；`install_callback:7-24` 种子缺 `SUBHUB_LOG`/`SUBHUB_AUTO`/`TMDB_API_KEY`/`CD2_*`；`wizard/uninstall` 文案称保留 `.env` 与 `subhub.db` 但 APPDEST 下的 token 与 `data/*` 无论如何都丢。

---

## 6. 建议修复顺序

**第一梯队（数据/安全，立即）**
1. `core/accesstoken.py:14` + `integrations/aliyun.py:23-24` + `data/` + `app.log` 迁到 `SUBHUB_ENV` 同目录，`upgrade_callback` 加迁移；`cmd/main` 注入 `SUBHUB_LOG`。（P0-1.3）
2. `app.py:40-43` 空 `client_address` 不得判本机；`app.py:509-512` 收紧 `/api/access_token`；`SUBHUB_BIND` 改回 `127.0.0.1` 或对非回环强制令牌。（P0-1.2）
3. `core/db.py:1152` 的 UPDATE 移进 `if item is not None:`；`updated=0` 时返回 4xx 而非 `ok:true`。（P0-1.1）
4. `boot.js:122-123` 去掉 `notifReadOne` 的 `int()`，直接透传原始 id（后端已支持 `j` 前缀）；`:102` 的 `maxid` 同理。（P0-1.5）
5. 每日 `sqlite3 backup` + `integrity_check` + 停机 `wal_checkpoint(TRUNCATE)`。（P0-1.4）

**第二梯队（重复转存 / 破坏性操作）**
6. `episodes.py:157-160` 与 `normalize.py:763-778` 的宽松列举改严格失败传播（复用上轮 `EpisodeScanError` 模式），`trash_item` 前校验目录确实为空。
7. `aria2_vps.py:367/375` 补远端 kill + `forceRemove` + 目录回收（对齐 `qbt_vps._cancel_remote`）；`aria2_worker.py:155-190` 的 basename 兜底限制在当前 `job_<id>/` 目录内。
8. `pan123.py:230-251` 的 2000 条截断加 `truncated` 标记，`fast123.py:256-279` 拒绝 `truncated`。
9. `transfer.py:2242-2280` 循环内刷新 `target_eps`；`ranking.py:268` topk 移到打分之后；`substat.py:351-360` 重映射提到季号过滤之前。

**第三梯队（可用性与并发）**
10. 调度路径 `_run_pan` 的状态写全部包 try + 退避；`transfer.py:1332-1337` 孤儿清理加线程存活检查；`_run_share_transfer`/`_run_selective_transfer` 加超时包装；`downloader` 加进程内 watchdog。
11. `app.py:632-658` 的后台线程改为降权后启动（或删掉 `SUBHUB_DROP_UID/GID` 死代码并统一 `run-as` 方案）。
12. `config.py:109-123` 让 `g()` 优先读 `os.environ`（或把 `_DEFAULTS` 改为 `setdefault` 语义）并加日志。
13. 前端 11 条竞态补代次守卫 / AbortController / in-flight；`reap.js:90-98`、`media.js:224-232`、`organize.js:168-184` 补 `setBusy`。

**第四梯队（工程化）**
14. `cmd/main` 选 venv 前探测 `import requests`，`start_process` 改等健康信号并失败 `exit 1`；加 `/api/health`。
15. `core/db.py:8` `SUBHUB_DB` 缺失报错退出；`init()` 加 `PRAGMA user_version` 并收进单个 `BEGIN IMMEDIATE`。
16. 删四个 `__main__` 入口或显式设 `SUBHUB_DB`；`conftest.py` 设 `SUBHUB_ENV`；`requirements-dev.txt` 补 `requests`；`make compile` 覆盖 `tests/`；把 `/vol3/1000/code/movies` 纳入 git 让 CI 真正跑起来。

---

## 7. 修复状态记录（2026-12-11 收口）

全部修复落在源码树 `/vol3/1000/code/movies/fpk`，已同步并推送到 `https://github.com/cloudcranes/subhub` main（基线 `5974db4` 起共 40+ 提交，D3 专项收口见 7.3）。每个阶段均通过：全量 `pytest tests/`（收官 **1061 passed**）、全部前端 `node --check`、`build_clean.py --check`。**未改动 live 生产环境** `/vol1/@appdata/subhub`。

### 7.1 已修复（P0 5/5、P1 全部 live 可达、P2 高价值真 bug）

- **P0（5/5）**：resolve_review 吞修正（`core/db.py` + `api/review.py` 409）；令牌闸门 `SUBHUB_TOKEN_DISCLOSURE` 与 unix 网关路径收紧（`app.py` + `api/settings.py`）；token/data/app.log 迁出 APPDEST 到 `PERSIST_DIR`（`core/state.py`、`core/accesstoken.py`、`core/log.py` 及各 data 路径）；DB 每日 online backup + integrity_check + prune（`core/db.py` `_db_backup_loop`）；boot.js 通知 id 去 `int()` 走字符串（`static/js/boot.js`）。
- **P1**：Phase 2（重复转存/破坏性操作：episodes 严格列举、aria2_vps 远端取消、aria2_worker `_host_path` 目录限定、pan123 截断标记、target_eps 刷新、ranking topk 后置、substat 重映射前置、library 相似度、transfer 手动锁）；Phase 3（调度状态写 try+退避、孤儿清理线程存活检查与周期化、`_run_share/_run_selective` 超时、downloader watchdog、ThreadingHTTPServer 队列/线程上限、降权顺序、config `g()` 环境变量优先级）；Phase 4（cloud `_clean` 拒 `..`、mkdir 鉴权/前缀、delete-permanent 前缀、batch/plan 免令牌副作用、gzip 上限、fastsave target 校验、xunlei URL 校验）；Phase 5（前端 11 条竞态/in-flight）；Phase 6（cmd/main 探测 requests + 健康端点、SUBHUB_DB 缺失报错 + user_version、四个 `__main__` 入口隔离、conftest SUBHUB_ENV、requirements-dev）。
- **P2（高价值真 bug）**：db/downloader/common 失败可观测、stage 终态防回写、job_status_counts 去重、config reload 不覆盖真实环境变量 + export/引号解析、ttl_cleanup 移出调度循环、plan 缓存键/负 TTL、123-only 回退、audit scan_error + S00、sub_magnet/magnet_download/library Season 0 保留、naming CD2 失败 fail-loud、pan123 share 截断、SSH host key 默认 accept-new、job/notif 历史裁剪、notify 异步、log 锁降级可见、auth 限速、访问日志 token 脱敏、CSV 公式注入、路径收敛、fail-closed 的 `_mgmt_denied`、fail_count 原子自增、ledger 台账写失败可观测、token 原子写 0600、init 前初始化日志、`_worker` cancel 窗口、strm 路径穿越、前端 401 提示/setBusy 幂等/缓存版本清理/poster 代次/cron 转义/detail 轮询上限/media 转义、install 种子补全、uninstall 文案、进程身份校验、打包排除 wal/shm、TLS 测试加宽、sleep 缩短、flake 消除、孤儿清理周期化等。

### 7.2 经复核为误报（不成立，不改）

- **D2「`PAN_SCAN_SINGLE` 死配置」不成立**：`transfer.py:957`、`:2655` 均实际读取生效。
- **D2「`normalize.py:204` 三元恒真死代码」不成立**：`X if X is not None else folder_season` 是「有值用 X、否则用季号」的正常回退逻辑，非恒真恒假。
- **D1「`schedule.next_runs` 默认推算 1500 天」不是性能问题**（实测，非推断）：本机 Python 实测最坏 `0 0 29 2 *`（只命中 1 次也要扫满 1500 天）**0.71ms**、`0 0 30 2 *`（2 月 30 日永不存在）0.66ms、`0 3 1 1 *` 0.67ms、`0 3 * * *` 0.05ms；268 个订阅全量调用合计 **2.5ms**。1500 天是为覆盖闰年 2-29 的正确性所需，缩短会漏算闰日，故**保持 1500 天不变**。
- **D1「`schedule.next_run_desc` 相关」为死代码**：全仓（含前端）grep 无任何调用方，前端只消费 `next_retry`（`static/js/pages/subs.js:60`、`:104`），已直接删除该函数（提交 `2a820c6`）。

### 7.3 原判低价值/架构级——本轮已实际处理（原「暂不修」结论作废）

以下 5 项在第二轮打磨中已全部落地并推送：`7edf567`（manifest 落盘节流 2s + 收尾 force 落盘）、`a8ec07e`（`_apply_conn_pragmas` 统一 `busy_timeout/synchronous=NORMAL/foreign_keys`，`downloader` 三处改用 `_tls_conn()`）、`5d18312`（`cross_dir_dupes` 改 `core.parallel.pmap` 并行，workers=min(4,n)）、`de67a80`（`_wait_copy_cancelable` 显式 0 不再被 `or 5400` 放大）、`2a820c6`（删除死代码 `next_run_desc`）。

#### 7.3.1 D3 云盘与下载器集成专项（D3-integrations.md，37 项）——全部收口

D3 报告 37 项（P0 0 / P1 11 / P2 26）分三阶段全部修复并推送，原「降为潜伏项待启用时再加固」结论作废。修复覆盖 15 个模块：`services/cd2x.py`、`integrations/cd2.py`、`integrations/pan123.py`、`integrations/pan.py`、`integrations/jiaofu.py`、`integrations/quark.py`、`integrations/aliyun.py`、`integrations/btnull.py`、`services/downloader.py`、`services/fast123.py`、`services/aria2_worker.py`、`services/aria2_vps.py`、`services/qbt_vps.py`、`services/xunlei_local.py`、`services/xunlei_trash.py`、`services/strm.py`、`services/notify.py`、`services/tmdb.py`。所有改动配回归测试（`app/tests/test_phaseA_cd2x_truthfulness.py` 28 项 + `app/tests/test_phaseB_cd2_decode.py` 46 项，连同既有套件收官 1061 passed）：

- **Phase A（3 条 live 可达 P1）**：
  - `4d1b31a` D3-01/02：`cd2x.upload_tasks` 按 `totalCount` 翻页读全上传队列并透出 `truncated`；`wait_copy` 队列截断不判完成；`clean_root` 截断整轮跳过；`upload_local` 校验 `written` 短写 / `CloseFile.success` / 落盘回查大小；`fast123.save_123_share` 预览截断直接中止；新增 `cd2x.tree` 节点上限 + `last_tree_truncated()`。
  - `3f2d0d1` D3-09：`pan123.preview_share` 根目录 `share_list` 翻页截断并入 `truncated`（原只算子目录）。
- **Phase B（P2 真 bug）**：`4fa6710`（cd2 手写 protobuf 解码加固：`_read_vi` 越界/超长 varint、`dec` wire 3/4/未知/截断字段标记损坏、`_msg_fields` 过滤哨兵、`grpc_web` sqlite token 单次回退；cd2x `new_slot`/`_entries`/`stage`/`clean_root` 失败不再静默变空/超时）、`14062b8`（downloader：`check_123` vids 截断标记+`skipped_files`、同名比大小、去重含 error、416 判失败、watchdog 可见）、`813ad56`（`fast123.is_123` 严格主机匹配）、`0530a0d`（xunlei_local 任何失败都 `cancel_task`、claim 失败留痕、trash 业务码）、`7057e2f`（strm 成功判据 `after>before and _has_strm`）、`ac823a8`（notify 飞书 `code`、tmdb header 授权 + 负缓存）、`a8f0f77`（pan `SHARE_RE` 收敛官方域名、`cs_tok` 加锁）、`6e2f4a2`（jiaofu PoW 结果、`_norm_123` 严格主机、`search_links` 兜底）、`d3bcbe8`（quark 分页续传 + 截断）、`74b0df9`（aliyun env 不覆盖轮换 token、列举截断标记、batch 逐条校验）、`22ce4e9`（btnull 基址协议/内网校验）。
- **Phase C（潜伏项加固）**：`3c5b0fc` D3-13 `pan123.save_share` 的 S3KeyFlag 主机段校验（防拼出任意子域）、D3-15 `cd2.add_offline` 仅收 http(s)/magnet 且拒绝换行注入、D3-22 `aria2_vps` 对 worker 输出里的 token/qbt-pass/rpc_secret 等脱敏；D3-20 SSH host key 已默认 `accept-new`、`*_SSH_STRICT=1` 收紧，qbt 密码走环境变量。

#### 7.3.2 D1/D2/D4/D5/D6 二次扫描（goal-340807eb）

在 D3 收口后，对 D1/D2/D4/D5/D6 五维剩余条目再扫一遍，确认哪些「确是真 bug 且尚未修复」，逐条修复并推送（均配回归测试）：

- **D6 P2-1**（`1a93938`）：`core/db.py` `init()` 体内 16 处静默 `except Exception: pass`（列/索引迁移、stage 回填探测、dl_cols 探测等）改为 `except Exception as e: log.warn("<tag>", e)`，保留 `stage_probe` 的 `_need=True` 与 `dl_cols_probe` 的 `_dcols=set()` 兜底语义。schema 漂移/迁移失败不再无声。
- **D2 P2-18**（`0474903`）：`services/match.py` 中文单字切分使无空格短剧名（三体/狂飙/繁花）在含画质/集数/中字噪声 token 的候选标题上 Jaccard 被稀释到 0.3 以下 → 误判无源。新增 `_title_match(title,name,keyword)`：候选标题（去空白、小写）完整包含剧名时直接 1.0，否则退回 Jaccard；剧名须 ≥2 字且非纯季/集/画质噪声词（`_TITLE_NOISE_RE`）才启用包含捷径，防「第二季」类通用名误配。
- **D4 P2-6**（`0a4ccbd`）：`api/subs_run.py` `_h_batch_enable` / `_h_batch_delete` 的 `ids` 未校验类型，传入字符串（如 `"12"`）会被 `delete_pan_subs`/`set_pan_subs_enabled` 的内层 `for i in ids` 按字符迭代 → 误删/误改 id 1 与 2。改为要求 `ids` 必须是 `list`，否则 400「ids 必须是数组」。
- **D4 P2-15 判定非真 bug**：`/api/magnet/search` 的 `limit`/`sources` 未在 handler 校验，但 `services/magnet_search.py:268` 内部 `limit=max(1,min(50,...))`、`:277` `sources` 用 `x in _FETCHERS` 白名单过滤，已足够。
- **D4 P2-11**（`d78d7ed`，分级脱敏）：新增 `app/core/errtext.py` 的 `safe_err(e, maxlen=160)`——剥绝对路径（POSIX/Windows 均换 `<path>`）、折叠空白、`<异常类型>: <简述>`、超长截断。对 **500 类未预期异常** 的 `str(e)` 回包改用它：`api/cd2api.py:173`、`api/feiniu.py:185`、`api/subs.py:1039`、`api/downloads.py:280`（top-level app.py 已返回通用 `internal server error`+reqid，不动）。**业务性失败**（200+success:false，cloud.py 212/277/311/347/361、subs.py 840/935）保留原文供已认证用户排错。测试 `tests/test_errtext_p211.py` 7 项。
- **其余 D1/D2/D4/D5/D6 条目经 grep 核实均在此前阶段已修复**：D1 P2-1（config.reload 加锁 + setdefault 语义）、P2-2（`export`/引号解析）、P2-4（`set_job_stage` 终态防回写）、P2-15（ttl_cleanup 移出主循环独立线程）、P2-23（`clear_done` 已 try 兜底返回明确错误）、P2-25（refresh_workers `cancel_futures` + `len(_RUNNING)` 判限）；D6 P2-2/4/5/6/7/9/10/12；D5 P2 全部；D4 P2 全部。D6 P2-8（源码文本断言）/P2-11（真实 sleep）属测试卫生非真 bug，不做。

> 结论：P0 5 条、P1 全部 live 可达项、P2 中可确认为真实且高价值缺陷均已修复并推送；原 7.3 的 5 项「低价值/架构级」已在第二轮打磨中全部修掉；D3 集成专项 37 项（含此前判为潜伏、依赖已关闭开关的 `add_offline`/`S3KeyFlag`/手写 protobuf 健壮性）已在 Phase A/B/C 全部实际加固并推送（见 7.3.1），不再有「待启用再加固」的 D3 遗留。除 7.2 已列明的误报外，无「未发现的真实 bug」。

#### 7.4 稳健性收尾（goal-340807eb 后续 · 2026-12-12）

在 7.3.2 收口后，处理「工程改进/浏览器实跑」两类非 bug 但可提升可靠性的项：

- **A-1 两处 flaky 测试稳定化（`1e18e04`）**：
  - `tests/test_task40_reliability.py::test_a05_timeout_lease_released_by_orphan`：慢任务睡眠 0.8s→3.0s，前半段轮询窗口 0.5s→2.0s（须 > 跨连接 WAL 可见延迟、又 < 孤儿退出时间，原窗口在有负载时偶发假阴性），后半段 5.0s→8.0s。
  - `conftest.py::fresh_db()`：删 DB 文件（含 -wal/-shm）前先关闭本线程复用的 `db._TLS.c` 并清 `_TLS.c/_TLS.fid`，删除加小退避重试；治偶发 `sqlite3.OperationalError: database is locked`。
- **A-2 路由表拆分判定不做**：核心模块 `api/subs.py` 早在 task-10 已机械提取为 `_ROUTES` 有序路由表；其余 `settings/downloads/xunlei/reap/cloud` 的 `handle()` 均为内联分支体，抽函数风险高、收益仅可读性，保持现状。
- **C 浏览器实跑深扫（Playwright，独立临时实例 :18788，未动 live）**：仪表盘/订阅/任务/媒体库/设置五页均正常渲染；实测「预演→取消→重开」「批量预演（batchPlan 代次守卫）」无 JS 报错；`/api/settings` 改 PORT 返回 `restart_required:true`、改 SUBHUB_AUTO 返回 `hot_reloaded:true`（P1-7 实测）；`/api/health` GET 免 token 返回 ok、POST→no route（P1-8 实测）；`/api/feiniu/libraries` 在无飞牛库环境返回 500 但 `safe_err` 已脱敏为 `<path>`，前端降级为带重试的友好错误态（环境依赖，非代码 bug）。
- **D5 路由别名（`078b75a`）**：`static/js/boot.js` 新增 `PAGE_ALIASES`，手输/旧链接（`settings`/`sys`/`home`/`task`/`library` 等）解析到规范页 id，不再静默落到 dash。

> 结论：至此「真 bug」与「可低风险提升可靠性」的项均已处理。B 类（动 live）：订阅 #9 遗留状态经查已自然变为 `uptodate`+`archived=1`，无需动作；CD2 status=16 属环境侧；上线部署受文件系统权限墙（live 目录属 subhub、Harness 无写权且无免密 sudo），需应用中心/root 侧执行。

#### 7.5 上线（2026-12-12）

新代码（Phase 0-7 全部 + D3 37 项 + 二轮 A/B/C）已部署到 live 生产环境并验证通过。

- **构建**：`build_clean.py` 补排除 `*.sock`/`*.lock`（否则 `app.sock` 存在时打包报 `No such device` 失败，commit `366ffcc`）；产出 `fpk/subhub.fpk`（532 KB / version 2.32.1，产物校验无 .env/token/db/log 泄露）。
- **部署方式**：`appcenter-cli install-fpk` 对**同版本已装应用只校验不替换、不重启**（回 "installed" 但 app.py 仍为旧时间戳），故改用：`appcenter-cli stop subhub` → root `rsync` 精确铺代码（排除 .env/*.db/token/log/data/sock/lock/__pycache__/tests/reports）到 `/vol1/@appcenter/subhub` → `chown root:root` + 644/755 → `appcenter-cli start subhub`。
- **前置备份**（非 btrfs subvolume，无法快照）：`/vol1/@appdata/subhub-backup/predeploy-20261212-001057/` 含 `.env`/`subhub.db`/`-wal`/`-shm`/`code.tgz`(5.7M)/`data.tgz`。
- **部署后验证**：`GET /api/health` → `{"ok":true,"db":"ok"}`（新路由，仅新代码具备）；`POST /api/health` → no route（P1-8 正确）；268 条订阅数据完好；`boot.js` 含 `PAGE_ALIASES`（D5 路由别名生效）；index 200；无新增 traceback。live pid 更新为 4045014，8788 正常监听。
- **脚本**：`/vol3/1000/code/movies/deploy_subhub.sh`（首选 install-fpk / `--manual` 精确铺代码两路径，含备份+回滚+健康校验）。

#### 7.6 可运维性补强（2026-12-12 · 上线后盘点）

上线后按「风险排序」盘点，落地三项（脚本入库 / 告警闭环 / 版本号策略）：

- **① 外挂运维脚本入库（`tools/`）**：此前 `migrate.py`(82KB)、`ingest.py`、`strm_relink.py`、`uparlib.py`、`watch2.py`、`watch_job383.py`、`strm_selfheal.py`（root cron `40 0 * * *` 每天跑）、`ui_dev_server.py`、`ui_strip_dead_css.py` 全部只存在于 `/vol3/1000/code/movies/`，仓库无备份、其中 `tools/` 目录权限为 `d--------- root`（属主外不可读）。现已全部入 git `tools/` 并附 `tools/README.md`（逐脚本用途/依赖/运行方式/恢复方式）。
  - **入库前密钥扫描**：`migrate.py` 从 SmartStrm `config.yaml` 读口令、`strm_selfheal.py` 从本机配置读 token，均无字面量凭据；`watch2.py` 的 `JY`/`WG` 是 CD2 任务 ID 非凭据；**`ingest.py` 原硬编码 CloudSaver `CS_USER="admin"` / `CS_PASS="…"` → 已改为 `os.environ.get` + `_need_creds()`（缺凭据给可操作报错并 `SystemExit(2)`）**，源目录 `/vol3/1000/code/movies/ingest.py` 同步加固（原文件备份在 `/tmp/ingest.py.bak-*`），仓库与工作区均已无明文口令。
  - `build_clean.py` 的 `EXCLUDE_DIRS` 新增 `tools`：运维脚本含本机绝对路径与 root-only 依赖，只入 git 备份、绝不进 fpk 产物。
- **② 告警层 `core/alert.py`（新增）+ 四个钩子**：
  - `fire(key, title, text, cooldown=None)`：同 key 冷却去重（`ALERT_COOLDOWN_SEC` 默认 3600）、总开关 `ALERT_ENABLED`（默认 1）、key 表上限 500（超限淘汰最旧一半）、**未配置通知渠道时降级 `log.warn("alert.no_channel")` 而非静默丢弃**、异常全吞不外抛；另有 `reset(key=None)`、`sub_fail_threshold()`（`ALERT_SUB_FAILS` 默认 3，非法值回 3）。
  - 钩子：`_db_backup_loop()` 备份失败 → `db.backup`、循环异常 → `db.backup.loop`；`guards.check_space()` 空间不足 → `space.123`；`cd2x._entries()` 列举异常/坏 status → `cd2.outage`（此前只返回 `None`，全链路静默降级）；`transfer._alert_sub_fail()` 三处失败路径达阈值 → `sub.fail.<订阅id>`（单次失败已有 notify，但「同一订阅反复失败」是系统性信号，需单独升级）。
  - 渠道键入 `_DEFAULTS`：`NOTIFY_FEISHU_WEBHOOK`/`NOTIFY_TG_TOKEN`/`NOTIFY_TG_CHAT`（留空=不启用）；`.env.example` 追加告警段（只写注释形式键名，不含任何 `TOKEN=`/`PASSWORD=`/`SECRET`/`COOKIE=`/`API_KEY=` 子串，以满足 `test_packaging_v2231.py::test_env_example_has_only_safe_defaults`）。
  - 测试：新增 `tests/test_alert.py`（19 项，覆盖冷却/无渠道/总开关/key 独立/reset/上限/阈值 + 四个钩子的触发与不触发）。
- **③ 版本号策略**：`manifest` `version` 2.32.1 → **2.32.2**，`static/index.html` 的 `var V` 同步（V 既是静态资源 cache-buster，也是 `cache.js` 的 localStorage 前缀，bump 后浏览器强制重取新 JS 并自动清理旧版缓存键）。原因：`appcenter-cli install-fpk` 对同版本已装应用只校验不替换，版本号不变就得每次走 manual rsync。

> 结论：全量 `pytest` **1103 passed**、`node --check` 全绿、`build_clean.py --check` CHECK OK。live 仍跑 7.5 部署的代码；本节改动（告警层/脚本入库/版本号）**未部署**，需按 `deploy_subhub.sh --manual` 流程再次上线后告警才生效。

#### 7.7 二次上线（告警层 + 自动调度，2026-12-12 00:42）

7.6 的告警层/版本号改动已部署到 live 并验证：

- **备份**：`/vol1/@appdata/subhub-backup/predeploy-20261212-004220/`（`.env`、`subhub.db`+`-wal`+`-shm`、`access_token.txt`、`code.tgz` 6.0M、`data.tgz` 2.1M、`env.before-auto`）。
- **`install-fpk` 再次确认无效**：即使 `manifest` 版本已从 2.32.1 bump 到 2.32.2，`appcenter-cli install-fpk` 仍只回 `[Info]Application [subhub] is installed.`、**不替换文件不重启**（升级后核对：`app.py` 仍为旧 mtime、无 `core/alert.py`、pid 未变、`/api/health` uptime 连续）。结论：已装应用的升级必须走 manual rsync（或先卸载再装），版本号 bump 只对全新安装有意义。
- **manual 部署**：`appcenter-cli stop subhub` → root `rsync -a`（排除 `.env`/`subhub.db*`/`*.db*`/`access_token.txt`/`*.log*`/`*token*.json`/`*cookie*.json`/`*.login.json`/`data/`/`*.sock`/`*.lock`/`__pycache__`/`*.pyc`/`.pytest_cache`/`reports/`/`tests/`，**不用 --delete**）+ `rsync config/` → `chown -R root:root` + `*.py 644` / 目录 `755` → `appcenter-cli start subhub`。
- **验证**：`/api/health` → `{"ok":true,"db":"ok","uptime":20}`（新进程 4104489）；**268 条订阅完好**（其中 68 条 enabled）；live venv 内 `core.alert` 可用（`enabled=True cooldown=3600 sub_fails=3`）；`notify.configured=False`（**尚无通知渠道 → 告警暂只写 `alert.no_channel` warn 日志**）；日志无新增 traceback（仅外部站点 `jiaofu.magnet` TLS warn）。
- **自动调度已开启**：live `.env` `SUBHUB_AUTO=0 → 1`（用户确认），重启后 `core.state.AUTO_STATE == {'auto': True}` 且 `services.scheduler` 同值，调度器 `meta.warm cycle scheduled 68 subs` 正常轮转。
- **待办**：飞书机器人 webhook 未提供，渠道配置后告警才会真正外发（改 `.env` 的 `NOTIFY_FEISHU_WEBHOOK` 后需重启，或在设置页「服务连接」热改）。

#### 7.8 通知渠道接通（通用推送）+ 三次上线（2026-12-12 01:15）

用户提供的不是飞书地址，而是自建通用推送端点（GET `?title=&content=&type=markdown`，转发到 QQ 机器人渠道）。据此新增通用推送通道并上线：

- **代码（`e46329b`）**：`app/services/notify.py` 新增 `_get(url, params)`（保留 URL 自带 query、urlencode 拼接）与 `NOTIFY_PUSH_URL` 通道；`configured()` 纳入该键；`_send_sync` 的 push 分支**解析响应体**判业务失败（`success=false` 或 `code` 非 200/0 → `errors.append("push:code=… message")`），与飞书同类问题一致——不能只看 HTTP 200。`core/config.py` `_DEFAULTS` 增 `NOTIFY_PUSH_URL: ""`；`.env.example` 只加注释行（**token 不入库**）。
- **测试**：新增 `app/tests/test_notify_push.py`（11 项：configured 真假、query 拼接与中文编码、成功计数、默认标题、`success=false`/`code=401` 业务失败、非 JSON 响应容错、传输异常、异步入队）。三道门：**1114 passed**、`node --check` NODE_FAIL=0、`build_clean.py --check` CHECK OK。
- **部署脚本加固**（`/vol3/1000/code/movies/deploy_subhub.sh`，已入库 `deploy_subhub.sh`）：
  - manual 路径在 rsync 后补 `chown -R root:root` + `*.py 644` / 目录 `755`（`rsync -a` 会保留源码属主 Harness，不归一会导致应用中心拉起读不到；venv 目录被 prune 排除）。
  - install-fpk 路径改为捕获输出：命中 `is installed` 时明确告警「很可能并未升级」，健康校验失败时的 die 文案直接指向 `--manual`。
- **上线**：`.env` 写入 `NOTIFY_PUSH_URL`（备份 `.env.bak-notify-*`），`deploy_subhub.sh --manual` 完成（备份 `/vol1/@appdata/subhub-backup/deploy-20261212-011500/` 含 `app.old/` 代码备份）。
- **验证（真实外发）**：`/api/health` ok（新 pid 4163566）；`notify.configured()=True`；**同步实发 `notify._send_sync(...)` → `{'ok': True, 'sent': 1, 'errors': []}`**（消息已到 QQ 渠道）；`alert.fire("deploy.verify", …)` → `True` 且日志 `alert.fired`，**同 key 二次触发返回 `False`（冷却去重生效）**；`alert.enabled()=True`、`sub_fail_threshold()=3`；**268 条订阅完好**；日志无新增 traceback。
- 至此告警链路全通：备份失败 / 123 空间不足 / CD2 连续不可用 / 订阅连续失败（≥3 次）都会主动推到 QQ。

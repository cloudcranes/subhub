# D2 只读审查报告 — 订阅匹配 / 选集 / 转存 / 库整理

- 审查对象：SubHub（`/vol3/1000/code/movies/fpk`）
- 审查范围：`app/services/` 下 17 个文件（episodes / substat / match / ranking / metainfo / normalize / naming / rulesets / transfer / transfer_backends / transfer_plan / sub_magnet / magnet_search / magnet_download / library / library_audit / library_apply）
- 审查方式：**纯静态只读**（read / grep / 只读 shell）。未执行任何写操作、未重启或停止任何服务、未调用 live 服务接口。
- 结论：**P0 = 0，P1 = 8，P2 = 18，合计 26 条**。
- 标注约定：凡标注「未实测」的结论均为静态推断，未在运行环境中复现。

---

## 0. 前置：环境事实与任务书不一致（影响定级，请先看）

以下为本次审查中**实测**到的源码树配置，与派发任务书给出的「运行时事实」冲突：

| 项 | 任务书 | 源码树实测（`/vol3/1000/code/movies/fpk/app/.env`） |
|---|---|---|
| 来源白名单 | `PAN_TRANSFER_SOURCES=123` | **`PAN_TRANSFER_SOURCES=123,xunlei`** |
| 迅雷链路 | `PAN_XL=0`（已废弃） | **`PAN_XL=1`** |
| 自动运行 | `SUBHUB_AUTO=0` | **`SUBHUB_AUTO=1`** |
| 候选截断 | 未提及 | `PAN_TOP_K=8` |

影响：
1. 若线上 `.env` 与源码树一致，则迅雷转存链路（`transfer_backends._copy_xl_group` / `_apply_xl` / `_try_cloud_fallbacks`）处于**启用**状态，本文 P2-5 从「潜伏」升级为**可达**。
2. 源码树 `.env` **未设置** `QBT_VPS_ENABLED` 与 `ARIA2_VPS_ENABLED`；`app/core/config.py:35`、`:52` 默认值均为 `"0"`，`app/services/qbt_vps.py:68-70`、`app/services/aria2_vps.py:56-57` 读同一默认值。因此在源码树配置下，订阅磁力兜底**完全不可用**：`app/services/magnet_download.py:264-268` 会直接落 `_fail_cd2_disabled`。
3. 任务书所述「磁力下载走本地 qBittorrent `192.168.1.170:8079`」在源码树中无对应实现：全仓 grep 无 `8079`；qbt 链路默认 RPC 为 `http://127.0.0.1:8091`（`app/core/config.py:41`），且经 SSH 投递到 VPS worker（`app/services/qbt_vps.py:190`）。
4. 运行进程（pid 1469639，`/vol1/@appdata/subhub/venv/bin/python … app.py`）的 `environ` 与其 `.env` 均无读取权限（Permission denied）。**线上实际配置值未实测**，上述结论仅对源码树成立。

---

## 1. P0（崩溃 / 数据丢失 / 安全）

**无。** 范围内未发现崩溃路径、不可恢复的数据丢失或安全问题。

---

## 2. P1（功能缺陷 / 竞态 / 泄漏）

### P1-1 `episodes.py:157-160` — 多候选目录排名用「吞异常」的宽松扫描，限流时选到空壳目录 → 整剧误判缺失 → 重复转存

- 证据：
  - `app/services/episodes.py:157-160`：`best` 循环用 `cnt = len(_scan_eps(fid))`，判据 `if best is None or cnt > best[0]`。
  - `app/services/episodes.py:202-205`：宽松版 `_scan_eps` 的 `try: fs = pan123._list_dir(folder_id) / except Exception: fs = []` —— 列举失败被吞成空目录。
  - `app/services/episodes.py:137-151`：候选集合可命中多个目录（精确名、去年份前缀、归一化前缀三种匹配都会 `cands.append`）。
  - `app/services/episodes.py:273-299`：`existing_episodes` 拿到 `resolve_show_dir` 的目录后做严格扫描；选中空壳目录时严格扫描合法返回空集，不会抛 `EpisodeScanError`。
- 触发条件：同一剧在分类下存在 ≥2 个候选目录（历史遗留空壳目录、别名目录、去年份前缀目录），且此刻 123 列表接口限流或网络抖动。
- 影响：所有候选 `cnt` 均为 0，`cnt > best[0]` 恒为假 → `best` 停在 `cands[0]`（可能是空壳目录）→ `existing_episodes` 返回空集 → `plan_puzzle`（`episodes.py:365-408`）与 `_apply_best`（`transfer.py:2559`）认为整剧缺失 → 整季重复转存。调用方另见 `transfer.py:1945`（`_move_picks_from_tmp`）。
- 未实测。

### P1-2 `transfer.py:2242-2280` / `transfer.py:1953-1974` — 集级去重快照在循环内不更新，同一分享内同集多版本会重复转存

- 证据：
  - `app/services/transfer.py:2206`：`target_eps = episodes._scan_eps_strict(tgt_id)` 在循环外取一次；`:2255-2256` 循环内 `if _k in target_eps: skipped`，**`target_eps` 从不更新**。
  - `app/services/transfer.py:2271`：只有文件名集合 `ex` 在成功后更新（`ex.add(final); ex.add(base)`）。
  - `app/services/transfer.py:1947` / `:1961-1962`：`_move_picks_from_tmp` 完全同型（`_tgt_eps` 循环前快照，循环内不更新）。
  - `app/services/transfer.py:1833`：`_transfer_share` 的 `picks = list(items.keys())` = 分享内**全部**文件，不做集号过滤、不去重。
- 触发条件：一个 123 分享内含同一集的多个版本（如 1080p 与 2160p 两个文件）。两者 `_k` 相同但 `want` 规范名不同（`_ep_newname` 含画质，`transfer.py:2223-2225`），因此 `_k in target_eps` 与 `base in ex / want in ex`（`:2257-2258`）两道检查都拦不住。
- 影响：同一集被转存两份。`pick_keys`（`:2254`）只记一次，`coverage_missing`（`:2303`）检测不到，`_ok_save`（`:2333`）仍为 True。
- 不受影响路径：自动订阅走 `plan_puzzle`（`episodes.py:365-408`）按 key 全局择优去重，picks 天然唯一；受影响的是手动整包 / 选择性转存（`app/api/subs_run.py:132`、`:142`）。
- 未实测。

### P1-3 `ranking.py:268` — 候选在标题匹配与打分**之前**就被 `topk` 截断，配合未排序候选源 → 漏转

- 证据：
  - `app/services/ranking.py:268`：`for c in (cands or [])[:max(0, int(topk))]`；标题不匹配在 `:280-283` 才判定，无 list 在 `:299` 判定。
  - `app/services/transfer.py:2493`：`topk = int(config.g("PAN_TOP_K", "8") or 8)`；`:2496` 传入 `rank_candidates`。
  - `app/services/transfer.py:645-716`：`_candidates` 返回**未排序**列表 —— jiaofu 结果在 `:688` 前插，其余保持 CloudSaver 原始顺序；`:713-715` 写入 `_CAND_CACHE` 的也是未注解原始副本。全程无任何排序或打分。
  - `app/services/transfer.py:2501-2519`：`valid` 为空即返回 `source_error_result`（12h 级退避，`transfer.py:1612`）。
- 触发条件：`PAN_TOP_K=8`（源码树实测值），且候选列表前 8 条恰好都是标题不匹配或空分享。
- 影响：第 9 条及之后即使存在有效候选也永不被评估 → 订阅被判「123 无可用源」并进入 12 小时退避 → 漏转。
- 未实测。

### P1-4 `substat.py:351-360` — 绝对集号重映射排在季号过滤之后，扁平存放的长篇会被过滤成空集 → 误判整季缺失

- 证据：
  - `app/services/substat.py:352`：`ex = {(a, b) for (a, b) in ex if int(a) == want_season}`。
  - `app/services/substat.py:353-360`：绝对集号重映射（`min(nums) > max(exp_nums)` 且连续时映射到 `1..k`）在过滤**之后**执行。
  - `app/services/episodes.py:184`、`:219`：`_add` 对无季标记的文件用 `fb_season`（默认 1）兜底，扁平目录（无 `Season N/` 子目录）下的文件全部记成 season 1。
- 触发条件：长篇剧集在库内扁平存放且使用全剧绝对集号（如 E1156–E1180），同时订阅锁定 `want_season > 0`。
- 影响：`ex` 被 `:352` 过滤成空集 → `:358` 的重映射不可达 → `missing_set = expected_set`（`:385`）→ 订阅卡片与判缺都认为整季缺失 → 重复转存。
- 未实测。

### P1-5 `transfer.py:2714-2744` + `api/subs_run.py:116-150` — 手动转存入口无锁、无租约、无跨进程互斥 → 并发重复提交

- 证据：
  - `app/services/transfer.py:2714-2744`：`_run_selective_transfer` 与 `_run_share_transfer`（`:1839-1866`）均**不调用** `_sub_lock`（`:320-329`）、不调用 `db.claim_pan_sub_run`（对比 `_run_pan` `:1349-1354`）、不做目标目录级互斥。
  - `app/api/subs_run.py:116-150`：`_h_transfer` 只做参数校验与预建 job 行，直接 `_submit_run`。
  - `app/api/subs.py:87-101`：`_submit_run` 的按 `sid` 活跃去重需要显式 `sid` kwarg，这两条路径不传 → 去重不生效，只剩队列/配额上限。
  - `app/services/transfer.py:2205-2206`：去重所依赖的 `ex` / `target_eps` 是**进入循环前**的快照。
  - `app/services/transfer.py:1761-1763`：`_ledger` 文档明确「台账只做审计/跨分类查重，跳过的判定仍以目标目录 stat 为准」→ 不构成第二道防线。
- 触发条件：两个并发请求（用户重复点击 / 多标签页 / 调度器与手动同时触发）指向同一分类 + 同一剧目录。
- 影响：双方都在对方写入前完成快照 → 同一集被转存两次。
- 未实测。

### P1-6 `sub_magnet.py:460-464` → `magnet_download.py:233` — 默认 qBittorrent 分支丢弃 `show_dir` / `season` / `name_map` / `pack`

- 证据：
  - `app/services/sub_magnet.py:460-464`：`magnet_download.run_job(child, magnet, title, category, show_dir=show_dir, season=…, episode=…, name_map=name_map or None, pack=bool(m.get("pack")))`。
  - `app/services/magnet_download.py:155-156`：`run_job` 签名确实接收这五个参数，文档 `:158-164` 说明其用途（覆盖剧目录名、整季包逐文件重命名映射）。
  - `app/services/magnet_download.py:221-235`：默认 qBittorrent 分支在 `:233` 只调 `qbt_vps.run_job(jid, url, name, category, dry_run=dry_run, cancel=cancel)`。
  - `app/services/qbt_vps.py:390`：`def run_job(job_id, url, name, category, dry_run=False, cancel=None)` —— 无这五个参数；全文 grep 无 `show_dir` / `name_map` / `pack`。
  - 仅 aria2 分支使用它们：`magnet_download.py:187-189`（`_override_plan` + `pack`）、`:203-206`（`name_map` / `pack`）。
- 触发条件：`QBT_VPS_ENABLED=1` 且 `ARIA2_VPS_ENABLED=0`（`magnet_download.py:177` aria2 优先，`:221` qbt 兜底）。注意源码树 `.env` 未设这两键，默认均为 0（见 §0）。
- 影响：整季包文件按种子原名落到按磁力标题推导的目录，可能新建平行剧目录且不做 `SxxExx` 规范化 → 后续 `episodes.existing_episodes` 扫不到 → 订阅反复误判缺集并重复投递磁力。
- 未实测。

### P1-7 `library.py:62-63` — 剧名子串包含匹配且只取第一个命中 → 命中错剧 → 漏转

- 证据：
  - `app/services/library.py:60-63`：`if nn == nt: return path`（精确）；否则 `if (nt in nn or nn in nt) and best is None: best = path` —— **子串包含 + 只保留第一个命中**。
  - `app/services/library.py:28-47`：`_series_dirs` 遍历顺序取决于 `os.listdir`，不确定。
  - `app/services/downloader.py:269-274`：`library.scan(title or name or top_name)` 的结果被当作「本地媒体库已存在的集」写入 `_lib_set`，用于跳过下载。
  - `app/api/downloads.py:200`：同源调用 `library.scan(file_title)`。
- 触发条件：下载标题是库内某剧名的子串或超串（如「梦」对「云深不知梦」），且库内无精确同名目录。
- 影响：`_lib_set` 装入**另一部剧**的 (季,集) → 真实缺失的集被判为「已存在」而跳过 → 漏转。命中结果还随 `os.listdir` 顺序漂移。
- 未实测。

### P1-8 `normalize.py:763-778` — 空旧目录回收依赖会静默返回 `[]` 的列举，限流时把仍含文件的目录整体移入回收站

- 证据：
  - `app/integrations/pan123.py:384`：`_list_dir` 全部失败时 `raise RuntimeError(last_err or "列目录失败")` —— **不返回空列表**（`:319-324` 注释明确说明半截/空列表会让已有集数被低估）。
  - `app/services/normalize.py:421-425`：`_pan_items` 自己 `try/except` 吞掉该异常，**返回 `[]`**。
  - `app/services/normalize.py:765-776`：
    - `:769` `if not _pan_items(sub_id):` → `:772` `pan123.trash_item(sub)`
    - `:773` `if not _pan_items(old_id):` → `:776` `pan123.trash_item(old_item)`
  - `app/services/normalize.py:777-778`：整块被 `except Exception: pass` 包住，**无日志**。
  - `app/services/normalize.py:729-731`：移动失败的文件会留在旧目录里。
- 触发条件：整理过程中 123 限流或网络抖动（`_list_dir` 三次重试全失败），且旧目录里恰好残留移动/改名失败的文件。
- 影响：残留文件所在的旧季子目录 / 旧剧目录被整体移入 123 回收站，且无任何日志或告警。可从回收站手动恢复，故列 P1 而非 P0；但若无人工介入并清空回收站即为永久丢失。
- 未实测。

---

## 3. P2（可维护性 / 影响受限的缺陷）

### P2-1 `transfer.py:2521-2523` — `PAN_SCAN_SINGLE` 放宽是死配置
`valid` 已被 `rank_candidates`（`:2496` → `ranking.py:268`）截断到 `PAN_TOP_K`=8，`valid[:n_scan]` 永远取不到第 9 条以后，`PAN_SCAN_SINGLE`（默认 24）不生效。

### P2-2 `transfer_plan.py:15-19` — 预演缓存键漏掉 `quality` / `keyword` / `enabled`
`_plan_key` 只含 `id|name|category|media_type|season|tmdb_id`。订阅改清晰度后，预演在 TTL（`PAN_PLAN_TTL` 默认 900，`:22-27`）内仍返回旧结果。

### P2-3 `transfer_plan.py:84-85` — 瞬时失败态也被缓存 900 秒
除 `preparing` 外所有终态一律 `_plan_store`。`source_error` / `no_source` 等瞬时失败会被缓存，上游恢复后预演仍返回旧失败结果（注释说明是为修复 noepisode 无限转圈）。

### P2-4 `naming.py:68-91` — `_cd2_list_dirs` 失败只告警并返回 `[]`，与同文件 `_cd2_list_dirs2` 口径不一致
`_cd2_list_dirs2`（`:38-65`）返回 `(dirs, err)` 供调用方显式失败；`_cd2_list_dirs`（`:78-84`）失败仅 `log.warn` 返回 `[]`。调用点 `transfer_backends.py:237` 与 `:474` 在拿到 `[]` 时会走到 `cd2.create_folder`（`:263-265` / `:485`）**新建重复剧目录**并把全部 picks 复制进去。现网若白名单只含 123 则不可达（见 §0，源码树实测含 xunlei）。

### P2-5 `transfer.py:307-310` — `_transfer_sources()` 空值回退 `"123,xunlei"`
与 `app/core/config.py:8-11` 注释「迅雷链路已废弃，默认值不再带上 xunlei」矛盾：`PAN_TRANSFER_SOURCES` 被清空时会重新放开迅雷。

### P2-6 `library_audit.py:134-158` — 列举失败被吞成「0 个文件」
`_collect_files` 在 `:137-140` 把 `pan123._list_dir` 异常 `log.err` 后 `return out`（空列表），该剧在审计里表现为 0 文件，`missing_episode` 统计虚高（不产生写操作）。

### P2-7 `library_audit.py:745` / `:751` / `:755` — `limit` 只截断 `items`，`summary` 用全量
`items` 是分页子集而 `_summary(entries)` 用全量 entries，前端并排展示 `summary.total` 与 `items` 长度会不一致。

### P2-8 `library_audit.py:432-443` — 特别篇（S00）不进 `expected`，会被算成 `extra_episode`
`_expected_pairs` 在 `:440-441` 跳过 `season_number <= 0`；库内 S00E04 与 TMDB 特别篇并存时进 `extra_set`（`:509`、`:512-513`），产生噪声。

### P2-9 `episodes.py:415-456` — `local_strm_existing` 缺非 SxxExx 回退
只认 `eps_from_filename`，缺 `substat._strm_existing`（`substat.py:140-148`）里的非 SxxExx 回退。`existing_fast`（`:476-514`）在 `strs == drive` 时直接信任快照（`:501-502`），两源都漏掉非 SxxExx 文件时会漏判已存在集。仅 `transfer_backends.py:269`、`:522`、`:917`（xl / ali / quark）调用。

### P2-10 `sub_magnet.py:95-100` — `_item_season` 用 `or` 吞掉 Season 0
`iseason or int(season_no or 1)`，与 `episodes.py:184`、`:216` 及 `normalize.py:685` 已统一改用的 `_season_or_none` + `is not None` 口径不一致。

### P2-11 `sub_magnet.py:378-379` — `covered` 排序键依赖 label 固定 6 字符
`lambda x: (int(x[1:3]), int(x[4:6]))` 假定 label 恒为 `SxxExx`；集号 ≥100 时 `x[4:6]` 截错。

### P2-12 `magnet_download.py:81` — `_aria2_plan` 用 `_nz._parse_season(raw) or 1` 吞掉 Season 0
同 P2-10 的口径问题。

### P2-13 `normalize.py:204` — `folder_season` 继承分支是死代码
`(_parse_season(nm) if _parse_season(nm) is not None else folder_season)` 中 `_parse_season`（`:57-67`）永不返回 `None`，三元条件恒真。无季标记子目录下的文件恒被算成 season 1。唯一生产调用点 `app/api/subs.py:797` 且 `apply=False`，只影响预演展示。

### P2-14 `normalize.py:529-575` — `_collect_sidecar_plans` 同集多目录只保留首个 new_stem
按 (季,集) 跨目录 `setdefault`，同集分散在多个目录时其余 sidecar 不改名。

### P2-15 `library.py:84` / `:87-90` — Season 0 被吞 + 兜底取首个数字
`:84` `sn = int(s or base_season or 1)` 把 Season 0 吞成 `base_season`/1；`:87-90` 兜底用 `re.search(r"(?:^|[^0-9])(\d{1,4})(?:[^0-9]|$)", fn)` 取文件名首个数字，无 SxxExx 的 strm（如 `Show.2019.01.strm`）会把年份当集号。

### P2-16 `library_apply.py:84-92` — manifest 每条 op 全量重写并 fsync
`_record` 每条 op 都重写整份 manifest（`:89`），1200 文件批次（`_MAX_FILES_SINGLE` `:28`）下是 O(n²) 写盘量。

### P2-17 `transfer.py:864` / `:912` / `:968` + `transfer_backends.py:505` — `missing` 字段语义为「本次覆盖」而非「仍缺」
`"missing": _cov` / `"missing_count": len(_cov)` 复用 `covered` 语义，与 `still_missing` 分离。调用方按字面理解「missing = 仍缺」会误读。

### P2-18 `match.py:110` + `match.py:25` — 中文单字切分使长标题难过 `title_match >= 0.3`
`_tokens` 对中文按单字切，长标题 jaccard 会掉到阈值以下。`PAN_MATCH_SHADOW` 默认 1（`transfer.py:440-500`）时只注解不生效，故影响受限。

---

## 4. 已确认无问题

以下模块/路径经通读或交叉核对，未发现范围内缺陷：

- `app/services/episodes.py` 的季号继承：`_scan_eps`（`:213-217`）与 `_add`（`:180-186`）均用 `_season_or_none` + `is not None`，未用 `or 1` 吞 Season 0。
- `app/services/episodes.py:273-299` `existing_episodes`：两次严格扫描取并集，两次全失败抛 `EpisodeScanError`（已知修复项，未回归）。
- `app/services/episodes.py:365-408` `plan_puzzle`：按 key 全局择优，`_pair` 保证 picks / episodes 一一对应；自动订阅路径的 picks 天然按 key 唯一。
- `app/services/episodes.py:307-333` `plan_missing`：全仓 grep 唯一命中是定义本身（死代码），其 picks 不去重不会在生产触发。
- `app/integrations/pan123.py:316-384` `_list_dir`：整目录重试、翻页、限流退避、失败抛 `RuntimeError`，不返回半截列表。
- `app/services/library_apply.py:312-323` 空目录清理：`p._list_dir` 失败会抛异常并被 `:324` 的 `except Exception` 捕获、只记 error，**不会**误回收目录（与 `normalize.py` 的 `_pan_items` 不同）。
- `app/services/library_apply.py:63-68` / `:461-475` / `:478-534`：manifest_id 正则校验、非阻塞锁、rollback 标 `rollback_partial`（已知修复项，未回归）。
- `app/services/library_audit.py:249-252` / `:552-606`：同集 size 全 0 不判重复、跨分类标 `parallel_versions`（已知修复项，未回归）。
- `app/services/sub_magnet.py:276-281`：`existing_episodes` 异常时 `return None`（不当作库内为空），`plan_for_sub` 的清晰度上限（`:297-298`）与 `MAGNET_MAX_PACK_GB` 体积上限（`:300-303`）均生效。
- `app/services/transfer.py:2204-2210` / `:1944-1951`：目标目录列举失败即中止并 `retry: True`（已知修复项，未回归）。
- `app/services/transfer.py:440-500` / `:719-775`：`PAN_MATCH_SHADOW` / `PAN_RULE_SHADOW` 默认 1，match 与 rulesets 只注解不剔除。
- `app/services/transfer.py:1310-1400` `_run_pan`：`_sub_lock` 非阻塞抢锁、`db.claim_pan_sub_run` fail-closed、孤儿标记 2× 上限清理、心跳线程 60s。
- `app/services/ranking.py:106-108` / `:186`：未知分辨率给中性档 3（已知修复项）；`prefer_quality == "auto"` 时跳过清晰度加权；订阅 `quality` 在 API 层被规范化到 `{"2160p","1080p","auto"}`（`app/api/subs.py:641-643`、`:751-752`、`:901-903`），`"any"`/`"all"` 不可达。
- `app/services/metainfo.py`（260 行）、`app/services/rulesets.py`（224 行）、`app/services/magnet_search.py`（327 行）、`app/services/transfer_plan.py` 落盘原子性（`:101-104` tmp + `os.replace`）：通读未发现范围内缺陷。

---

## 5. 建议修复顺序（供 Lead 参考，本次未改动任何代码）

1. **P1-1**（`episodes.py:157-160`）：多候选排名改用 `_scan_eps_strict`，任一候选扫描失败即抛 `EpisodeScanError` 中止，而不是回落到 `cands[0]`。
2. **P1-8**（`normalize.py:763-778`）：`_pan_items` 改为不吞异常（或改用 `pan123._list_dir` 直接调用），空目录回收前必须确认列举成功；`except Exception: pass` 至少落 `log.err`。
3. **P1-2**（`transfer.py:2242-2280` / `:1953-1974`）：循环内成功转存/移动后同步 `target_eps.add(_k)` / `_tgt_eps.add(_k)`。
4. **P1-5**（`transfer.py:2714-2744`）：手动转存入口补目标目录级互斥（至少进程内 `(category, target_name)` 锁），或复用 `_sub_lock` 语义。
5. **P1-3**（`ranking.py:268`）：把 `topk` 截断移到标题匹配与打分之后，或对 `_candidates` 输出先做粗排。
6. **P1-4**（`substat.py:351-360`）：绝对集号重映射应在季号过滤之前执行，或对「过滤后为空但过滤前非空」的情形再走一次重映射。
7. **P1-6**（`magnet_download.py:233`）：`qbt_vps.run_job` 补 `show_dir` / `season` / `episode` / `name_map` / `pack` 参数，或在 qbt 分支显式落 `name_map` 重命名。
8. **P1-7**（`library.py:62-63`）：子串匹配加最小长度与唯一性约束（多于一个命中即返回 None），避免命中错剧。

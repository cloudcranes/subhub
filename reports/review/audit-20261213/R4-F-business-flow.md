# SubHub R4 审查 · 维度 R4-F：业务链路端到端（只读）

## 范围与方法

- 基线：HEAD `8fbefbf`（R3 修复区间 `8ba1cb5..8fbefbf`，live 2.32.3）。源码根 `/vol3/1000/code/movies/fpk/app`。
- 方法：先按能力选择要求读 `<available_skills>`（`ov-experience-memory`）与已装 MCP（OpenViking），检索到 `viking://user/Alanmaster/memories/entities/软件维护/subhub_audit_round3.md`（R3 维度与 P0 索引）与 `experiences/云端媒体补集.md`；随后纯静态读码。**未执行脚本、未发起网盘/网络请求、未写文件、未构建、未部署**。
- 覆盖：`services/{episodes,normalize,ranking,guards,transfer,transfer_backends,sub_magnet,magnet_search,strm,substat,library,library_audit,tmdb,match,metainfo,naming,transfer_plan}.py`、`core/{categories,config}.py`、`integrations/pan123.py`、`api/{subs,downloads,library}.py`。
- 证据等级：`[已核实]` 亲自读码确认；`[静态推断]` 未运行验证。
- 结果：**P0 × 2、P1 × 12、P2 × 19（33 条）**；已知暂缓项（F-P2-2/3/12、D2-P2-14/7/17）未重报。

---

## P0

### P0-1 「本地 strm 已存在集」在电影/自定义分类下恒为空，`existing_fast` 退化为信任「目标顶层文件名快照」

- 位置：`services/episodes.py:434-442`（`local_strm_existing` 的 `cat = str(category or "").strip("/"); cdir = os.path.join(root, cat)`）、`services/episodes.py:525-531`（`existing_fast` 的 `if strs is None: if drive_known: return drive if drive else set(existing_episodes(...))`）。
- 触发：分类为 `华语电影/外语电影/动画电影`（`categories.rel` → `电影/<分类>`，`core/categories.py:98-103`）或任何自定义分类；`strm.py:56-58`、`substat.py:92-96` 都按 `rel` 拼路径，只有 `local_strm_existing` 直接拼 `STRM_ROOT/<category>` → `os.listdir` 抛异常 → 返回 None（439-442）→ `existing_fast` 恒走 `strs is None`。此时 `drive` 只由**目标目录顶层**文件名构造（`transfer_backends.py:287/557/956`），reorganize 后文件在 `Season N/` → 正常为空 → 回落 `existing_episodes`（正确，仅多一次全量扫描）。**危险分支**：顶层存在任何含 SxxExx 的文件（上次 reorganize 中断/失败、手动放文件、旧命名未整理）→ `drive` 非空 → `return drive` → 残缺快照当完整库。
- 后果：漏判缺集 → 重复转存整季/漏补；`_alert_strm_diff`（`episodes.py:493-507`）永不触发。
- 等级：代码路径 `[已核实]`；后果 `[静态推断]`。
- 修法：①`local_strm_existing` 改用 `categories.rel` + 剥 `EMBY/`（与 `strm._strm_dir_for:56-58` 抽公共 helper）；②`drive_known` 分支改为「顶层只要有子目录就一律回源」，仅顶层纯文件时信任 `drive`。

### P0-2 123 原生路径「写入目录」与「去重扫描目录」可能不是同一个目录

- 位置：`services/transfer.py:2128-2139`（简单前缀规则选出 `tgt_path`/`picked_name`）→ `:2175-2177`（`resolve_show_dir_multi` + `_scan_eps_strict(_tid)` 得 `_tgt_eps`）→ `:2197`（`cd2.move_file([src], tgt_path)`）。
- 触发：库内目录名与 `picked_name` 不完全一致但被 `resolve_show_dir_multi`（`episodes.py:119-172`：别名组、`_norm_key` 归一前缀、多候选取 `len(_scan_eps)` 最大）命中，如 `剧名-别名 (2024)`、`剧名 动画版`。
- 后果：`_tgt_eps` 与写入目录不符 → 已在 `tgt_path` 的集被跳过（漏转存→缺集），或 `tgt_path` 里没有的集被搬入（重复集）；均不报错，台账照记 `moved`。
- 等级：`[静态推断]`。
- 修法：`_tid` 为空或 `_tnm != picked_name` 时直接对 `tgt_path` 的 folder id 跑 `_scan_eps_strict`；`picked_name` 统一成 `_tnm` 后再落台账（`:2213-2222`）。

---

## P1

### P1-1 `sub_magnet._pack_files` 的 `(0, ep)` 兜底被「指定季」订阅整包丢弃

- 位置：`services/sub_magnet.py:166-176`、`services/sub_magnet.py:331-332`（`if season_no > 0 and int(s) != season_no: continue`）、`:386/389/397/399`。
- 触发：订阅 `season > 0`，整季包内层文件名无 SxxExx（`第N集`/`EP01`/裸数字）。
- 后果：兜底条目全被过滤 → 整包判不可用 → 退化逐集磁力；`season_no == 0` 时则落库成 `S00Exx` 特别篇目录。
- 等级：过滤逻辑 `[已核实]`；落库后果 `[静态推断]`。
- 修法：兜底季号用 `season_no or 1`（对齐 `episodes._add:180-197`）；或过滤改 `int(s) not in (0, season_no)`。

### P1-2 `(0, ep)` 与 `_ex_pairs` 的 `(default_season or 1, ep)` 键不等 → 重复下载

- 位置：`services/sub_magnet.py:81-92` 对比 `:166-176`。触发：`season_no == 0`，库内 `(1,e)` vs 候选 `(0,e)`。后果：已存在集判缺集 → 重复下载。`[静态推断]`。修法：两侧统一季号。

### P1-3 `ranking._ep_num` 无年份/坏数字过滤，同一文件两模块解析出不同 `(s,e)`

- 位置：`services/ranking.py:111-125`（含 `[\[\(【]\s*(\d{1,4})\s*[\]\)】]`，**无 `_EP_BAD_NUMS`、无 1900-2099 排除**）对比 `services/normalize.py:125-165`、`services/episodes.py:355-370`。
- 触发：`名侦探柯南 (1996) - 01.mkv`、`[2024] 01.mkv`、`Show (1996).mkv`。
- 后果：`_se_ep` 得 `(0,1996)`，`_leaf_key` 得 `(1,1)`；`ranking.features`（`:183-190`）`episodes` 与 `score(pref="completeness")` 失真（两文件同解析成 1996 会塌成 1 集）。
- 等级：正则与口径 `[已核实]`；影响幅度 `[静态推断]`。
- 修法：`_ep_num` 复用 `normalize._parse_episode`。

### P1-4 `ranking._se_ep` 的 `(0,e)` 与真实 S00 特别篇不可区分，且与 `eps_from_filename` 口径不一致

- 位置：`services/ranking.py:127-143` 对比 `services/episodes.py:37-58`。触发：同候选里既有 `01.mkv` 又有 `S00E01.mkv`。后果：两者当同一集去重 → `episodes` 少算 → completeness 偏低。`[静态推断]`。修法：无季号兜底改 `(1,e)` 或键加 `has_season` 位。

### P1-5 123 原生路径季号与 `_leaf_key` 只吃 basename，父目录季号丢失

- 位置：`services/transfer.py:2147-2160`（`_want_name(base)`，`:2154` `season = _season_for(picked_name, base)` **未传 rel**）、`:2188`（`_leaf_key({"name": want or base})`）；`_season_for(..., rel=None)` 定义 `:1808-1819` 明确支持 rel；`:2155`/`:2452` 的 `season = 0 if season is None else season` 为死代码。
- 触发：分享树 `Season 2/01.mkv` 或 `第二季/01.mkv`。
- 后果：生成 `S01E01`、`_leaf_key` 得 `(1,1)` → 与库内 `(2,1)` 不等 → 判缺集重复转存；即便成功，`reorganize_show`（`normalize.py:694-703`）也归入 Season 1。
- 等级：`[已核实]`。修法：两处都传 `rel`；删死代码。

### P1-6 三个后端目标目录解析规则不一致 → 重复目录

- 位置：xl `services/transfer_backends.py:240-284`（`last_cd2_error()` 检查 → 精确 → `resolve_show_dir_multi` 267 → 前缀含 `-`/`－`/`—` 276-279）；ali `:498-521`（**只做精确 + `base_tn` 前缀**，不调 `resolve_show_dir_multi`、不含 `-`/`—`）；123 原生 `services/transfer.py:2122-2139`（`_cd2_list_dirs2` 取 `_derr` 后**只做精确 + `base` 前缀**）。
- 触发：库内目录 `剧名-别名 (2024)`、`剧名 动画版`。
- 后果：123 原生/ali 新建重复目录而 xl 复用；`startswith(base+" ")` 把 `剧名 动画版` 当目标 → 污染并行版本；台账按目录实际名落库（`:2213-2222`）导致 `picked_name` 漂移。
- 等级：三处对比 `[已核实]`；后果 `[静态推断]`。修法：抽单一 `resolve_target_dir()` 三后端共用；`startswith(base+" ")` 加年份/版本词白名单。

### P1-7 `guards.cross_dir_dupes`（F-3）跨季同名误去重 + 电影层级不匹配 + 列举失败静默放行

- 位置：`services/guards.py`（`_targets` 只下探 2 层 EMBY→分类→剧；`_scan` 顶层 + 一层 `Season N/`；**任何异常 `except: return set()`，且不检查 `status != "0"`**）；调用方 `services/transfer.py:2168/2197`、`services/transfer_backends.py:293/294`。
- 触发：其它分类存在 `Season 1/01.mkv` 与 `Season 2/01.mkv`（`wanted` 是纯 basename）；或 CD2 token 失效。
- 后果：①跨季同名 → 误判重复 → **该集永不转存（丢集）**；②电影 3 级（`EMBY/电影/{华语电影,…}`），第 2 层拿到 `华语电影` → 电影跨分类去重永不命中（漏去重，不丢集）；③CD2 鉴权失效被当「无重复」放行，与 xl/ali「枚举失败即中止」相反。
- 等级：代码 `[已核实]`；触发面 `[静态推断]`。修法：`_scan` 带季号并用 `episodes._leaf_key` 比较；`_dirs` 按 `categories.rel` 逐级下探；`status != "0"` 抛错/返回 None。

### P1-8 `reorganize_show` 收集阶段仍用宽松列举，F-2 只覆盖了删除判定

- 位置：`services/normalize.py:632`（`cat_items = _pan_items(cat_id)`）、`:690-693`（`_pan_collect` → `_pan_items`：`try: pan123._list_dir(...) or [] / except Exception: return []`，**不查 `last_list_truncated()`、无日志**）；仅空目录回收 `:783-802` 用 `_pan_items_strict`。
- 触发：123 限流 / 翻页截断（`_list_dir` 默认 `max_pages=40, page_size=500`，`integrations/pan123.py:344-353` 的 `_LAST_TRUNCATED` 置位但无人查）/ 网络抖动。
- 后果：某季子目录列举失败 → 零文件进 plans → 静默漏整理、残留旧目录、`total==0` 报「无可整理文件」（`:804-807`）；分类列表截断 → `target_item` 找不到 → 走 `pan123.rename(old_id, show)` 或 `new_id = old_id` → 重复目录未合并。**全程无错误日志**。
- 等级：`[已核实]`。修法：分类列举与 `_pan_collect` 全改 `_pan_items_strict`，或 `_pan_items` 内查截断并 `log.err` + 上抛。

### P1-9 `library_audit` 从不检查 `last_list_truncated()` → 截断被当成缺集

- 位置：`services/library_audit.py:129-163`（只 `log.err("library.audit.list", e, folder_id)` 并累积 `_err`，**无截断检查**）对比 `integrations/pan123.py:344-353/356-422`。
- 触发：某剧目录文件数 > `40×500 = 20000`，或单页返回不足但未到底。
- 后果：截断当完整目录 → `missing_episode` 误报 → 错误补缺/重复转存。
- 等级：代码 `[已核实]`；触发面 `[静态推断]`。修法：每层列举后查截断并置 `scan_error=True`（走 `evaluate_entry` 约 `:512-515` 的早返回分支）。

### P1-10 `strm.trigger_and_wait` 的 `before` 采样晚于自动 webhook → 恒判失败并白等 300s

- 位置：`services/strm.py` `trigger_and_wait`（`before = _strm_count_for(...)` 紧接 `resp = trigger(...)`；判据 `if after > before and _has_strm(...)`；默认 `STRM_WAIT_TIMEOUT=300`）。
- 触发：SmartStrm 已由 CloudDrive2 webhook 在 `cd2.move_file`/`upload` 阶段自动生成 strm。
- 后果：`before` 已含新增 → `after == before` → 恒判失败并等满 300s → `strm_failed` → 订阅判 partial/失败。
- 等级：`[静态推断]`（未实测）。修法：补「本次 `moved` 文件名在 strm 目录中已存在」判定；或 `before` 采样提前到 `move_file` 之前。

### P1-11 `match._title_match` 包含判定方向写反

- 位置：`services/match.py:51-63`（`tn = _norm_title_ws(title)`，而 `title = mi.get("title")` 是**候选标题**，`:87/111`；`_one(cand)` 里 `if use_sub and tn in _norm_title_ws(cand): return 1.0`，`cand` 是订阅 name/keyword）、`:143`（`title_match >= 0.3`）；唯一调用点 `services/transfer.py:456-515`（默认 `SHADOW=1`/`STRICT=0`/`DROP=0` 只注解）。
- 触发：开 `PAN_MATCH_SHADOW=0` + `PAN_MATCH_STRICT=1`。
- 后果：(a) 候选标题是订阅名短片段（订阅「斗罗大陆」+ 候选标题「大陆」，`len>=2` 且非 `_TITLE_NOISE_RE` 词）→ 拿 1.0 → `passed=True` → 严格模式下误转存无关剧；(b) 订阅名被候选标题包含（注释 D2-P2-18 想修的稀释）拿不到 1.0。
- 等级：`[已核实]`。修法：改成 `name_norm in cand_norm`（保留对候选标题的噪声过滤），或双向包含都给 1.0。

### P1-12 `PAN_TRANSFER_SOURCES` 默认值两处口径相反 + 白名单关闭时无任何 `*_note`

- 位置：`services/transfer.py:305-313`（空值回退 `"123"`）、`core/config.py:12`（默认 `"123"`）、`services/transfer.py:315-319`、`services/transfer_backends.py:41-45/402-411/696`、`services/transfer.py:1011/1034/1057`（`if miss and _X_enabled()`）、`api/downloads.py:41`（默认 `"123,xunlei"`）。
- 触发：默认配置。
- 后果：夸克/阿里/迅雷被 `_src_allowed` 全关 → 三段补缺整段跳过 → **无任何 `*_note`** → 用户只看到「仍缺 N 集」；同时 `api/downloads.py:41` 认为迅雷可用会下发迅雷任务，口径相反。
- 等级：`[已核实]`。修法：两处共用同一默认值与解析函数；跳过时写 `*_note="白名单未包含 X"`。

---

## P2

1. **F-P2-9 的 `*_note` 是假修复** — `services/transfer.py:1010/1027/1029/1033`（`quark_note`）、`:1034/1049/1052`（`xl_note`+`xl_slots`）、`:1057/1072/1075`（`ali_note`）只在 `_plan_compute`（`:846`）的 plan msg（`:1087`）汇总；正式执行走 `_transfer(apply=True)` → `_apply_best`（`:2630+`），其 `msg` 自成一套，**不含 plan msg** → 只在预演（`:1128`）可见。`[已核实]`。修法：`_apply_best` 复用 plan notes 或单独落 job detail/`add_notif`。
2. **`library_audit._CACHE` 未真正更新** — `services/library_audit.py:672`、`:694` 的 `with _LOCK: _CACHE = {...}` 缺 `global`（模块级声明在 `:701`）→ 只绑定局部名。后果：`save_audit`（`api/library.py:92`）/`recheck_audit`（`:95/103`）后 `audit_library(refresh=False)` 在 TTL 600s 内仍返回旧缓存。`load_audit()` 走磁盘，列表接口不受影响。`[已核实]`。
3. **`library.scan` 数字兜底取错集号** — `services/library.py:121-123`（有季标记但无 SxxExx 时 `int(_digits[-1])`）、`:125-130`（无季标记取首个数字）。`「李熊猫 E01 2160p.Panda.(mp4).strm」` 取到画质/`mp4` 数字；`「86版西游记 E03.strm」` 记成 E86。仅被 `downloader.py:265-266`、`api/downloads.py:223` 消费（不参与 library_audit）。`[已核实]`。修法：优先 `normalize._parse_episode`/`_parse_episode_range`，排除 1900-2099 与画质 token。
4. **「集号解析」四处口径各不相同** — `episodes.eps_from_filename`（`services/episodes.py:37-58`，只认 SxxExx/区间，跨度>60 退回单集，不看父目录季号）、`ranking._se_ep`（`ranking.py:127-143`）、`substat._strm_existing`（`substat.py:148-152`）、`episodes.local_strm_existing`（`episodes.py:477-486`）。应统一为一个函数。`[已核实]`。
5. **`resolve_show_dir_multi` 用宽松版 `_scan_eps` 选目录** — `services/episodes.py:119-172` 按 `len(_scan_eps(fid))` 取最大，而 `_scan_eps`（`:200-239`）把 `_list_dir` 异常吞成 `fs=[]`（`:213-216`），仅 `last_list_truncated()` 时抛错（`:218-224`）→ 截断/失败目录集数被低估，可能选错目标目录。`existing_episodes`（`:292-318`）用 strict 两轮并集，调用方 `sub_magnet.py:301-305`、`transfer.py:2172-2181` 都能正确中止，**这条链路无问题**。`[已核实]`。
6. **`library_audit` 电影分类硬编码** — `services/library_audit.py:201-305` 的 `kind = "movie" if cat in _MOVIE_CATS else "tv"`，`_MOVIE_CATS = {"华语电影","外语电影","动画电影"}` 与 `core/categories.py:20-31` 的 `DEFAULT_PATHS` 耦合；自定义电影分类被当 tv 审 → 电影豁免（`:165-198`/`:472-570`）失效，报 `unparsed_file`/`flat_files`。`[已核实]`。
7. **tmdb `max_ep` 对空洞季/特别篇仍错** — `services/tmdb.py:509`（`_val = max_ep if max_ep > 0 else aired`）、`:513-552`（`_cap_unaired` 只对「正在更新的最新一季」生效）。空洞季（E01-E10 但 E05 未播）会把 E10 计入 expected；season 0 在多季剧里永远不是 `last_sn` → expected 保留 TMDB 全量 `episode_count` → 特别篇误报缺集。`[已核实]` 代码；`[静态推断]` 触发面。修法：`_aired_count` 同时返回 `aired` 与 `max_ep`，按已播集合是否连续选择；season 0 单独按 `_season_started` 处理。
8. **magnet_search 的 `partial`/`errors` 无人消费** — `services/magnet_search.py:328-329`（`partial = bool(errors) or not items`，非 partial 才写缓存）下游唯一同名键是 `services/sub_magnet.py:571` 的 `"partial": bool(moved_labels) and bool(errors)`（语义完全不同）→ 源超时/失败对用户不可见。`[已核实]`。修法：`errors`/`sources` 写进 plan msg 或 `add_notif`。
9. **两个「本地已有哪些集」路径口径不同** — `services/substat.py:84-158`（`categories.rel` + 剥 `EMBY/` + `os.walk` 全递归，季号 `normalize._season_or_none(os.path.basename(_dp))`，取 strm 最多目录，全 0 返回 None）对比 `services/episodes.py:434-490`（`STRM_ROOT/<category>` + `os.walk`，候选靠前缀匹配）。`existing_fast` 用后者、`substat` 用前者 → 可能给出不同集合。`[已核实]`。
10. **`_dir_lock` key 含 `share_code`，与 docstring 矛盾** — `services/transfer.py:334-346`（key = `category|target_name|share_code`，docstring `:335-339` 声称「按分类+目标剧名互斥」）；`target_name` 写法差异（「剧名」vs「剧名 (2024)」）同样裂锁 → 同一分类同一剧名的两个不同分享拿不到同一把锁 → 并发写同一目标目录不受保护（半套/覆盖）。`[已核实]` 代码+docstring 矛盾；并发后果 `[静态推断]`。修法：key 去 `share_code`，`target_name` 去年份括号归一。
11. **C-2 终态保护未覆盖订阅调度路径** — `services/transfer.py:1942-1963`（`_final_job_status` 的 timeout/stopped 保护）只被 `_run_share_transfer_impl`（`:2090-2094`）与 `_run_selective_transfer_impl`（`:3013-3019`）调用；`_run_pan` 直接 `db.update_job`（`:1582` timeout、`:1611` stopped、`:1628` `_jst`）。→ 订阅侧超时后 daemon 线程（`_run_with_timeout` `:1966-2021` 的 `_w`）仍在写目录时，迟到的 `_jst` 把 timeout 覆盖成 done/skip/partial → 台账与审计统计失真；用户「重试」因 `acquire(blocking=False)` 失败被标 skip（`:2027-2029`/`:2958-2960`）且**永不补做**（新 job 停 skip、旧 job 停 timeout）。`[已核实]` 分支覆盖 + `[静态推断]` 时序。
12. **stopped 分支不写 `fail_count`/`next_retry`** — `services/transfer.py:1602-1618` 只 `db.set_pan_sched(last_run, last_status="stopped", last_moved)`，timeout 分支（`:1546-1601`）才写 `bump_fail_count` + `_backoff_next` + `next_retry` → 手动停止后 `next_retry` 保持旧值。`[已核实]`。
13. **改名失败静默回退原名仍计入 `moved`** — `services/transfer_backends.py:160-171`（`final = base`，仅 `_tflog`）；`_copy_result`（`:206-232`）的 `_ok` 不看回退项 → 库里留未规范命名文件，audit 报 `bad_names`/`flat_files`，台账却显示成功。`[已核实]`。
14. **`reorganize_show` 异常不进 `strm_failed`** — `services/transfer_backends.py:180-203`（`:185-189` 只 `_tferr("reorganize")`；只有 `_strm.trigger` 失败才进）→ 命名整理失败（文件仍在错位目录、strm 指向旧路径）时 job 仍报成功。`[已核实]`。
15. **F-4 补丁成立但夸克分支缺失** — `services/transfer_backends.py:321-324`（xl）/ `:644-647`（ali）已核实可用（`items` 是预览树节点字典，`:94`/`:488` `{x.get("rel"): x for x in tr if not x.get("isDir")}`，含 `name`/`rel`/`isDir`）。但 `ex_keys` 来自目标顶层名（`eps_from_filename`），源侧 `_leaf_key` 用 `_parse_episode` 回退 + rel 季号 → 口径不同；夸克分支（`:943-999`）**没有 `ex_keys` 增量更新**（F-4 只补了 xl/ali），同批内重复条目仍会重复上传。`[已核实]`。
16. **`reorganize_show` 与 `_normalize_episodes` 的无季号兜底不同** — `services/normalize.py:694-703`（显式 Sxx/第N季 → `_parse_season(nm)`，否则父目录 `hint` → `_parse_season(hint)`，否则 **1**）对比 R3 F-P2-1 改过的 `_normalize_episodes`（`normalize.py:204` 附近，`_season_or_none(...) if ... is not None else folder_season`）→ `Season 2/Extras/`、`Season 2/Specials/`、多层嵌套、父目录无季号时落点可能不同。`[已核实]` 两处代码；`[静态推断]` 具体落点。
17. **B-P2-8 的 `..` 拒绝不误伤合法分类，但会连坐含 `..` 的分类名** — `services/strm.py:63-65` 拒 `".." in cat.split("/")`，`cat` 由 `categories.rel` 派生，`core/categories.py:49-62` 的 `_normalize` 已拒 `..` → 不误伤；但真正含 `..` 的分类名（如 `..foo`）会被一起拒掉 → 该分类整体不可用。`[已核实]`。
18. **`naming.last_cd2_error()` 的消费者只有两处** — `services/naming.py:69-101`（失败返回 `[]` 并置线程局部标志，D2-P2-4）；消费者仅 `transfer_backends.py:249`（xl）与 `:504`（ali）；123 原生走 `_cd2_list_dirs2` 拿 `(dirs, err)`（`transfer.py:2122`）。`transfer.py:31` 直接 import naming 实现，线程局部标志同源有效。`[已核实]`。
19. **`metainfo._clean_title` 不清中文数字季号** — `services/metainfo.py` `_clean_title` 只清 `第\s*\d+\s*[季集话話回]|season\s*\d+|年番\s*\d+|e(?:p)?\.?\s*\d+`，`第二季` 保留，与 `normalize._parse_season` 口径不同 → `_title_match` 的 `tn` 常含「第二季」。`[已核实]`。

---

## 已确认无问题模块清单

- **`services/episodes.py` 的 `existing_episodes`（`:292-318`）/ `_scan_eps_strict`（`:260-289`）/ `plan_missing`（`:326-352`）/ `plan_puzzle`（`:384-427`）**：季号继承与 `_leaf_key` 去重键自洽；strict 版逐层上抛、两轮取并集；`plan_puzzle` 按 `_leaf_key` 跨树择优（`ranking._qs` 比画质）并成对重排 `picks`/`episodes`，`still = seen - ex - best.keys()` 正确。
- **`services/strm.py` 的 `_strm_count_for`（`:95-109`）与 `_has_strm`（`:112-123`）**：都递归 `**/*.strm`，口径一致；`_strm_dir_for` 年份精确匹配优先（`:78-84`）不跨年份串台。
- **`core/categories.py`**：`rel`（`:98-103`）剥 `EMBY/`、`base`（`:90-96`）未知分类回落、`_normalize`（`:49-62`）拒 `..`；`substat._strm_existing`（`substat.py:92-96`）与 `strm._strm_dir_for`（`strm.py:56-58`）写法一致（仅 `episodes.local_strm_existing` 不一致，见 P0-1）。
- **`services/library_audit.py` 的失败可见性**：`scan_error` 早返回（约 `:512-515`，在算 `missing` 之前）→ **不会把「列举失败」当「缺集」**；`_collect_files`（`:129-163`）捕获异常并累积 `_err`（D2-P2-6）；summary 全量 vs items 分页为既定设计（D2-P2-7）。唯一缺口是截断未检查（P1-9）。
- **`services/sub_magnet.py` 的调度语义**：`existing_episodes` 失败直接 `return None`（`:301-305`）不当空库；`db.magnet_seen` 台账去重（`:283-290`）与 `_pending_plan`（`:297/371`）正确；`max_pack` 超限整包跳过（`:324-327`）。
- **`services/transfer.py` 的超时/取消收口**：`_run_with_timeout`（`:1966-2021`）三路都在 finally 调 `on_finish` 释放锁；`_final_job_status`（`:1942-1963`）对 share/selective 两条路径保护生效（订阅路径缺口见 P2-11）。
- **`services/transfer_backends.py` 的目标枚举失败守卫**：`_xl_find_target`（`:249-256`）、`_ali_find_target`（`:504-507`）对 `naming.last_cd2_error()` 的检查真实有效。
- **`services/magnet_search.py` 的并发/超时/去重/排序（`:257-331`）**：`info_hash` 合并、`(suspicious, -seeders, -size_bytes)` 排序、`partial` 不冻结缓存，逻辑自洽（仅下游不消费 `partial`/`errors`，见 P2-8）。

---

## 父 agent 独立复核（2026-12-12，读码核实）

| 条目 | 复核方式 | 结论 |
|---|---|---|
| P0-1 `local_strm_existing` 不走 `categories.rel` | 读 `app/services/episodes.py:434-442`：`root = config.g("STRM_ROOT", STRM_ROOT)`；`cat = str(category or "").strip("/")`；`cdir = os.path.join(root, cat)` → `os.listdir(cdir)` 异常即 `return None`。对照 `app/services/substat.py:92-96` 与 `app/services/strm.py:56-58`（两者都用 `categories.rel(cat)` 并剥 `EMBY/`） | **成立，且是 R3 修复的遗漏**。Tier2 F-5 只把 `substat._strm_existing`/`_movie_present` 改成 `categories.rel` 口径，`episodes.local_strm_existing`（D2-P2-9 同一批改过季集解析的那一个）没跟着改。电影分类（`华语电影` → rel `电影/华语电影`）与任何自定义分类下 `STRM_ROOT/<category>` 不存在 → 恒返 None → `existing_fast` 走 `strs is None` 分支，危险路径是目标顶层存在含 SxxExx 的文件时 `drive` 非空被当完整库。建议与 substat/strm 抽公共 helper |
| P1-11 `match._title_match` 包含判定方向写反 | 读 `app/services/match.py:51-63`：`tn = _norm_title_ws(title)`（`title = mi.get("title")` 是**候选标题**，`match.py:111`），`_one(cand)` 内 `if use_sub and tn in _norm_title_ws(cand): return 1.0`（`cand` 是订阅 name/keyword）；`score_candidate` 调 `_title_match(title, sub.get("name"), sub.get("keyword"))`（`match.py:111-112`） | **成立，是 R3 D2-P2-18 引入的方向错误**。原意（提交注释）是「候选标题去空白小写后完整包含剧名 → 1.0」，实现成了「候选标题被订阅名包含 → 1.0」。后果：候选标题是订阅名短片段（订阅「斗罗大陆」+ 候选「大陆」）拿 1.0 → `PAN_MATCH_SHADOW=0`+`STRICT=1` 下误转存无关剧；真正的稀释场景（剧名被候选标题包含）拿不到 1.0。默认 SHADOW=1/STRICT=0/DROP=0 只注解不改变取舍，故当前 live 无影响 |
| P1-1 / P1-2 `sub_magnet` 兜底季号 0 | 读 `app/services/sub_magnet.py:165-178`（`eps = [(0, int(_ep))]`）与 `:329-332`（`if season_no > 0 and int(s) != season_no: continue`） | **成立**（与 R4-A P1-6 同一问题）。season_no>0 时兜底条目整包丢弃 → R3 F-1 对最常见场景无效；season_no==0 时落 `S00Exx`，且与 `_ex_pairs`（`int(default_season or 1)`）键不等 → 已存在集被判缺集重复下载 |

补充：P0-2（123 原生路径写入目录与去重扫描目录可能不一致）、P1-3..P1-10、P1-12 及全部 P2 本轮**未逐行复核**，保留子代理结论与证据等级标注。父 agent 另注：`library_audit._CACHE` 缺 `global`（P2-2）、`guards.cross_dir_dupes` 跨季同名误去重（P1-7）、`normalize._pan_items` 宽松列举不查截断（P1-8）三条与 D2/D3 轮次既有结论方向一致，建议一并纳入修复排期。

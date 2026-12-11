# D3 审查报告：云盘与下载器集成

- 审查日期：2026-12-10
- 审查范围：`app/integrations/*`、`app/services/clouds/*`、`app/services/{aria2_vps,aria2_worker,qbt_vps,cd2x,cd2_offline,xunlei_local,xunlei_trash,downloader,fast123,tmdb,strm,notify}.py`
- 性质：只读静态审查。**未修改任何源码/配置/数据库，未重启服务，未调用 live 写接口，未连接真实云盘做写操作。**
- 标注约定：未实际运行的结论一律标「未实测」。`transfer.py` / `transfer_backends.py` / `normalize.py` 不在本次范围，仅在作为调用链证据时引用。
- 结论：**P0 0 项，P1 11 项，P2 26 项，合计 37 项。**

## 0. P0 判定说明（条件触发的数据丢失项）

本次未发现无条件成立的数据丢失/崩溃/安全 P0。但以下两项在特定环境下会造成**真实数据丢失**，条件成立时应按 P0 处置：

- **D3-03**（`cd2_offline.py:92-95,116,124`）：CD2 版本不支持 `ListOfflineFilesByPath` 时，多文件磁力只下完首个文件即判完成并**永久删除暂存槽**。条件：CD2 版本 + 多文件种子。
- **D3-07**（`downloader.py:833-840`）：合并阶段 ENOSPC 时删除全部分片与续传元数据，数小时下载成果清零。条件：磁盘剩余空间不足以容纳「分片 + 合并副本」。

## 1. P1（功能缺陷 / 竞态 / 数据丢失风险）

### D3-01 CD2 直传无条件返回成功，未校验落盘与写入完整性
- 证据：`/vol3/1000/code/movies/fpk/app/services/cd2x.py:266-271`（`w = cd2.write_file(h, pos, buf)` 仅判 `w.get("status") != "0"`，**不比对返回的 `written` 与 `len(buf)`**）；`cd2x.py:277`（`cd2.close_file(h)` **返回值被完全忽略**）；`cd2x.py:284`（`return {"ok": True, "name": name, "path": dest_dir + "/" + name, "size": size}` **无条件成功**，无 123 侧文件存在/大小回查）。
- 调用方：`/vol3/1000/code/movies/fpk/app/services/fast123.py:224-231`，`if r.get("ok"): okc += 1` → `uploaded_count` 计入假成功。
- 触发：`CloseFile` 失败、`WriteToFile` 短写、CD2 中途断连但 grpc-status 仍为 0。
- 影响：STRM 指向 123 侧不存在或截断的文件，播放 404；`save_local` 返回 `ok: True`，上层按入库成功推进 normalize/strm。
- 未实测（需构造短写/CloseFile 失败）。

### D3-02 `wait_copy` 只读上传列表第 1 页，队列 >100 条时提前判成功
- 证据：`/vol3/1000/code/movies/fpk/app/services/cd2x.py:180`（`cd2.get_upload_list(page=1, per=100, get_all=True)`，`totalCount` 未用于翻页）；`cd2x.py:189`（`done_ok = (not expect or expect.issubset(files)) and not active`）；`cd2x.py:193`（`if done_ok and files` 提前返回成功）。`clean_root` 同样只取 `per=200`（`cd2x.py:49`）。
- 触发：CD2 上传队列中同时存在 >100 条任务（本任务的目标目录条目落在第 2 页及以后）。
- 影响：`active` 误判为空 + 目录已有部分文件 → `done_ok` 提前为真，复制未完成即触发 STRM/入库；`clean_root` 漏清残留。
- 说明：与已修复项「`wait_copy` 遇 Failed/Canceled 立即失败」不重叠，本条是分页缺失。
- 未实测。

### D3-03 CD2 离线下载完成判定退化 + 永久删除暂存槽（数据丢失）
- 证据：`/vol3/1000/code/movies/fpk/app/services/cd2_offline.py:92-95`（注释自述「部分 CD2 版本的 ListOfflineFilesByPath 不可用；用槽内文件出现判断完成」，`got = _offline_paths(slot)` / `if got: break`）；`cd2_offline.py:116`（`keep_slot = False`）；`cd2_offline.py:124`（`cd2x.cleanup(slot)` 永久删除暂存槽）。
- 触发：CD2 版本不支持按路径列离线任务 + 多文件种子。
- 影响：首个文件落盘即进入复制，随后暂存槽被永久删除，其余未下完文件直接丢失；123 侧只得到残缺集且被标记成功。
- 未实测。

### D3-04 aria2 VPS 链路超时/取消只杀本地 ssh，无任何远端清理
- 证据：`/vol3/1000/code/movies/fpk/app/services/aria2_vps.py:367,375`（超时/取消分支仅 `_kill(proc)`）；`aria2_vps.py:445-457`（`_kill` 只 terminate/kill 本地 ssh 客户端）。全文件无远端 kill、无 `aria2.forceRemove`、无远端任务目录回收。
- 对比：`qbt_vps` 已有 `_cancel_remote`（已知已修复项）。
- 触发：`ARIA2_VPS_TIMEOUT`（默认 21600s）到期，或用户在前端停止任务。
- 影响：远端 aria2 继续下载并继续上传 123 → 重复上传、VPS 磁盘堆积（历史上曾有 43G 塞满的先例）。
- 未实测。

### D3-05 aria2 worker 兜底查找文件会命中其它 job 目录的同名文件
- 证据：`/vol3/1000/code/movies/fpk/app/services/aria2_worker.py:155-190`（原路径不存在时按 basename 在整个 `download_root` 下最多 4 层 `os.walk`；唯一命中直接用，多命中取 `max(hits, key=os.path.getsize)`）；`aria2_worker.py:369`（`root = cfg.get("download_root") or "/opt/aria2/downloads"`）。
- 触发：两个并发 job 下载同一部剧（同名文件），或 aria2 实际落盘路径与预期不一致。
- 影响：上传错文件（把别的 job 的文件传到本任务目录）；本 job 目录被 `_cleanup_dir` 删除后，另一 job 仍会再传一次 → 重复入库。
- 未实测。

### D3-06 qbt VPS watchdog 触发后的结果被当作「下载阶段失败」并回退重下
- 证据：`/vol3/1000/code/movies/fpk/app/services/qbt_vps.py:290-304`（`_wd = {"fired": False}` / `_wd["fired"] = True`，**该标志全文件无人读取**）；`qbt_vps.py:344-349`（`except Exception` 返回 `{"ok": False, "fallback": True, "error": "VPS worker 读取异常：%s"}`）；`qbt_vps.py:356-358`（`result is None` 同样 `fallback: True`）。
- 触发：watchdog 超时杀进程后 `for line in proc.stdout` 结束、`proc.wait(timeout=30)` 抛 `TimeoutExpired`；或远端 worker 未输出结果行。
- 影响：调用方按「下载失败」回退 CD2 重下，而远端可能已完成上传或部分上传 → 123 侧出现重复或残缺文件。
- 说明：与已修复项「本地 watchdog 超时杀 ssh 并清理远端」不重叠，本条是 watchdog 之后的**结果判定**路径。
- 未实测（未核对调用方对 `fallback` 的分支条件）。

### D3-07 夸克下载全程无磁盘空间预检，合并期 ENOSPC 清空全部分片
- 证据：`/vol3/1000/code/movies/fpk/app/services/downloader.py:698-847`（`_download_file` 全程无空间预检）；`downloader.py:601-621`（`_merge_parts` 走 `.tmp` + `os.replace`，合并需要额外一整份空间）；`downloader.py:833-840`（ENOSPC 分支删除全部分片与 `.partmeta`）。
- 触发：目标盘剩余空间 < 分片总量 + 合并副本（即约 2 倍文件大小）。
- 影响：数小时下载成果全丢，且续传元数据一并删除，只能整片重下。
- 未实测。

### D3-08 固定名探针目录与启动清扫并发冲突
- 证据：`/vol3/1000/code/movies/fpk/app/services/downloader.py:446`（`probe = pan123.ensure_folder("0", "_subhub_probe")`，**固定名**）；`downloader.py:479-482`（`finally: _trash_probe_folder(pan123, probe)`）；`downloader.py:365-414`（`sweep_probe_folders()` 扫 123 根目录一级 + EMBY 各分类一级，回收匹配 `^(_subhub_probe|_qprobe_|_zz_probe)` 的目录）；`downloader.py:922-925`（**每次进程启动**后台执行）；入口 `/vol3/1000/code/movies/fpk/app/api/downloads.py:279-290`（`/api/downloads/check123` 经 `_accepted` 后台线程）。
- 触发：两个并发 `check123` 请求共享同一探针目录；或进程启动清扫时另一进程正在探测。
- 影响：先完成者回收后者正在列举/上传的目录 → 探测结果失真（误判「已全部秒传」或「无文件」），`upload_request` 落到已回收目录。
- 未实测（需两进程/两请求并发）。

### D3-09 123 分享清单翻页上限静默截断，且上层丢弃截断标记
- 证据：`/vol3/1000/code/movies/fpk/app/integrations/pan123.py:230-251`（`share_list(..., max_pages=20)`，每页 `limit=100` → 单目录最多 2000 条，循环自然结束时既不抛错也不返回截断标记）；`pan123.py:254-300`（`preview_share` 只把 `state["trunc"]`（来自 `max_nodes`）透出，**翻页上限导致的截断不可见**）；`/vol3/1000/code/movies/fpk/app/services/fast123.py:256-279`（`preview_123` 调用 `pan123.preview_share(key, pwd, depth=3, max_nodes=max_nodes)` 后**丢弃 `pv["truncated"]`**，返回体无 truncated 键）。
- 触发：123 分享单目录 >2000 文件（如整季 4K 合集），或文件位于 `depth=3` 以下。
- 影响：上层以为清单完整 → 转存不全且 `truncated=False`，订阅永远补不齐且不会报错。
- 未实测（需 >2000 文件的分享验证）。

### D3-10 迅雷单文件导入必失败：文件落分类根目录，后续按剧名目录找不到
- 证据：`/vol3/1000/code/movies/fpk/app/services/xunlei_local.py:718-723`（`nm = _safe_name(name or os.path.basename(...))`；`target = "EMBY/" + rel.strip("/") + ("" if is_file else "/" + nm)` —— 单文件直接落在分类根目录）；`xunlei_local.py:734`（`normalize.reorganize_show(cat, nm)`）；`xunlei_local.py:739`（`strm.trigger_and_wait(cat, nm)`）；`xunlei_local.py:745`（`ok = norm_ok and strm_ok`）。
- 证据（调用链）：`/vol3/1000/code/movies/fpk/app/services/normalize.py:632-643`（依次按 `source_name`/`show`/`target_name` 找目录，都找不到即 `return {"ok": False, "msg": "未找到剧集目录：" + str(src_name or target_name)}`）。
- 触发：迅雷任务只产出 1 个文件，且任务名 ≠ 文件名。
- 影响：`ok=False` → 任务记 fail、文件滞留 `EMBY/<分类>` 根目录、spool 源文件不清理；重试同样失败。
- 未实测。

### D3-11 迅雷经 CD2 挂载目录写入后不校验落盘即触发 normalize + strm
- 证据：`/vol3/1000/code/movies/fpk/app/services/xunlei_local.py:688-704`（`_upload_via_cd2_mount` 直接 `shutil.copytree/copy2` 写入 `XUNLEI_CD2_MOUNT`（默认 `/vol02/1000-1-e7c09730/EMBY`），`:702` 返回 `{"ok": True, "method": "cd2_mount", "target": dst}`，**不校验落盘大小/完成**）；`xunlei_local.py:724-731`（该路径是 `fast123.save_local` 失败后的**兜底**，成功后 `res = mount`）；`xunlei_local.py:732-745`（随即触发 normalize + strm 并按 `norm_ok and strm_ok` 判总 ok）。
- 触发：`fast123.save_local` 失败（CD2 `WriteToFile` 大文件不稳）走挂载兜底，且 CD2 挂载写入尚未同步到 123（fuse 缓存/上传队列）或写入被中断。
- 影响：STRM 指向未上传完成的文件，播放失败；任务记成功。
- 未实测。

## 2. P2（可维护性 / 条件性缺陷 / 当前配置下不触发）

### D3-12 pan123 上传与列举的静默截断/假成功族
- `/vol3/1000/code/movies/fpk/app/integrations/pan123.py:603-607`：`upload_complete/v2` 返回 `code == 0` 且 `nid`（`data.file_info.FileId` 或回填的 `bp["fileId"]`）非 `"0"` 即判成功（`:604-607`），**不回查 123 目录确认文件落盘/大小一致**。
- `pan123.py:613-615`：`_PUT_TRIES=3, _PUT_TIMEOUT=60, _PUT_BACKOFF=1.5`，**无断点续传、无分片校验**，中途失败后已上传分片残留（123 侧产生孤儿 uploadId）。
- `pan123.py:546-553` / `pan123.py:570-575`：`Reuse` 命中但 `FileId` 缺失或为 `"0"` 时不返回失败而是继续走分片路径；仅当 `Key` 也缺失才报「上传任务未返回 Key」→ 秒传命中但 fid 异常时可能重复上传实体。
- `pan123.py:316-384`：`_list_dir(parent_id, max_pages=40, page_size=500)` = 20000 条上限，循环耗尽后同样**无截断标记**。
- `pan123.py:191-222`：`force=True` 且处于 `_RELOGIN_COOLDOWN`（默认 1800s）时**直接返回可能已失效的旧 token**（`:211-212`）；`_req` 对 401 无统一重试。
- 触发：>20000 文件目录；大文件分片上传中途网络抖动；冷却期内 token 被服务端失效。影响：清单不全、上传残留、401 反复。

### D3-13 pan123 `save_share` 的 S3KeyFlag 可控子域
- 证据：`/vol3/1000/code/movies/fpk/app/integrations/pan123.py:460-466`（`s3 = item.get("s3") or item.get("S3KeyFlag") or ""`；`host = (s3.split("-")[0] if "-" in s3 else "") or ""`；`base = ("https://%s.mshare.123pan.cn" % host) if host else "https://www.123865.com"`）。
- 触发：分享方构造形如 `evil-x` 的 `S3KeyFlag`，请求会带 `Authorization: Bearer <token>` 打到 `https://evil.mshare.123pan.cn`。
- 影响：需攻击者控制 `*.mshare.123pan.cn` 子域（受 123 DNS 约束），判定为低危。
- 未实测。

### D3-14 cd2 鉴权回退与手写 protobuf 解析健壮性
- `/vol3/1000/code/movies/fpk/app/integrations/cd2.py:150`（`tok = token if token is not None else (TOKEN or _sqlite_token())`）+ `cd2.py:185-188`（`if token is None and TOKEN and _auth_failed(...)` 才回退 sqlite 重试一次）+ `cd2.py:157-158`（`if tok: req.add_header(...)`）。
- 触发：`CD2_TOKEN` 未配置且本机 sqlite 管理令牌也失效 → 无二次尝试；`_sqlite_token()` 返回 None 时**无鉴权发请求**，CD2 回 `status=16`。影响：全链路静默失败，无告警（运行时事实中已出现 `status=16 Invalid auth token`）。
- `cd2.py:61-87`：`_read_vi` 在数据截断时 `b = data[i]` 抛 `IndexError` 未捕获；`dec` 遇 wire 3/4 走 `else: break`（`:86-87`）丢弃后续字段 → 解析静默失真。
- `cd2.py:503-510`：`write_file` 返回 `written` 但无调用方比对（见 D3-01）。

### D3-15 cd2 `add_offline` 接受任意 URL，无内网地址过滤
- 证据：`/vol3/1000/code/movies/fpk/app/integrations/cd2.py:410-413`（`add_offline(urls, to_folder, token=None)`）。
- 触发：经 SubHub 任务提交 `http://192.168.1.x/...` 类 URL，让 CD2 去抓取内网资源。
- 影响：SSRF 面（磁力/ed2k 场景必要，故只做 http(s) 内网过滤建议）。未实测。

### D3-16 cd2x 假成功与无上限族
- `/vol3/1000/code/movies/fpk/app/services/cd2x.py:159-163`：`ok = bool(r.get("success") or r.get("status") == "0")` —— CD2 返回 `status=0` 但业务 `success=false` 时被判成功。
- `cd2x.py:120-136`：`stage` 在**首个新条目出现即返回**（`:127-135`），不等待秒存完成；`before` 为空集时（`_entries` 失败）会把已存在条目当新增。
- `cd2x.py:139-156`：`tree` 仅 `if depth > 6` 保护，**无节点数上限**，深层大目录一次性拉全量并逐层 gRPC 往返。
- `cd2x.py:49`：`clean_root` 只取 `per=200`。
- 未实测（stage 提前返回）。

### D3-17 cd2_offline 添加任务同样存在假成功
- 证据：`/vol3/1000/code/movies/fpk/app/services/cd2_offline.py:59`（`ok = bool(r.get("success") or r.get("status") == "0")`）。
- 触发：CD2 返回 `status=0` 但业务失败。影响：任务被判已提交，随后进入等待直到超时。

### D3-18 `_wait_copy_cancelable` 把「复制失败」与「超时」一视同仁继续轮询
- 证据：`/vol3/1000/code/movies/fpk/app/services/transfer.py:1273-1307`（每段 `COPY_POLL_SEG`（默认 5，clamp 2..60）调 `cd2x.wait_copy(dest, names, timeout=st)`；`{"ok": False, "msg": "CD2 复制任务失败"}` 与超时同样继续轮询到 5400s）。实际调用方 `services/transfer_backends.py:291,596`。
- 触发：CD2 复制任务 Failed。影响：任务空转最长 90 分钟才失败，用户看到的失败时间被大幅拉长。
- 说明：越界引用，仅作 D3-02 的调用链证据。

### D3-19 fast123 `ok` 语义过宽与 123 链接误判
- `/vol3/1000/code/movies/fpk/app/services/fast123.py:164`：`ok = (len(reused)>0) and (len(errors)==0) and not truncated` —— **`need_download` 非空不影响 ok**，90% 未命中的清单仍返回 `ok=True`（仅 `partial=True`）。
- `fast123.py:250-253`：`is_123` 把 `u.startswith("s/")` 与任意含 `/s/` 的非夸克 URL 都判为 123 分享。
- 影响：只看 `ok` 的调用方会误判已完成；非 123 链接被当 123 处理。

### D3-20 aria2 VPS 关闭 SSH 主机密钥校验且 payload 含凭据
- 证据：`/vol3/1000/code/movies/fpk/app/services/aria2_vps.py:95-104`（`-o StrictHostKeyChecking=no -o UserKnownHostsFile=/dev/null`）；`aria2_vps.py:201,212`（payload 含 123 access token 与 `cd2_token`）。
- 触发：网络中存在 MITM。影响：凭据可被截获。

### D3-21 aria2 worker 选文件/重命名/失败删源/file_id 空
- `/vol3/1000/code/movies/fpk/app/services/aria2_worker.py:103-118`：非 pack 模式下多文件种子只取最大视频，其余文件下载后被 `main()` 的 `_cleanup_dir` 直接删除。
- `aria2_worker.py:198-218`：目标名已存在且大小不同 → 生成 `name (2).ext` 并上传，重试场景下 123 侧同一集出现多个文件。
- `aria2_worker.py:603-616`：`_InfraError`/`_StalledError`/通用异常路径均 `_cleanup_dir(..., keep=not clean_on_fail)`，`ARIA2_VPS_CLEAN_ON_FAIL` 默认 1 → **失败也删源文件**，6 小时下载后一次上传抖动即需重下。
- `aria2_worker.py:329-338`：`file_id` 反查失败时返回空串但仍 `ok`；`conflict=1` 冲突策略未校验。
- 正确项：磁盘预检 `_free_gb` + `min_free_gb`（默认 5GB，`aria2_worker.py:383-397`）存在且正确；停滞检测 `stall_sec` 正确 forceRemove。

### D3-22 qbt VPS 清理与凭据族
- `/vol3/1000/code/movies/fpk/app/services/qbt_vps.py:518-534`：`cleanup_staging_ttl` 用 `db.list_jobs(1000)` 只取前 1000 个 job，第 1000 条之后的活动任务判为「真孤儿」并直接回收 staging；`ts` 取 `j.get("ts")` 缺失时为 0，`ts > cutoff` 恒假 → 未过 TTL 的终态目录会被立即删。
- `qbt_vps.py:364-387`：`_move_staging` 部分成功后返回 False → 抛错并保留 staging，但已移入 `EMBY/<分类>` 的条目不回滚，重试会重复移动/产生同名副本；移动后**不校验目标侧文件数与大小**。
- `qbt_vps.py:133-135`：`StrictHostKeyChecking=no`（同 D3-20）；`qbt_vps.py:205`：远端 `export QBT_VPS_QBT_PASS=…` 使密码在远端 `ps eww`/environ 可见。
- `qbt_vps.py:210-241`：`_cancel_remote` 整体 `except Exception: pass`，远端清理失败静默（qBittorrent 任务与 `job_<id>` 目录可能残留）。

### D3-23 downloader 截断与去重族
- `/vol3/1000/code/movies/fpk/app/services/downloader.py:440`：`vids = vids[:300]` 静默截断且返回体无 `truncated` 标记，`total` 只反映前 300 个文件。
- `downloader.py:311-313`：同名文件存在即 `skipped`，**不比对大小**；历史崩溃留下的 0 字节/残缺最终文件会让该集永久跳过不再下载。
- `downloader.py:315-319`：去重条件 `status IN ('queued','downloading','paused','done')` **不含 error/cancelled**，重试会插新行，旧失败行无限堆积。
- `downloader.py:478`：`out = [r for r in parallel.pmap(_probe_one, vids) if r is not None]` —— pmap 丢回的 None 条目既不计入 `total` 也不计入 `need_download`，调用方按 `files` 判定时会把这部分当作「无需下载」。未实测 pmap 行为。

### D3-24 downloader 重试与校验族
- `/vol3/1000/code/movies/fpk/app/services/downloader.py:752,779-782,810-812`：`timeout=(20,60)` 读超时任一 worker 触发即 `stop["f"]=True` 终止全部连接、任务置 error，**无自动重试**（分片保留，需人工点重试）；`downloader.py:753-754` 把 416 当成功静默 return（后续由 size-mismatch 兜住，无日志）。
- `downloader.py:582-588`：`_loop` 的 `except Exception: pass` 完全吞掉 `_dispatch` 异常（无日志），调度线程可能长期静默不派发。
- `downloader.py:845-846`：完成后仅 `sz = os.path.getsize(path)` 记录大小并 `_set(tid, status="done", ...)`，**不校验 md5**（夸克返回的 md5 在 `check_123` 里已取到，`:452`）；大小正确但内容损坏的文件会被标 `done`。

### D3-25 xunlei_local claim 目录异常被吞 + 超时不取消远端任务
- `/vol3/1000/code/movies/fpk/app/services/xunlei_local.py:378-384`：`_claims_dir` 的 `os.makedirs` 异常被 `except Exception: pass` 吞掉；目录建不出时 `os.open` 抛错落到 `xunlei_local.py:425-428` 的 `except Exception` 分支，`owner is None` 即 `ok=True` → **跨进程串台保护静默失效**。
- `xunlei_local.py:313-361`：`wait_task` 超时返回 `{"ok": False, ..., "error": "迅雷下载超时"}` **不取消远端迅雷任务**；`xunlei_local.py:891-899` 仅在 `fallback_on_slow` 为真时 `cancel_task` → 非回退场景超时后迅雷任务继续跑。
- 正确项：`_claim_files` 用 `O_CREAT|O_EXCL` 原子抢占（`:402-432`）；`_release_claims` 在 `finally` 清理（`:435-454,949-954`）；`cleanup_spool_ttl` 跳过有 claim 的文件（`:493-555`）。

### D3-26 xunlei_trash 不校验业务码 + 本地回收站计数上限
- `/vol3/1000/code/movies/fpk/app/services/xunlei_trash.py:233-245`：`PATCH .../trash:empty` 2xx 即 `ok: True`，**不校验返回体业务码**。
- `xunlei_trash.py:135-153`：`_local_trash_count` 最多翻 5 页 × 100，超出静默少算 → 阈值判定偏低，触发时机滞后。
- 正确项：未配 token 时返回 `ok: False` 不伪造成功（`:226-227`）；状态文件 `chmod 0o600`（`:109-121`）。

### D3-27 strm 成功判据、全量递归 glob 与路径穿越
- `/vol3/1000/code/movies/fpk/app/services/strm.py:216,226`：成功判据是 `after > before`；若本轮转存的文件此前已有 strm（重转同集/补洞），delta 恒 0 → 返回 `ok=False, partial=True, error="strm 未增长（%d → %d）"`，上层 fail_count 增长并反复重试；反之并发任务在同一目录出片会被误算为本轮成功。
- `strm.py:89-100,207-216`：`_strm_count_for` 每次轮询都 `glob.glob(os.path.join(d,"**","*.strm"), recursive=True)`，`STRM_WAIT_TIMEOUT` 默认 300s、轮询间隔 2s → 最多 150 次全目录递归扫描（大库下 CPU/IO 尖峰）。
- `strm.py:58-59,165-169`：`name`/`real` 只做 `.strip("/")`，未过滤 `..`；`path = "/EMBY/" + categories.rel(category) + "/" + real` 可被含 `..` 的订阅名穿越，SmartStrm 收到越界 storage_path。未实测（需订阅名含 `..`）。

### D3-28 飞书通知 HTTP 200 + 业务码非 0 仍记成功
- 证据：`/vol3/1000/code/movies/fpk/app/services/notify.py:20-24`（`_post_json` 只看 HTTP 是否抛异常）；`notify.py:43-48`（`send()` 仍 `sent += 1` 并返回 `ok: True`）。
- 触发：飞书自定义机器人返回 HTTP 200 + `{"code": 19021}`（关键词不匹配）等。影响：通知失败被当成功，无重试、无 body code 校验。

### D3-29 tmdb 磁盘缓存多进程覆盖、429/404 无负缓存、api_key 走 query
- `/vol3/1000/code/movies/fpk/app/services/tmdb.py:31-40,85-103`：`_DISK` 进程内只加载一次，`_disk_put` 每次把整个 dict 写回文件 → 多进程各自持快照互相覆盖（丢键、缓存击穿，自愈）；且每拉一个新详情就全量重写一次（最多 `TMDB_DISK_MAX` 默认 2000 条）→ 批量加载订阅页时写放大。
- `tmdb.py:293-312`：429 与 404 不区分，均按失败处理并回落磁盘缓存；真实不存在的 id 无负缓存，每次页面加载都重打 TMDB；429 仅 0.4/0.8s 退避，大概率连续失败。
- `tmdb.py:149-150,296`：`api_key` 走 query 参数且 `TMDB_API_BASE` 可配置，指向非官方端点时 key 会外泄。

### D3-30 tmdb `_cap_unaired` 把 ended 剧直接视为整季播完
- 证据：`/vol3/1000/code/movies/fpk/app/services/tmdb.py:481-508`（`ended` 剧或非最新季直接 `_unaired=0`，`:494-495`）。
- 触发：TMDB 把未播占位集塞进旧季，或剧被标 Ended 但旧季未播完。影响：应集数高估 → 订阅永远显示缺集。
- 未实测。

### D3-31 pan（PanSou/CloudSaver）主机正则过宽、过滤失效、临时目录撞名
- `/vol3/1000/code/movies/fpk/app/integrations/pan.py:42`：`SHARE_RE` 主机只要求**含 "123" 且以 .com/.cn 结尾**，`https://evil123.com/s/abc` 同样匹配并被 `parse_share`（`:291-306`）当作 123 分享，随后 `shareCode` 交给 `cs_share_info` → CloudSaver `/pan123/share-info` 去抓取，构成经 PanSou 插件结果注入的任意 URL 抓取面。未实测。
- `pan.py:95-108`：`pansou_search` 的 `filter_source_items(data, exclude)` 包在 `try/except: pass` 内（`:104-108`）→ 过滤抛异常时保留未过滤原始数据，`PANSOU_EXCLUDE_SOURCES`（默认 `dy4k,kkv`）排除失效，被排除源重新进入候选。
- `pan.py:539-540`：`tmp_name = "_preview_%d" % int(time.time())` 为**秒级粒度**，同秒内两个并发预览撞同一 `/123云盘/_preview_<ts>` 目录；先完成者 `finally: cd2.delete_path(tmp_path)` 会删掉另一任务正在列举的目录 → 后者读到空/残缺树并误判「分享为空」。未实测。
- `pan.py:556-559`：`cs_save` 返回 success 后只 `time.sleep(1)` 固定等待就 `cd2.list_dir(path, force=True)`，不等待复制完成 → 大分享预览到残缺树。
- `pan.py:584-586`：`finally` 的 `cd2.delete_path(tmp_path)`（`:584`）异常被 `except Exception: pass`（`:585-586`）吞掉，删除失败会在 123 根目录留下 `_preview_*` 残留（违反「123 云盘不得留 probe 目录、用后自动删除」约定）。

### D3-32 pan token 缓存无锁、401 无重试、共享 CookieJar
- `/vol3/1000/code/movies/fpk/app/integrations/pan.py:309-323`：`_cs_token` 缓存 1800s，**无锁**（并发线程可同时 `cs_login()`，后写覆盖先写）。
- `pan.py:325-335`：`_cs` 对 401 无重试，CloudSaver 重启/改密后 30 分钟内全部请求带失效 Bearer 失败。
- `pan.py:471-485`：模块级 `_ss_cj = http.cookiejar.CookieJar()` 跨线程共享且无锁（`http.cookiejar` 非线程安全），且**每次调用都重新 POST /login**。

### D3-33 jiaofu PoW 返回值丢弃、reload_env 清全局、共享 Session
- `/vol3/1000/code/movies/fpk/app/integrations/jiaofu.py:186-188`：`_get_raw` 调 `_solve_pow(s, r)` 后**丢弃返回值**，PoW 失败仍重发 GET，拿到仍是验证页 → 解析为空且无日志。
- `jiaofu.py:400-403` + `jiaofu.py:124-130`：空结果时 `reload_env()` **全局清空 `_DETAIL_CACHE`/`_SEARCH_CACHE` 并置 `_SESSION=None`**，并发线程的缓存与共享 Session 一起被清。
- `jiaofu.py:304-317`：模块级 `_SESSION`（`requests.Session`）跨线程共享，`_session()` 只在创建时持 `_LOCK`，后续所有请求无锁并发复用同一 Session。
- 正确项：Cookie 落盘写 tmp + `chmod 0o600` + `os.replace`（`:145-158`）；跨进程登录互斥 `_LoginFileLock`（`:95-121`）；登录冷却（`:58-63,286-290`）；`status()` 只探测不登录（`:776-797`）；`_get_retry` 仅对 5xx/异常重试（`:353-370`）。

### D3-34 jiaofu 异常未兜底、123 主机过宽、URL 未 quote
- `/vol3/1000/code/movies/fpk/app/integrations/jiaofu.py:736`：`search_links` 直接调 `_search_shows(keyword)` **未包 try**（对比 `search_magnets` 在 `:672-678` 有 try），登录冷却 RuntimeError 会穿透到调用方。未实测调用方是否兜底。
- `jiaofu.py:707-721`：`_norm_123` 第二个正则 `https?://[^/\s]*123[^/\s]*\.com/s/([A-Za-z0-9_-]+)` 与 `pan.py:42`（D3-31）同型，任意含 "123" 的 .com 主机都被当 123 分享。
- `jiaofu.py:416,577`：`"/res/downurl/%s/%s" % (dir_name, item_id)` 未 URL-quote（`_bt_detail` 对 code 有 quote，`:541`），`dir_name` 含 `/`/`?` 时路径错位。

### D3-35 quark 分页缺失、子树异常吞、下载无续传无预检
- `/vol3/1000/code/movies/fpk/app/integrations/quark.py:113-122,134-152`：`_detail(share_id, stoken, pdir_fid, page=1, size=100)` 有分页参数但 `walk()` 只用默认 `page=1,size=100` 调一次（`:149`）→ **单目录 >100 条静默截断且 `truncated` 不置位**；子目录 `_detail` 异常被 `except Exception: sub = []`（`:150-151`）静默丢弃整棵子树。当前 `PAN_TRANSFER_SOURCES=123` 下该链路停用，故记 P2（启用后升 P1）。
- `quark.py:163-188`：`get_file_links` 任一批次 `code != 0` 即 `raise RuntimeError`（`:179-180`），中断后续所有批次且无重试。
- `quark.py:191-215`：`download_to_file` 的 `requests.get(url, headers=h, stream=True, timeout=(20,60))` **无断点续传、无磁盘空间预检**；异常时删除 `.part` 并返回失败 → 多 GB 文件一次读超时即从零重下；`h` 携带 `QUARK_COOKIE` 发往**未校验主机**的 `url`（来自夸克接口的 `download_url`），若该字段被篡改/劫持则 Cookie 外泄。未实测。
- 正确项：`_SHARE_RE` 限定 `pan.quark.cn|drive.quark.cn`（`:28`），无 SSRF；TLS 默认校验。

### D3-36 aliyun refresh_token 被环境变量覆盖、刷新风暴、batch 不逐条校验、静默截断
- `/vol3/1000/code/movies/fpk/app/integrations/aliyun.py:36-46,87-104`：`_load_cache()` 每次被 `refresh()`（持 `_LOCK`）调用时先从 `aliyun_token.json` 载入磁盘态，随后 `:43-44` 用 `os.environ["ALIYUN_REFRESH_TOKEN"]` **无条件覆盖** `_state["refresh_token"]`；阿里云 refresh 会轮换 refresh_token，`_save_cache()`（`:49-55`）写回的新 token 在下一次 `refresh()` 开头即被环境变量里的旧值覆盖 → 轮换失效，约 2 小时后 refresh 用过期 refresh_token 失败，整条阿里链路永久 401 直到人工改 .env。`aliyun.py:7` 明确 `ALIYUN_REFRESH_TOKEN` 必填，故该路径必然命中。当前 `PAN_TRANSFER_SOURCES=123` 下该链路停用 → P2（启用后升 P1）。未实测。
- `aliyun.py:87-104`：`refresh()` 无失败负缓存，refresh 失败时每次 `_auth_headers()` 都重新发 `/v2/account/token`，并发下形成刷新风暴；`_req` 对 401 无重试（`:70-79`）。
- `aliyun.py:232-246`：`save_share` 的 `h["x-share-token"] = share_token(share_id, share_pwd).get("share_token", "")`（`:235`）—— `share_token()` 失败被静默吞掉并塞空 token；且 HTTP 200 即 `{"ok": True, "responses": [...]}`，**不逐条校验 batch 内每个 `/file/copy` 的 status**。
- `aliyun.py:138-148,159-163,183-199`：`for _ in range(200)` × `limit=100` = 20000 条上限，循环耗尽后**不返回截断标记**；`preview_share` 的 `walk` 在 `depth > 8` 时 `return []`（`:159-160`）、子目录失败也 `return []`（`:161-163`），深层/失败子树静默消失，`tree` 非空即 `ok: True`（`:176-179`）。
- 正确项：token 文件 `chmod 0o600`（`:53`）；`refresh` 用 `threading.RLock` + 双重检查（已知已修复项）；`create_folder` 用 `check_name_mode: refuse` 并在失败后列目录兜底（`:202-216`）；`delete_file` 走回收站（`:249-253`）。

### D3-37 btnull 抓取基址无协议/内网校验
- 证据：`/vol3/1000/code/movies/fpk/app/integrations/btnull.py:138`（`base = str(config.g("BTNULL_BASE", "") or "").strip().rstrip("/")`，**未做协议/内网校验**）+ `btnull.py:84-90`（`_fetch(url, timeout)` 直接 `urlopen` 抓 `base + BTNULL_SEARCH_PATH`）。
- 触发：管理员把 `BTNULL_BASE` 配成 `http://192.168.x/`。影响：SSRF 面（仅配置可达）。未实测。
- 正确项：默认关（`BTNULL_ENABLE=0`）+ 影子模式（`:39-45`）；失败累加 `_FAIL["consec"]` 并按阈值+冷却告警（`:62-81,191-195`）；`stats()` 供 `/api/metrics`（`:198-212`）。

## 3. 已确认无问题的模块 / 逻辑

- `app/services/clouds/*`（`__init__.py`、`base.py`、`registry.py`、`dest123.py`、`aliyun.py`、`quark.py`、`xunlei.py`）：纯委托层，懒导入 `services.transfer`，零业务逻辑；白名单 `PAN_TRANSFER_SOURCES=123` 的实际判定在 `transfer.py`，本包无独立缺陷。
- `app/integrations/pan123.py` 已修复项：稳定设备 ID（`pan123_device.json` 持久化）+ 所有请求带 `LoginUuid` + `_RELOGIN_COOLDOWN` 默认 1800s；token 与设备 ID 文件 `chmod 0o600`（`:86-100,120-143`）；全局并发闸门 `_CONC_SEM`（默认 `PAN123_MAX_CONC=4`）只包住 `urlopen`（`:169`）；限流退避在闸门之外。
- `app/integrations/cd2.py` TLS：默认 `CERT_REQUIRED`，仅 `CD2_VERIFY_TLS=0` 才关（`:138-145`）。
- `app/services/cd2x.py` `wait_copy` 遇 Failed/Canceled 立即失败；`purge_temp` 对 `/迅雷云盘/` 前缀用 `delete_permanent`、其他云盘用 `delete_path`（`:199-214`）；暂存槽由 `clean_root` 按 `CD2_XL_SLOT_TTL_HOURS`（默认 24）兜底清理。
- `app/services/cd2_offline.py`：失败/取消保留槽（`keep_slot=True`，`:55,120-131`）；超时 `CD2_OFFLINE_TIMEOUT` 默认 21600s，`while...else` 超时分支正确（`:98-99`）。
- `app/services/aria2_worker.py`：磁盘预检 `_free_gb` + `min_free_gb`（`:383-397`）；停滞检测 `stall_sec`（默认 30 分钟）正确 forceRemove；`_cd2_upload` 轮询目标目录直到同名且 `size >= 本地 size`（`:276-341`）。
- `app/services/aria2_vps.py`：`deploy_worker` 用 heredoc + `shlex.quote` + `chmod 600`，按内容 sha256 去重（`:119-158`）；token 只走 stdin；环境故障冷却 `_INFRA_UNTIL`（`:258-292`）。
- `app/services/qbt_vps.py`：默认关（`QBT_VPS_ENABLED=0`，`:68-70`）；缺 `QBT_VPS_SSH_HOST/USER/KEY/WORKER` 即抛清晰错误、不回退别的主机（`:75-101`）；`_abs_path` 强制绝对路径（`:60-65`）；密码经 stdin 环境变量传入、不进本地 argv（`:177-207`）；staging = `EMBY/_subhub_qbt/<job_id>`（`:410-411`）；仅完全成功才回收 staging、normalize/strm 部分失败标 `partial` 并保留 staging（`:426-466`）。
- `app/services/downloader.py`：`_safe_rel` 过滤 `..` 与非法字符（`:203-210`）；多连接分片 + `.partmeta` 续传元数据校验（`:631-695`）；合并走 `.tmp` + `os.replace`（`:601-621`）；DB CAS 抢占 `_claim_dl`（`:164-180`）；限速令牌桶下沉到读取循环（`:726-739`）；`check_123` 无论成败都在 `finally` 回收探针目录（`:477-482`）；取消时 `_cleanup_part_files` 覆盖 `.part*` 与 `.partmeta`（`:509-533`）；`start()` 只回收 owner 已死的孤儿行（`:904-918`）。
- `app/services/tmdb.py`：`_get` 3 次尝试、`timeout=8`、仅 HTTP 200 + dict 算成功、失败不写缓存（`:286-318`）；`_search_item` 失败不写 `_SEARCH`（`:341-342`）；`details` 失败回落磁盘旧值并只缓存 600s（`:531-555`）；`_override_stale` 让写死的季覆盖表自动作废（`:254-279,560-566`）；`discover` 失败返回显式 error 不写缓存（`:653-655`）；无 SSRF（id 仅拼在同主机路径）。
- `app/services/xunlei_local.py` / `xunlei_trash.py`：`_claim_files` 原子抢占 + `finally` 释放；`cleanup_spool_ttl` 跳过有 claim 的文件；状态文件 `chmod 0o600`；未配 token 不伪造成功。
- `app/services/notify.py`：TG 走硬编码 `https://api.telegram.org`（`:53`）、超时 8s；逐渠道 try/except 收集 errors（`:44-57`）；TLS 默认校验。
- `app/services/strm.py`：`_strm_dir_for` 年份精确匹配优先（`:46-86`）；`resolve_name` 兜底查 123 真实目录名并 catch 异常（`:125-158`）；`trigger_and_wait` 支持取消位 `_cancelled()`（`:199-214`）；`_strm_observe` 慢等待告警阈值 `STRM_SLOW_MS` 默认 40000。

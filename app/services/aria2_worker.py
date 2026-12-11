"""aria2 远端 worker（在 VPS 上由 `python3 aria2_job.py` 运行）。

协议：从 **stdin** 读一个 JSON 对象（token 只走 stdin，绝不进 argv），
向 stdout 逐行输出 JSON：

    {"stage": "downloading", "pct": 12.3, "downloaded": ..., "size": ...}
    {"stage": "renaming"}
    {"stage": "uploading", "file": "..."}
    {"ok": true, "file_id": "...", "size": ..., "name": "...", "folder_id": ...}
    {"ok": false, "error": "..."}

依赖：Python 标准库 + `/opt/aria2/pan123.py`（123 直连客户端）。
本文件同时被 NAS 端 `services/aria2_vps.py` 读取后经 SSH 部署到 VPS，
因此不得 import 本项目其它模块。
"""
import base64
import json
import os
import shutil
import sys
import time
import urllib.request

VIDEO_EXTS = (".mkv", ".mp4", ".avi", ".ts", ".m2ts", ".mov", ".wmv",
              ".flv", ".webm", ".rmvb", ".rm", ".m4v", ".iso")


def emit(obj):
    sys.stdout.write(json.dumps(obj, ensure_ascii=False) + "\n")
    sys.stdout.flush()


class _InfraError(Exception):
    """环境/运维类失败（磁盘满、权限、SSH 不通）。

    与内容类失败区分：调用方据此**不计入订阅失败次数**，只做短冷却重试，
    否则一次磁盘满会把所有订阅的 fail_count 推到上限、退避到 12 小时。
    """


class _StalledError(Exception):
    """磁力长时间 0 进度（无可用种子）。

    按"这条资源下不动"处理：本次跳过、不重试同一 info_hash 直到台账冷却过期，
    避免占满执行槽等满 6 小时超时。
    """


def _free_gb(path):
    """返回 path 所在文件系统的剩余空间（GB，float）；探测失败返回 None。"""
    probe = path
    while probe and not os.path.exists(probe):
        nxt = os.path.dirname(probe)
        if nxt == probe:
            break
        probe = nxt
    try:
        u = shutil.disk_usage(probe or "/")
        return float(u.free) / (1024.0 ** 3)
    except Exception:
        return None


def _cleanup_dir(path, keep=False):
    """回收任务目录（默认删除）。

    下载→上传 123 成功后源文件已无用，长期不删会把 VPS 磁盘塞满
    （线上实测 44 个任务目录共 43G，导致后续所有磁力下载 flush 失败）。
    """
    if keep or not path:
        return False
    try:
        if os.path.isdir(path):
            shutil.rmtree(path, ignore_errors=True)
            return True
    except Exception:
        pass
    return False


def _rpc(url, secret, method, params, timeout=30):
    payload = {"jsonrpc": "2.0", "id": "subhub",
               "method": method,
               "params": [("token:" + secret)] + list(params)}
    req = urllib.request.Request(url, data=json.dumps(payload).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        data = json.loads(r.read().decode("utf-8", "ignore") or "{}")
    if data.get("error"):
        err = data["error"] or {}
        raise RuntimeError("aria2 %s 失败：%s" % (method, err.get("message") or err))
    return data.get("result")


def _read_secret(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            return f.read().strip()
    except Exception as e:
        raise RuntimeError("读取 aria2 RPC secret 失败（%s）：%s" % (path, e))


def _pick_file(files, need_files=0):
    """多文件时取体积最大的视频文件；无视频则取最大的普通文件。

    磁力链在 `follow-torrent=mem` 下会先生成一个 `[METADATA]...` 元数据文件，
    真正的文件在 followedBy 的新 gid 里，故元数据项必须排除。
    """
    raw = [f for f in (files or []) if f.get("path")]
    if not raw:
        raise RuntimeError("aria2 未返回任何文件")
    items = [f for f in raw
             if not os.path.basename(f["path"]).startswith("[METADATA]")]
    if not items:
        raise RuntimeError("aria2 仅返回磁力元数据，未生成实际文件")
    vids = [f for f in items if os.path.splitext(f["path"])[1].lower() in VIDEO_EXTS]
    pool = vids or items
    best = max(pool, key=lambda f: int(f.get("length") or 0))
    # D3-P2：非 pack 模式（name_map 为空）时，如果种子里有多个视频文件，只取最大的
    # 那一个会静默丢掉其余集，但调用方会当成本次下载「成功」继续入库。这种形状说明
    # 候选其实是整季包却没走 pack 分支，必须显式失败让上层改走 pack/换源。
    try:
        need = int(need_files or 0)
    except Exception:
        need = 0
    if need and len(vids) > need:
        raise RuntimeError("种子含 %d 个视频文件，超过本次需要的 %d 个；"
                           "拒绝只上传其中最大的一个（应走整季包模式或换源）"
                           % (len(vids), need))
    return best


def _select_pack_files(url, secret, gid, nmap):
    """整季包只下载 name_map 里的文件。

    aria2 的 select-file 只能用 **1-based 文件序号**，而磁力在元数据完成前
    拿不到序号；因此等 followedBy 的新 gid 出现后先暂停，读取 getFiles，
    按 basename 精确匹配 name_map，再 changeOption 恢复下载。
    """
    if not nmap:
        return []
    files = []
    for _ in range(8):
        try:
            files = _rpc(url, secret, "aria2.getFiles", [gid]) or []
        except Exception:
            files = []
        if len(files) > 1:
            break
        time.sleep(0.4)
    idx = []
    for i, f in enumerate(files):
        base = os.path.basename(str((f or {}).get("path") or ""))
        if base and base in nmap:
            idx.append(str(i + 1))
    if not idx:
        emit({"stage": "select_files", "gid": gid, "count": 0,
              "warning": "name_map 未匹配到种子文件"})
        return []
    _rpc(url, secret, "aria2.changeOption",
         [gid, {"select-file": ",".join(idx)}], timeout=15)
    emit({"stage": "select_files", "gid": gid, "count": len(idx),
          "indices": ",".join(idx)})
    return idx


def _host_path(path, root, job_dir=None):
    """把 aria2 返回的 path 解析成 VPS 宿主机上真实存在的文件路径。

    顺序（live 事故：aria2 的 path 可能与实际落盘目录不一致）：
    1. 原路径存在 → 原样；
    2. `/downloads/` 前缀（容器视角）→ 拼 download_root；
    3. 已是 `root/` 前缀且存在 → 原样；
    4. 否则按 basename 找同名文件：**优先只在当前 job_dir（job_<id>/）内找**，
       找不到再退到 root 下最多 4 层 os.walk；唯一 → 用，多个 → 取体积最大的；
    5. 都没有 → 抛 RuntimeError（带原路径与 root，便于 live 排障）。

    job_dir 限定：历史上第 4 步在整个 download_root 下 walk，会跨 job_<id>/ 命中
    别的任务留下的同名文件（例如同一部剧的上一轮残留），导致上传错文件并重复入库。
    优先在本 job 目录内匹配可避免这种跨任务串号。
    """
    p = str(path or "")
    if p and os.path.exists(p):
        return p
    root = str(root or "").rstrip("/")
    if p.startswith("/downloads/"):
        mapped = os.path.join(root, p[len("/downloads/"):]) if root else p
        if os.path.exists(mapped):
            return mapped
        p = mapped  # 映射后仍不存在，继续走 basename 兜底
    if root and p.startswith(root + "/") and os.path.exists(p):
        return p
    base = os.path.basename(p or "")
    if not base:
        raise RuntimeError("下载文件不存在：%s（root=%s）" % (p or "(空路径)", root or "(空 root)"))
    # 优先本 job 目录，避免跨 job 命中同名文件
    jd = str(job_dir or "").rstrip("/")
    if jd and os.path.isdir(jd):
        hits = []
        for dirpath, _dirnames, filenames in os.walk(jd):
            if base in filenames:
                hits.append(os.path.join(dirpath, base))
        if len(hits) == 1:
            return hits[0]
        if hits:
            return max(hits, key=lambda f: os.path.getsize(f))
    # D3-P2：全局兜底只在「不知道本任务目录」时才允许。已知 job_dir 却在本目录里
    # 找不到，说明这次下载没有真正落盘；此时跨 job 找同名文件只会把上一轮残留
    # （或另一个任务的同名集）当成结果上传，造成错文件入库 + 重复入库。
    if not jd and root and os.path.isdir(root):
        hits = []
        for dirpath, dirnames, filenames in os.walk(root):
            depth = dirpath[len(root):].count(os.sep)
            if depth >= 4:
                dirnames[:] = []
            if base in filenames:
                hits.append(os.path.join(dirpath, base))
        if len(hits) == 1:
            return hits[0]
        if hits:
            return max(hits, key=lambda f: os.path.getsize(f))
    raise RuntimeError("下载文件不存在：%s（root=%s, job_dir=%s）" % (
        p or "(空路径)", root or "(空 root)", jd or "(空)"))


def _safe_name(name):
    name = str(name or "").replace("\x00", " ").replace("/", "_").replace("\\", "_")
    return name.strip().strip(".")


def _rename_to(path, target_name):
    """把下载文件重命名为 target_name（同目录）。已存在同名同大小则直接复用。"""
    if not target_name:
        return path
    d = os.path.dirname(path)
    dst = os.path.join(d, _safe_name(target_name))
    if os.path.abspath(dst) == os.path.abspath(path):
        return dst
    try:
        if os.path.exists(dst) and os.path.getsize(dst) == os.path.getsize(path):
            os.remove(path)
            return dst
    except Exception:
        pass
    base, ext = os.path.splitext(dst)
    n = 2
    while os.path.exists(dst):
        dst = "%s (%d)%s" % (base, n, ext)
        n += 1
    os.rename(path, dst)
    return dst


def _pan123(cfg):
    """加载 VPS 上的 pan123.py：它 `from core.config import g`，这里用轻量 stub 承接。"""
    import types
    if "core" not in sys.modules:
        core = types.ModuleType("core")
        core.__path__ = []
        cfg_mod = types.ModuleType("core.config")
        cfg_mod.g = lambda k, d="": os.environ.get(k, d)
        sys.modules["core"] = core
        sys.modules["core.config"] = cfg_mod
    here = os.path.dirname(os.path.abspath(cfg.get("worker_dir") or __file__))
    for p in (here, "/opt/aria2"):
        if p and p not in sys.path:
            sys.path.insert(0, p)
    import pan123
    token = str(cfg.get("token") or "")
    exp = float(cfg.get("token_exp") or 0) or 0.0
    if token:
        pan123._TOKEN.update({"token": token, "ts": time.time(), "exp": exp})
    return pan123


def _folder_path(cfg):
    cat = str(cfg.get("category") or "").strip().strip("/") or "未分类"
    show = _safe_name(cfg.get("show") or "")
    year = str(cfg.get("year") or "").strip()
    try:
        season = int(cfg.get("season") or 1)
    except Exception:
        season = 1
    head = "%s (%s)" % (show, year) if year else show
    return "%s/%s/Season %d" % (cat, head, max(season, 0))


class _CD2Unavailable(RuntimeError):
    """VPS 上没有 cd2 客户端（旧部署/未随 worker 部署时的降级信号）。"""


def _load_cd2(cfg):
    """动态加载 VPS 上的 cd2.py（随 worker 一起部署），并用 payload 覆盖 BASE/TOKEN。"""
    here = os.path.dirname(os.path.abspath(cfg.get("worker_dir") or __file__))
    for p in (here, "/opt/aria2"):
        if p and p not in sys.path:
            sys.path.insert(0, p)
    try:
        import cd2
    except (ImportError, ModuleNotFoundError) as e:
        raise _CD2Unavailable("未找到 cd2 客户端（%s）" % e)
    base = str(cfg.get("cd2_base") or "").strip()
    if base:
        cd2.BASE = base
    cd2.TOKEN = str(cfg.get("cd2_token") or "")
    return cd2


def _cd2_upload(cfg, p123, final, folder_id):
    """用 CloudDrive2 把已下载文件复制到 123（destPath 必须是**已存在目录**）。

    返回 {file_id,size,name,folder_id,how:"cd2",dest}；file_id 尽力反查，查不到给空串。
    """
    folder = _folder_path(cfg)
    parent = int(cfg.get("emby_cid") or 6543013)
    # 先确保 123 侧目录存在，CD2 复制到此目录（不能是文件名）
    try:
        p123.ensure_folder_path(parent, folder)
    except Exception:
        pass
    root = str(cfg.get("cd2_root") or "/123云盘/EMBY").rstrip("/")
    dest_dir = root + "/" + folder
    try:
        timeout = max(30.0, float(cfg.get("cd2_timeout") or 900))
    except Exception:
        timeout = 900.0
    # CD2 看到的下载根是容器内挂载路径（/opt/aria2/downloads -> /aria2-downloads），
    # 传宿主机绝对路径会让 CD2 从 "/" 开始找 "opt" 而报 not found。
    download_root = str(cfg.get("download_root") or "/opt/aria2/downloads").rstrip("/")
    local_root = str(cfg.get("cd2_local_root") or "/aria2-downloads").rstrip("/")
    rel = os.path.relpath(final, download_root)
    if rel.startswith(".."):
        # 兼容 final 已是容器视角路径的情况（/downloads/<rel>，RPC dir 前缀即宿主机 download_root）
        _hit = None
        for _pref in ("/downloads/", local_root.strip("/") + "/"):
            _p = _pref if _pref.startswith("/") else "/" + _pref
            if final.startswith(_p):
                _hit = final[len(_p):]
                break
        if _hit is None or _hit.startswith(".."):
            raise RuntimeError("CD2 源路径不在下载根目录内：%s" % final)
        rel = _hit
    src = local_root + "/" + rel
    cd2 = _load_cd2(cfg)
    res = cd2.copy_file([src], dest_dir, conflict=1) or {}
    if str(res.get("status")) != "0" or not res.get("success"):
        raise RuntimeError("CD2 复制失败：status=%s errmsg=%s error=%s" % (
            res.get("status"), res.get("errmsg"), res.get("error")))
    name = os.path.basename(final)
    try:
        size = int(os.path.getsize(final))
    except Exception:
        size = 0
    deadline = time.time() + timeout
    while True:
        try:
            listing = cd2.list_dir(dest_dir, force=True) or {}
        except Exception:
            listing = {}
        for f in (listing.get("files") or []):
            if f.get("name") == name and int(f.get("size") or 0) >= size:
                file_id = ""
                try:
                    for it in p123._list_dir(folder_id):
                        if it.get("FileName") == name:
                            file_id = str(it.get("FileId") or "")
                            break
                except Exception:
                    pass
                return {"file_id": file_id, "size": size, "name": name,
                        "folder_id": folder_id, "how": "cd2", "dest": dest_dir}
        if time.time() > deadline:
            raise RuntimeError("CD2 复制超时（%d 秒）：%s" % (int(timeout), name))
        time.sleep(2)


def _torrent_b64(source):
    """aria2.addTorrent 的第一个参数是 **torrent 文件内容的 base64**，不是路径。

    live 事故：直接传 `/opt/aria2/ep01.torrent` 时 aria2 报 torrent 解码失败。
    """
    path = str(source or "")
    if not path or not os.path.exists(path):
        raise RuntimeError("torrent 文件不存在：%s" % (path or "(空路径)"))
    with open(path, "rb") as f:
        raw = f.read()
    if not raw:
        raise RuntimeError("torrent 文件为空：%s" % path)
    return base64.b64encode(raw).decode("ascii")


def _safe_dir_name(s):
    """任务目录名清洗：保留字母/数字/中文/`._-`，其余换 `_`；空则 `manual`。"""
    out = "".join(ch if (ch.isalnum() or ch in "._-") else "_" for ch in str(s or ""))
    out = out.strip("._-")
    return out or "manual"


def run(cfg):
    secret = _read_secret(cfg.get("rpc_secret_file") or "/opt/aria2/rpc-secret")
    url = str(cfg.get("rpc_url") or "http://127.0.0.1:6800").rstrip("/") + "/jsonrpc"
    root = cfg.get("download_root") or "/opt/aria2/downloads"
    try:
        poll = max(1.0, float(cfg.get("poll") or 5))
    except Exception:
        poll = 5.0
    try:
        timeout = max(1.0, float(cfg.get("timeout") or 21600))
    except Exception:
        timeout = 21600.0

    # 任务级独立目录：aria2 的 getFiles 路径天然落在 job 目录内，
    # 不再依赖 basename 猜测（task-79 的 live 残留问题）。
    # 注意：RPC 的 `dir` 必须是 **容器内路径**（容器挂载 downloads -> /downloads），
    # 传宿主绝对路径会让 aria2 在容器层新建同名目录，宿主上根本不存在。
    job_id = _safe_dir_name(cfg.get("job_id") or "manual_%d" % int(time.time()))
    host_dir = os.path.join(str(root), "job_" + job_id)

    # 磁盘空间预检：低于阈值直接判为环境失败，不建目录、不提交 aria2。
    # 否则 aria2 会在 file-allocation/写盘阶段报 "Write disk cache flush failure"，
    # 被上层当成内容失败累加 fail_count。
    try:
        min_free = float(cfg.get("min_free_gb") or 0)
    except Exception:
        min_free = 0.0
    free_gb = _free_gb(str(root))
    if min_free > 0 and free_gb is not None and free_gb < min_free:
        raise _InfraError(
            "VPS 磁盘剩余 %.1fGB，低于阈值 %.1fGB：已跳过下载（请清理 %s）"
            % (free_gb, min_free, root))

    try:
        os.makedirs(host_dir, exist_ok=True)
    except Exception as e:
        raise _InfraError("创建任务下载目录失败：%s（%s）" % (host_dir, e))

    # 整季包在 followedBy 之前无法知道文件索引；若默认 prealloc，会把整包
    # 所有文件一次性 fallocate（115G 级），在 select-file 生效前就 ENOSPC。
    opts = {"dir": "/downloads/job_" + job_id, "seed-time": "0",
            "follow-torrent": "mem", "file-allocation": "none"}
    kind = str(cfg.get("kind") or "magnet")
    if kind == "torrent":
        gid = _rpc(url, secret, "aria2.addTorrent", [_torrent_b64(cfg.get("source")), [], opts])
    else:
        gid = _rpc(url, secret, "aria2.addUri", [[str(cfg.get("source") or "")], opts])
    if not gid:
        raise RuntimeError("aria2 未返回 GID")

    nmap = {}
    for row in (cfg.get("name_map") or []):
        if isinstance(row, dict) and row.get("src"):
            nmap[str(row["src"])] = row

    deadline = time.time() + timeout
    last_pct = -1.0
    # 停滞检测：磁力无种子时 aria2 会一直 active 但 0B/s，旧实现要等满
    # ARIA2_VPS_TIMEOUT（默认 6 小时）才退出，期间占满一个订阅执行槽。
    try:
        stall = max(0.0, float(cfg.get("stall_sec") or 0))
    except Exception:
        stall = 0.0
    _last_progress = time.time()
    _last_done = -1
    while True:
        if time.time() > deadline:
            try:
                _rpc(url, secret, "aria2.forceRemove", [gid], timeout=10)
            except Exception:
                pass
            raise RuntimeError("aria2 下载超时（%d 秒）" % int(timeout))
        st = _rpc(url, secret, "aria2.tellStatus",
                  [gid, ["status", "completedLength", "totalLength",
                         "downloadSpeed", "errorCode", "errorMessage", "followedBy"]])
        status = (st or {}).get("status")
        done = int((st or {}).get("completedLength") or 0)
        total = int((st or {}).get("totalLength") or 0)
        pct = round(done * 100.0 / total, 1) if total > 0 else 0.0
        if done > _last_done:
            _last_done = done
            _last_progress = time.time()
        if stall > 0 and status == "active" and time.time() - _last_progress > stall:
            try:
                _rpc(url, secret, "aria2.forceRemove", [gid], timeout=10)
            except Exception:
                pass
            raise _StalledError(
                "磁力无下载进度（%.0f 分钟内 0 字节，可能无可用种子）：%s"
                % (stall / 60.0, str(cfg.get("source") or "")[:80]))
        if pct >= last_pct + 1.0 or status != "active":
            emit({"stage": "downloading", "pct": pct, "downloaded": done,
                  "size": total, "speed": int((st or {}).get("downloadSpeed") or 0),
                  "status": status})
            last_pct = pct
        if status == "complete":
            # 磁力：先完成的往往是 [METADATA] 任务，真正下载在 followedBy 的新 gid。
            _fb = (st or {}).get("followedBy") or []
            if _fb:
                nxt = str(_fb[0])
                if nmap:
                    # 不要 pause/unpause：部分 aria2 版本在 changeOption 后
                    # unpause 会再次进入 paused，worker 最终超时 forceRemove。
                    # active 状态下直接改 select-file 即可。
                    try:
                        _select_pack_files(url, secret, nxt, nmap)
                    except Exception as _e:
                        emit({"stage": "select_files", "gid": nxt, "error": str(_e)})
                emit({"stage": "metadata", "next": nxt})
                gid = nxt
                last_pct = -1.0
                continue
            break
        if status in ("error", "removed"):
            raise RuntimeError("aria2 任务结束状态 %s：%s" % (
                status, (st or {}).get("errorMessage") or (st or {}).get("errorCode") or ""))
        time.sleep(poll)

    files = _rpc(url, secret, "aria2.getFiles", [gid]) or []
    p123 = _pan123(cfg)
    parent = int(cfg.get("emby_cid") or 6543013)
    mode = str(cfg.get("upload_mode") or "cd2").strip().lower() or "cd2"

    # ---------- v2.31.0 整季包：一个 magnet 含多集，按 name_map 逐个重命名上传 ----------
    nmap = {}
    for row in (cfg.get("name_map") or []):
        if isinstance(row, dict) and row.get("src"):
            nmap[str(row["src"])] = row
    if cfg.get("pack") and nmap:
        folder_id = p123.ensure_folder_path(parent, _folder_path(cfg))
        # 种子内同集可能有多个版本（.mkv / .mp4）；name_map 已按「每集最大」筛好，
        # 这里再按 src 名精确匹配，避免误传无关文件。
        by_src = {}
        for f in (files or []):
            p = str(f.get("path") or "")
            base = os.path.basename(p)
            if not base or base.startswith("[METADATA]"):
                continue
            if base in nmap and base not in by_src:
                by_src[base] = f
        out_files, labels, failed = [], [], []
        for src, row in nmap.items():
            f = by_src.get(src)
            if not f:
                failed.append({"src": src, "error": "种子内未找到该文件"})
                continue
            try:
                path = _host_path(f["path"], root, _job_dir_of(cfg))
                size = int(f.get("length") or 0) or os.path.getsize(path)
                dst = str(row.get("dst") or "").strip()
                if dst and not os.path.splitext(dst)[1]:
                    dst = "%s%s" % (dst, os.path.splitext(path)[1])
                emit({"stage": "renaming", "file": os.path.basename(path), "dst": dst})
                final = _rename_to(path, dst)
                if not os.path.exists(final):
                    raise RuntimeError("重命名后文件不存在：%s" % final)
                emit({"stage": "uploading", "file": os.path.basename(final), "size": size,
                      "label": row.get("label") or ""})
                up = _upload_one(cfg, p123, final, size, folder_id, mode, timeout)
                up["label"] = str(row.get("label") or "")
                up["src"] = src
                out_files.append(up)
                if up.get("label"):
                    labels.append(up["label"])
            except Exception as e:
                failed.append({"src": src, "error": str(e)})
                emit({"stage": "file_failed", "file": src, "error": str(e)})
        if not out_files:
            raise RuntimeError("整季包没有任何文件上传成功：%s" % (
                "; ".join("%s=%s" % (x.get("src"), x.get("error")) for x in failed[:3]) or "无"))
        first = out_files[0]
        return {"ok": True, "pack": True, "file_id": str(first.get("file_id") or ""),
                "size": int(first.get("size") or 0), "name": first.get("name") or "",
                "folder_id": folder_id, "how": first.get("how") or "",
                "files": out_files, "labels": labels, "failed": failed,
                "dest": first.get("dest") or _folder_path(cfg)}

    # ---------- 单文件（原逻辑） ----------
    # D3-P2：单文件分支期望种子里只有「本集」这一个视频。传 need_files=1 让
    # _pick_file 在遇到多视频（其实是整季包却走了单文件分支）时显式失败。
    picked = _pick_file(files, need_files=1)
    path = _host_path(picked["path"], root, _job_dir_of(cfg))
    size = int(picked.get("length") or 0) or (os.path.getsize(path) if os.path.exists(path) else 0)
    emit({"stage": "renaming", "file": os.path.basename(path)})
    target = cfg.get("target_name") or ""
    if target and not os.path.splitext(str(target))[1]:
        target = "%s%s" % (target, os.path.splitext(path)[1])
    final = _rename_to(path, target)
    if not os.path.exists(final):
        raise RuntimeError("重命名后文件不存在：%s" % final)

    emit({"stage": "uploading", "file": os.path.basename(final), "size": size})
    folder_id = p123.ensure_folder_path(parent, _folder_path(cfg))
    up = _upload_one(cfg, p123, final, size, folder_id, mode, timeout)
    up["ok"] = True
    return up


def _upload_one(cfg, p123, final, size, folder_id, mode, timeout):
    """单个文件上传（cd2 复制优先，客户端缺失时降级 123 直传）。"""
    if mode == "pan123":
        # 旧直传：worker 直接调 123 OpenAPI 分片上传（CD2 任务列表不可见）
        ok, file_id, msg = p123.upload_file(final, folder_id, os.path.basename(final),
                                            timeout=max(600.0, timeout))
        if not ok:
            raise RuntimeError("123 上传失败：%s" % (msg or "未知错误"))
        return {"file_id": str(file_id), "size": size,
                "name": os.path.basename(final), "folder_id": folder_id, "how": msg}
    # 默认 cd2：由 VPS 上的 CloudDrive2 本地→123 复制，上传/复制任务在 CD2 可见
    try:
        return _cd2_upload(cfg, p123, final, folder_id)
    except _CD2Unavailable as e:
        # 旧部署未带 cd2 客户端时降级为 123 直传，保证任务不中断（部署新 worker 后自动走 CD2）
        emit({"stage": "uploading", "note": "cd2 客户端不可用，回退 123 直传：%s" % e})
        ok, file_id, msg = p123.upload_file(final, folder_id, os.path.basename(final),
                                            timeout=max(600.0, timeout))
        if not ok:
            raise RuntimeError("123 上传失败：%s" % (msg or "未知错误"))
        return {"file_id": str(file_id), "size": size,
                "name": os.path.basename(final), "folder_id": folder_id,
                "how": msg, "cd2_fallback": True}


def _job_dir_of(cfg):
    """与 run() 内同公式还原任务目录（用于收尾清理）。"""
    root = str(cfg.get("download_root") or "/opt/aria2/downloads")
    jid = _safe_dir_name(cfg.get("job_id") or "")
    return os.path.join(root, "job_" + jid) if jid else ""


def main():
    try:
        raw = sys.stdin.read()
        cfg = json.loads(raw or "{}")
    except Exception as e:
        emit({"ok": False, "error": "payload 解析失败：%s" % e})
        return 1
    try:
        res = run(cfg)
    except _InfraError as e:
        # 环境类失败：上层不计入 fail_count，只做短冷却。
        _cleanup_dir(_job_dir_of(cfg), keep=not bool(cfg.get("clean_on_fail")))
        emit({"ok": False, "infra": True, "error": str(e)})
        return 1
    except _StalledError as e:
        # 无进度：按"资源下不动"跳过，不占槽、不累加订阅失败次数。
        _cleanup_dir(_job_dir_of(cfg), keep=not bool(cfg.get("clean_on_fail")))
        emit({"ok": False, "stalled": True, "error": str(e)})
        return 1
    except Exception as e:
        _cleanup_dir(_job_dir_of(cfg), keep=not bool(cfg.get("clean_on_fail")))
        emit({"ok": False, "error": str(e)})
        return 1
    # 成功：默认回收任务目录，避免 VPS 磁盘被历史下载塞满。
    _cleanup_dir(_job_dir_of(cfg), keep=bool(cfg.get("keep_downloads")))
    emit(res)
    return 0


if __name__ == "__main__":
    sys.exit(main())

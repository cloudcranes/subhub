"""夸克下载队列 API —— qBittorrent 式下载管理（P1）。

M-04：把阻塞网络/AI/秒传/导出的重任务改为后台线程池执行，HTTP handler 立即
返回 {ok, job_id, ...}，前端轮询 GET /api/jobs/<id> 获取最终结果（detail 即 payload）。
"""
import os
import re
from concurrent.futures import ThreadPoolExecutor

from core import db, config
from core.errtext import safe_err
from services import downloader, title_ai, tmdb, library, episodes, fast123
from integrations import quark

# 后台工作池：默认 4 并发，可通过环境变量调节。与请求线程解耦，避免长任务占满 handler。
_DL_WORKERS = config.safe_int("SUBHUB_DL_WORKERS", 4, 1, 64)
_POOL = ThreadPoolExecutor(max_workers=max(1, _DL_WORKERS), thread_name_prefix="dljob")


def _legacy_downloader_enabled():
    """D-24：qBittorrent 式直链下载器（旧 downloader 子系统）默认关闭，需显式开启。"""
    v = str(config.g("SUBHUB_ENABLE_LEGACY_DOWNLOADER", "0") or "0").strip().lower()
    return v in ("1", "true", "yes", "on")


_LEGACY_DL_PATHS = ("/api/downloads", "/api/downloads/add",
                    "/api/downloads/control", "/api/downloads/clear")


def _top_name(tree):
    for n in tree:
        r = (n.get("rel") or n.get("name") or "").strip("/")
        if n.get("isDir") and "/" not in r:
            return r
    if tree:
        return ((tree[0].get("rel") or tree[0].get("name") or "").strip("/").split("/")[0])
    return ""


def _download_source_allowed(key):
    """R4-F P1-12：默认口径与 core/config.py `_DEFAULTS` / services.transfer._transfer_sources 对齐。

    R1 起迅雷云盘链路已废弃，默认只允许 123。此前这里默认 "123,xunlei"，与转存侧相反：
    .env 丢失或该键留空时，下载入口会把已废弃的迅雷源当成允许来源（转存侧却拒绝）。
    """
    raw = str(config.g("PAN_TRANSFER_SOURCES", "123") or "").strip()
    allow = [x.strip().lower() for x in re.split(r"[,;]", raw) if x.strip()]
    if not allow:
        allow = ["123"]
    return str(key or "").strip().lower() in allow


def _validate_target(target):
    """Phase4：校验 123 目标路径 target。

    target 会作为相对路径拼到 123 根（ensure_folder_path("0", target)）下建目录。
    为了防止把内容写到媒体库根以外的任意位置（如 "/etc"、含 ".." 逃逸、NUL），
    这里统一归一：拒 NUL、拒 "." / ".." 段、去掉首尾斜杠，返回相对路径（空串=根，
    表示沿用默认目录）。返回 (clean_target, ok)。
    """
    t = str(target or "").strip()
    if "\x00" in t:
        return "", False
    t = t.replace("\\", "/")
    segs = []
    for x in t.split("/"):
        if x in ("", "."):
            continue
        if x == "..":
            return "", False
        segs.append(x)
    return "/".join(segs), True


def _local_upload_allowed(path):
    """M-02：/api/downloads/fastlocal 服务端路径校验。

    只允许位于迅雷 spool 目录（xunlei_local.spool_root）或 SUBHUB_FASTLOCAL_ROOTS
    （逗号分隔的额外白名单根目录）之内的真实路径，realpath 归一后做前缀比对，
    杜绝通过任意本机路径把服务器文件上传到 123。返回真实路径，否则 None。
    A-36：SUBHUB_FASTLOCAL_ROOTS 仅在 XUNLEI_LOCAL_DOWNLOAD_ENABLED=1（fastlocal 开关开启）
    时才有实际作用；开关关闭时本校验不会被调用，该配置为死配置，仅保留兼容。
    """
    if not path:
        return None
    try:
        real = os.path.realpath(path)
    except Exception:
        return None
    roots = []
    try:
        from services import xunlei_local
        roots.append(xunlei_local.spool_root())
    except Exception:
        pass
    extra = str(config.g("SUBHUB_FASTLOCAL_ROOTS", "") or "")
    for r in extra.split(","):
        r = r.strip()
        if r:
            try:
                roots.append(os.path.realpath(r))
            except Exception:
                pass
    for root in roots:
        if not root:
            continue
        root = root.rstrip(os.sep)
        if real == root or real.startswith(root + os.sep):
            return real
    return None


def _submit(kind, target, fn):
    """投递阻塞任务到后台池。fn() 返回 (code, payload_dict)。

    任务生命周期写入 core.db.job：pending → running → done/fail，
    最终 payload 存入 job.detail（JSON），前端轮询 /api/jobs/<id> 读取。
    返回 (job_id, submitted_bool)。A-18：先插 job 再提交；插入失败(jid==0)即视为提交失败，
    返回 (0, False)，绝不再返回 (0, True) 让前端轮询不存在的 /api/jobs/0。
    """
    try:
        jid = db.add_job(kind, str(target or "")[:200], "pending", "任务已提交，等待执行")
    except Exception as e:
        print("downloads._submit add_job error kind=%s: %s" % (kind, e), flush=True)
        return 0, False
    if not jid:
        print("downloads._submit add_job returned jid=0 kind=%s" % kind, flush=True)
        return 0, False

    def _work():
        if jid:
            try:
                db.update_job(jid, "running", "执行中")
            except Exception:
                pass
        code = 500
        payload = {"ok": False, "error": "任务异常"}
        try:
            code, payload = fn()
        except Exception as e:
            code, payload = 500, {"ok": False, "error": safe_err(e)}
        if not jid:
            return
        if not isinstance(payload, dict):
            payload = {"ok": code == 200, "value": payload}
        ok = bool(payload.get("ok", code == 200)) and int(code) < 400
        status = "done" if ok else "fail"
        msg = payload.get("error") or payload.get("msg") or ("完成" if ok else "失败")
        try:
            db.update_job(jid, status, str(msg)[:480], payload)
        except Exception:
            pass

    try:
        _POOL.submit(_work)
        return jid, True
    except Exception as e:
        if jid:
            try:
                db.update_job(jid, "error", "投递失败: %s" % e)
            except Exception:
                pass
        return jid, False


def _accepted(h, kind, target, fn):
    """提交后台任务并立即返回 job_id 句柄。"""
    jid, ok = _submit(kind, target, fn)
    if not ok:
        # A-18：jid==0（数据库插入失败）与线程池投递失败都明确返回 500，不再伪造成功句柄。
        if not jid:
            h._json(500, {"ok": False, "error": "后台任务创建失败（数据库异常），请稍后重试"})
        else:
            h._json(500, {"ok": False, "error": "后台任务投递失败", "job_id": jid})
        return True
    h._json(200, {
        "ok": True,
        "job_id": jid,
        "async": True,
        "kind": kind,
        "status": "pending",
        "status_url": "/api/jobs/%d" % jid,
    })
    return True


def _worker_parse(ps, url, model):
    """解析分享（阻塞：预览 + AI 识别 + 本地库核对），返回 (code, payload)。"""
    pv = quark.preview_share(ps["shareId"], ps.get("pwd", ""))
    if not pv.get("success"):
        return 400, {"ok": False, "error": pv.get("error") or "分享解析失败"}
    tree = pv.get("tree") or []
    top = _top_name(tree)
    vids = [n for n in tree if not n.get("isDir") and downloader._is_video(n.get("name"))]
    files = []
    for n in vids[:400]:
        files.append({
            "rel": (n.get("rel") or n.get("name") or ""),
            "name": n.get("name") or "",
            "size": int(n.get("size") or 0),
        })
    samples = [f["name"] for f in files[:12]]
    from collections import Counter
    seas = Counter()
    for f in files[:200]:
        m = re.search(r"S(\d{1,2})E\d", f["name"], re.I)
        if m:
            seas[int(m.group(1))] += 1
    season_hint = (seas.most_common(1)[0][0] if seas else 0)
    res = title_ai.resolve(top or url, model=(model or "").strip(),
                           samples=samples, season_hint=season_hint)
    file_title = (res.get("tmdb") or {}).get("title") or res.get("query") or ""
    target_season = int(res.get("season") or season_hint or 0)
    share_pairs = []
    for f in files:
        try:
            pairs = episodes.eps_from_filename(f["name"]) or []
        except Exception:
            pairs = []
        if pairs:
            f["season"] = int(pairs[0][0] or target_season or 1)
            f["ep"] = int(pairs[0][1])
        else:
            f["season"] = target_season or 0
            f["ep"] = downloader._ep_no(f["name"])
        if f.get("ep"):
            share_pairs.append((f["season"], f["ep"]))
    lib = library.scan(file_title) if file_title else {"found": False, "path": "", "seasons": {}, "count": 0}
    lib_seasons = {}
    try:
        lib_seasons = {int(k): set(v) for k, v in (lib.get("seasons") or {}).items()}
    except Exception:
        lib_seasons = {}
    lib_set = set((sn, e) for sn, eps in lib_seasons.items() for e in eps)
    for f in files:
        f["exists"] = bool(f.get("ep")) and ((f.get("season"), f.get("ep")) in lib_set)
    share_set = set(share_pairs)
    missing_set = sorted(share_set - lib_set)
    have_set = share_set & lib_set
    return 200, {
        "library": {
            "found": lib.get("found"),
            "path": lib.get("path") or "",
            "seasons": {str(k): len(v) for k, v in lib_seasons.items()},
            "count": lib.get("count") or 0,
        },
        "share_episodes": len(share_set),
        "lib_have": len(have_set),
        "missing": [{"season": sn, "ep": e} for sn, e in missing_set],
        "lib_missing_count": len(missing_set),
        "ok": True,
        "share_id": ps["shareId"],
        "top_name": top,
        "file_count": len(vids),
        "files": files,
        "season_hint": season_hint,
        "file_title": file_title,
        "sample": samples[:8],
        "resolve": res,
    }


def handle(h, path, method, q, body):
    if path in _LEGACY_DL_PATHS and not _legacy_downloader_enabled():
        h._json(403, {"ok": False,
                      "error": "旧下载器已停用（SUBHUB_ENABLE_LEGACY_DOWNLOADER=0）"})
        return True
    if path == "/api/downloads" and method == "GET":
        h._json(200, downloader.list_tasks())
        return True

    if path == "/api/downloads/models" and method == "GET":
        h._json(200, title_ai.list_models())
        return True

    if path == "/api/downloads/search" and method == "GET":
        kw = (q.get("q") or [""])[0].strip()
        if not kw:
            h._json(400, {"ok": False, "error": "缺少 q"})
            return True
        try:
            cands = tmdb.search_candidates(kw, 10) or []
        except Exception as e:
            cands = []
            h._json(500, {"ok": False, "error": safe_err(e), "candidates": []})
            return True
        h._json(200, {"ok": True, "query": kw, "candidates": cands})
        return True

    if path == "/api/downloads/parse" and method == "POST":
        if not _download_source_allowed("quark"):
            h._json(403, {"ok": False, "error": "当前仅允许 123 云盘和迅雷云盘，夸克解析已禁用"})
            return True
        url = (body.get("url") or "").strip()
        pwd = (body.get("pwd") or "").strip()
        model = (body.get("model") or "").strip()
        if not url:
            h._json(400, {"ok": False, "error": "缺少分享链接 url"})
            return True
        # 纯正则解析（无网络）同步做，非法链接立刻 400，不打后台。
        ps = quark.parse_share(url, pwd)
        if not ps:
            h._json(400, {"ok": False, "error": "无法识别的夸克分享链接"})
            return True
        return _accepted(h, "dl_parse", url, lambda: _worker_parse(ps, url, model))

    if path == "/api/downloads/check123" and method == "POST":
        url = (body.get("url") or "").strip()
        pwd = (body.get("pwd") or "").strip()
        names = body.get("names")
        if not url:
            h._json(400, {"ok": False, "error": "缺少分享链接 url"})
            return True

        def _w():
            res = downloader.check_123(url, pwd, names if isinstance(names, list) else None) or {"ok": False, "error": "无返回"}
            return (200 if res.get("ok") else 400), res
        return _accepted(h, "dl_check123", url, _w)

    if path == "/api/downloads/preview123" and method == "POST":
        url = (body.get("url") or "").strip()
        pwd = (body.get("pwd") or "").strip()
        if not url:
            h._json(400, {"ok": False, "error": "缺少分享链接 url"})
            return True

        def _w():
            res = fast123.preview_123(url, pwd, only_video=bool(body.get("only_video", True))) or {"ok": False, "error": "无返回"}
            return (200 if res.get("ok") else 400), res
        return _accepted(h, "dl_preview123", url, _w)

    if path == "/api/downloads/save123share" and method == "POST":
        url = (body.get("url") or "").strip()
        pwd = (body.get("pwd") or "").strip()
        target = (body.get("target") or "").strip()
        eps = body.get("episodes")
        if not url:
            h._json(400, {"ok": False, "error": "缺少分享链接 url"})
            return True
        target, _tok = _validate_target(target)
        if not _tok:
            h._json(400, {"ok": False, "error": "target 路径非法（不允许 .. 或空字节）"})
            return True

        def _w():
            res = fast123.save_123_share(url, pwd, target_path=target,
                                         only_video=bool(body.get("only_video", True)),
                                         episodes=eps if isinstance(eps, list) else None,
                                         trigger_strm=bool(body.get("strm", True)),
                                         library=bool(body.get("library", True))) or {"ok": False, "error": "无返回"}
            return (200 if res.get("ok") else 400), res
        return _accepted(h, "dl_save123share", url, _w)

    if path == "/api/downloads/export" and method == "POST":
        # F-P2-6：夸克分享 → 清单入口同样受来源白名单约束（此前只有 add 有门禁）。
        if not _download_source_allowed("quark"):
            h._json(403, {"ok": False, "error": "当前仅允许 123 云盘来源，夸克分享已禁用"})
            return True
        url = (body.get("url") or "").strip()
        pwd = (body.get("pwd") or "").strip()
        if not url:
            h._json(400, {"ok": False, "error": "缺少分享链接 url"})
            return True

        def _w():
            res = fast123.export_manifest(url, pwd, only_video=bool(body.get("only_video", True))) or {"ok": False, "error": "无返回"}
            return (200 if res.get("ok") else 400), res
        return _accepted(h, "dl_export", url, _w)

    if path == "/api/downloads/fastsave" and method == "POST":
        url = (body.get("url") or "").strip()
        pwd = (body.get("pwd") or "").strip()
        target = (body.get("target") or "").strip()
        files = body.get("files")
        if not (isinstance(files, list) and files) and not url:
            h._json(400, {"ok": False, "error": "缺少 url 或 files 清单"})
            return True
        target, _tok = _validate_target(target)
        if not _tok:
            h._json(400, {"ok": False, "error": "target 路径非法（不允许 .. 或空字节）"})
            return True
        have_files = isinstance(files, list) and bool(files)
        # F-P2-6：无 files（走夸克分享 url 拉清单）时同样受来源白名单约束；
        # 纯 files 清单（已导出的 123 清单）不涉及夸克来源，放行。
        if not have_files and not _download_source_allowed("quark"):
            h._json(403, {"ok": False, "error": "当前仅允许 123 云盘来源，夸克分享已禁用"})
            return True

        def _w():
            if have_files:
                res = fast123.save_manifest(files, target_path=target)
            else:
                res = fast123.save_from_share(url, pwd, target_path=target,
                                              only_video=bool(body.get("only_video", True)))
            res = res or {"ok": False, "error": "无返回"}
            return (200 if res.get("ok") else 400), res
        return _accepted(h, "dl_fastsave", (url or ("files:%d" % len(files or []))), _w)

    if path == "/api/downloads/fastlocal" and method == "POST":
        # A-36：本接口仅在 XUNLEI_LOCAL_DOWNLOAD_ENABLED=1 时可用；同时
        # SUBHUB_FASTLOCAL_ROOTS 仅在开关开启时生效（关闭时是死配置，仅保留占位）。
        if str(config.g("XUNLEI_LOCAL_DOWNLOAD_ENABLED", "0") or "0").strip() != "1":
            h._json(403, {"ok": False, "error": "NAS 本地上传已禁用，请使用 VPS qBittorrent 磁力下载"})
            return True
        dirpath = (body.get("path") or "").strip()
        target = (body.get("target") or "").strip()
        target, _tok = _validate_target(target)
        if not _tok:
            h._json(400, {"ok": False, "error": "target 路径非法（不允许 .. 或空字节）"})
            return True
        # M-02：收紧为仅允许 spool/白名单根目录内的真实路径，避免任意本机文件外传。
        real = _local_upload_allowed(dirpath)
        if not real:
            h._json(403, {"ok": False, "error": "路径不在允许的本地目录内"})
            return True

        def _w():
            res = fast123.save_local(real, target_path=target) or {"ok": False, "error": "无返回"}
            return (200 if res.get("ok") else 400), res
        return _accepted(h, "dl_fastlocal", real, _w)

    if path == "/api/downloads/add" and method == "POST":
        if not _download_source_allowed("quark"):
            h._json(403, {"ok": False, "error": "当前仅允许 123 云盘来源，夸克下载已禁用"})
            return True
        url = (body.get("url") or "").strip()
        pwd = (body.get("pwd") or "").strip()
        subdir = (body.get("dir") or "").strip()
        name = (body.get("name") or "").strip()
        title = (body.get("title") or "").strip()
        rename = bool(body.get("rename"))
        skip_existing = bool(body.get("skip_existing"))
        try:
            season = int(body.get("season") or 0)
        except Exception:
            season = 0
        if not url:
            h._json(400, {"ok": False, "error": "缺少分享链接 url"})
            return True
        skip_123 = body.get("skip_123")

        def _w():
            res = downloader.add_from_share(url, pwd, subdir, name=name, rename=rename,
                                            season=season, title=title, skip_existing=skip_existing,
                                            skip_123=skip_123 if isinstance(skip_123, list) else None) or {"ok": False, "error": "无返回"}
            return (200 if res.get("ok") else 400), res
        return _accepted(h, "dl_add", url, _w)

    if path == "/api/downloads/control" and method == "POST":
        try:
            tid = int(body.get("id") or 0)
        except Exception:
            tid = 0
        action = (body.get("action") or "").strip()
        if not tid or not action:
            h._json(400, {"ok": False, "error": "缺少 id/action"})
            return True
        h._json(200, downloader.control(tid, action))
        return True

    if path == "/api/downloads/clear" and method == "POST":
        h._json(200, downloader.clear_done())
        return True

    return False

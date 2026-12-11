"""123 秒传导入（参考 TgtoDrive 的「JSON 文件清单 / 本地文件秒传」思路）。

核心：不必把文件下载到本地，只要能拿到每个文件的 md5+大小+相对路径，
就可以直接向 123 云盘 upload_request 探测秒传（Reuse），命中即入库并保留目录结构。

能力：
- export_manifest(url, pwd): 从夸克分享导出文件清单（含 md5/size/rel），不下载。
- save_manifest(files, target_path): 按清单逐文件对 123 发起秒传，命中入库，未命中列入 need_download。
- save_from_share(url, pwd, target_path): export + save 一步完成。
- save_local(dirpath, target_path): 本地目录文件计算 md5 后秒传到 123（TgtoDrive ptto123 思路）。
"""
import os
import time
import hashlib

from integrations import quark, pan123
from services import episodes as _epsmod
from core import metrics
from core import parallel

_VIDEO_EXT = {"mp4", "mkv", "avi", "mov", "ts", "m2ts", "flv", "wmv", "webm",
              "rmvb", "rm", "iso", "mpg", "mpeg", "m4v", "asf", "3gp", "vob"}

# T-05：迅雷/同步盘生成的侧车与系统垃圾文件，目录上传时必须跳过，避免把 .xlinfo/.sync_info 传到 123。
_SIDECAR_SUFFIXES = (".xlinfo", ".sync_info")


def _is_sidecar(name):
    n = str(name or "").strip().lower()
    if not n:
        return True
    base = os.path.basename(n)
    if base in (".ds_store", "thumbs.db"):
        return True
    return n.endswith(_SIDECAR_SUFFIXES)


def _is_video(name):
    n = (name or "").lower()
    return "." in n and n.rsplit(".", 1)[-1] in _VIDEO_EXT


def _md5_file(path):
    h = hashlib.md5()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def _norm_md5(v):
    # 统一交给 pan123.decode_md5：兼容 hex32 / base64-16字节，命中返回 s 否则 ""
    return pan123.decode_md5(v)


def export_manifest(url, pwd="", only_video=True, max_nodes=2000):
    """从夸克分享导出文件清单（不下载）。返回 {ok,total,files:[{name,rel,size,md5}]}。"""
    ps = quark.parse_share(url, pwd)
    if not ps:
        return {"ok": False, "error": "无法识别的夸克分享链接"}
    pv = quark.preview_share(ps["shareId"], ps.get("pwd", ""), max_nodes=max_nodes)
    if not pv.get("success"):
        return {"ok": False, "error": pv.get("error") or "分享解析失败"}
    tree = pv.get("tree") or []
    files = [n for n in tree if not n.get("isDir")]
    if only_video:
        files = [n for n in files if _is_video(n.get("name"))]
    if not files:
        return {"ok": False, "error": "分享中没有可秒传的文件"}
    try:
        links = quark.get_file_links(ps["shareId"], pv.get("stoken"), files)
    except Exception as e:
        return {"ok": False, "error": "获取 md5 失败：%s" % e}
    out = []
    for n in files:
        info = links.get(n.get("fid")) or {}
        out.append({
            "name": n.get("name") or "",
            "rel": (n.get("rel") or n.get("name") or "").strip("/"),
            "size": int(info.get("size") or n.get("size") or 0),
            "md5": _norm_md5(info.get("md5")),
        })
    top = ""
    if out:
        top = out[0]["rel"].split("/")[0] if "/" in out[0]["rel"] else ""
    if top:
        pfx = top + "/"
        for f in out:
            if f["rel"].startswith(pfx):
                f["rel"] = f["rel"][len(pfx):]
    return {"ok": True, "share_id": ps["shareId"], "top_name": top,
            "total": len(out), "files": out,
            "missing_md5": [f["name"] for f in out if not f["md5"]]}


def save_manifest(files, target_path="", target_pid="0", max_files=2000, sleep=0.15):
    """按清单逐文件对 123 秒传，保留相对目录结构。

    files: [{name, rel, size, md5|etag}]
    target_path: 在 123 根下的相对目录（如 '国漫/数码宝贝 BEATBREAK (2025)'）；空则用 target_pid。
    """
    if not files:
        return {"ok": False, "error": "清单为空"}
    if target_path:
        base = pan123.ensure_folder_path("0", target_path)
    else:
        base = str(target_pid or "0")
    reused, need, errors = [], [], []
    subset = files[:max_files]
    # 先顺序解析每项并建目录（避免并发建目录竞争产生重复目录），缓存 dir->pid
    tasks = []
    dir_cache = {}
    for f in subset:
        name = f.get("name") or os.path.basename(f.get("rel") or "")
        rel = (f.get("rel") or name).strip("/")
        size = int(f.get("size") or 0)
        md5 = _norm_md5(f.get("md5") or f.get("etag") or f.get("hash"))
        if not md5:
            need.append({"name": name, "rel": rel, "size": size, "reason": "无 md5，无法秒传"})
            continue
        d = os.path.dirname(rel)
        try:
            if d:
                if d not in dir_cache:
                    dir_cache[d] = pan123.ensure_folder_path(base, d)
                pid = dir_cache[d]
            else:
                pid = base
        except Exception as e:
            errors.append({"name": name, "error": "建目录失败：%s" % e})
            continue
        tasks.append({"name": name, "rel": rel, "size": size, "md5": md5, "pid": pid})

    def _one(t):
        try:
            dd = pan123.upload_request(t["pid"], t["name"], t["size"], t["md5"])
            fid = str(((dd.get("Info") or {}).get("FileId")) or dd.get("FileId") or dd.get("fileId") or "")
            if dd.get("Reuse") and fid and fid != "0":
                return ("reuse", {"name": t["name"], "rel": t["rel"], "fileId": fid, "size": t["size"]})
            return ("need", {"name": t["name"], "rel": t["rel"], "size": t["size"], "reason": "123 无此文件，需下载上传"})
        except Exception as e:
            return ("error", {"name": t["name"], "error": str(e)})

    for r in parallel.pmap(_one, tasks):
        if not r:
            continue
        kind, payload = r
        if kind == "reuse":
            reused.append(payload)
        elif kind == "need":
            need.append(payload)
        else:
            errors.append(payload)
    try:
        metrics.inc("fast_checks", 1)
        metrics.inc("fast_reuse", len(reused))
        metrics.inc("fast_miss", len(need))
    except Exception:
        pass
    # A-06：ok 不再恒 True。秒传命中(reused)>0 且无错误且无截断才算完整成功；
    # 其余（全 miss / 有错误 / 被 max_files 截断）如实反映，并给出 partial/processed/truncated。
    processed = len(subset)
    truncated = len(files) > processed
    ok = (len(reused) > 0) and (len(errors) == 0) and not truncated
    partial = (len(need) > 0) or (len(errors) > 0) or truncated
    if ok:
        status = "ok"
    elif len(errors) > 0:
        status = "error"
    elif truncated:
        status = "truncated"
    elif len(need) > 0:
        status = "all_miss"
    else:
        status = "empty"
    return {"ok": ok, "partial": partial, "status": status,
            "target_path": target_path, "target_pid": base,
            "total": len(files), "total_count": len(files),
            "processed_count": processed, "truncated": truncated,
            "reused_count": len(reused),
            "need_download_count": len(need), "error_count": len(errors),
            "reused": reused, "need_download": need, "errors": errors}


def save_from_share(url, pwd="", target_path="", only_video=True, target_pid="0"):
    """夸克分享 → 导出清单 → 123 秒传（不下载）。"""
    man = export_manifest(url, pwd, only_video=only_video)
    if not man.get("ok"):
        return man
    if not target_path:
        target_path = man.get("top_name") or ""
    res = save_manifest(man["files"], target_path=target_path, target_pid=target_pid)
    res.update({"share_id": man.get("share_id"), "top_name": man.get("top_name"),
                "export_total": man.get("total"), "missing_md5": man.get("missing_md5")})
    return res


def save_local(path, target_path="", target_pid="0"):
    """本地文件/目录 → 123 云盘：直接走 CD2 直传（服务端秒传，不计算 md5）。"""
    from services import cd2x
    if not path or not os.path.exists(path):
        return {"ok": False, "error": "本地路径不存在：%s" % path}
    dest = "/123云盘" + ("/" + target_path.strip("/") if target_path else "")
    if os.path.isfile(path):
        pairs = [(path, os.path.basename(path))]
    else:
        pairs = []
        for root, _, fns in os.walk(path):
            for fn in fns:
                if _is_sidecar(fn):
                    continue
                p2 = os.path.join(root, fn)
                rel = os.path.relpath(p2, path).replace(os.sep, "/")
                pairs.append((p2, rel))
    if not pairs:
        return {"ok": False, "error": "目录内没有文件"}
    results = []
    okc = failc = 0
    for p2, rel in pairs:
        sub = dest
        d = os.path.dirname(rel)
        if d:
            sub = dest + "/" + d.replace(os.sep, "/")
        r = cd2x.upload_local(p2, sub, name=os.path.basename(p2))
        results.append(r)
        if r.get("ok"):
            okc += 1
        else:
            failc += 1
    return {"ok": failc == 0, "uploaded_count": okc, "fail_count": failc,
            "target": dest, "results": results[:50]}


# ---------------- 123 云盘分享：预检 / 逐文件转存（不下载）----------------
import re as _re


def parse_123(url, pwd=""):
    """从 123 分享链接解析 (share_key, pwd)。支持 /s/<key> 与 ?pwd=。"""
    url = (url or "").strip()
    m = _re.search(r"/s/([A-Za-z0-9_-]+)", url)
    key = m.group(1) if m else url
    if not pwd:
        mm = _re.search(r"[?&]pwd=([A-Za-z0-9]+)", url)
        if mm:
            pwd = mm.group(1)
    return key, pwd


_P123_HOSTS = ("123pan.com", "123684.com", "123865.com", "123912.com",
               "www.123pan.com", "www.123684.com", "www.123865.com", "www.123912.com")


def is_123(url):
    """判断一个链接是否 123 云盘分享。

    D3-P2：旧实现只要 URL 里出现 "/s/" 且不含 quark 就判为 123（甚至裸 "s/xxx" 也算），
    任何别的网盘的 /s/<id> 分享（如 alipan、115、caiyun）都会被误判成 123，
    然后拿一个不存在的 shareKey 去打 123 接口，报出误导性的「分享解析失败」。
    现在只认 123 的官方域名与裸 shareKey。
    """
    u = (url or "").strip().lower()
    if not u:
        return False
    if u.startswith("s/"):
        return bool(_re.match(r"^s/[A-Za-z0-9_-]+$", u))
    m = _re.match(r"^(?:https?://)?([^/?#]+)", u)
    host = (m.group(1) if m else "").split(":")[0]
    if not host:
        return False
    host = host.lower()
    return any(host == h or host.endswith("." + h) for h in _P123_HOSTS)


def preview_123(url_or_key, pwd="", only_video=True, max_nodes=2000):
    """读取 123 分享文件清单（含 etag/fileId/s3/size），不转存不下载。"""
    key, pwd = parse_123(url_or_key, pwd)
    pv = pan123.preview_share(key, pwd, depth=3, max_nodes=max_nodes)
    if not pv.get("success"):
        return {"ok": False, "error": pv.get("error") or "123 分享解析失败", "share_key": key}
    files = []
    for n in pv.get("tree") or []:
        if n.get("isDir"):
            continue
        if only_video and not _is_video(n.get("name")):
            continue
        files.append({"name": n.get("name") or "", "rel": (n.get("rel") or "").strip("/"),
                      "size": int(n.get("size") or 0), "etag": n.get("etag") or "",
                      "fileId": n.get("fileId"), "s3": n.get("s3") or "",
                      "storage": n.get("storage") or ""})
    top = files[0]["rel"].split("/")[0] if files and "/" in files[0]["rel"] else ""
    if top:
        pfx = top + "/"
        for f in files:
            if f["rel"].startswith(pfx):
                f["rel"] = f["rel"][len(pfx):]
    return {"ok": True, "share_key": key, "share_name": pv.get("share_name") or "",
            "top_name": top, "total": len(files), "files": files,
            "truncated": bool(pv.get("truncated"))}


def save_123_share(url_or_key, pwd="", target_path="", only_video=True,
                   episodes=None, max_files=500, trigger_strm=False, library=True,
                   rename=True, season=1):
    """把 123 分享中的视频逐个 save_share 到我们的 123 账号（保留目录结构），不下载。

    episodes: 可选，只转存这些集号（用于只补缺集），如 [1,2,3]（按文件名 SxxEyy 解析）。
    """
    pv = preview_123(url_or_key, pwd, only_video=only_video)
    if not pv.get("ok"):
        return pv
    key = pv["share_key"]
    files = pv["files"]
    # D3-09：分享预览被截断（翻页上限或 max_nodes）时，files 只是子集。
    # 旧实现拿这份子集直接转存，调用方以为「分享就这么大」，缺的集永远补不上，
    # 还会因为 ok 判定看 truncated 而被当成普通部分成功继续跑。这里直接中止。
    if pv.get("truncated"):
        return {"ok": False, "status": "truncated", "truncated": True, "partial": True,
                "share_key": key, "total": len(files), "total_count": len(files),
                "processed_count": 0, "saved_count": 0, "fail_count": 0,
                "saved": [], "failed": [],
                "error": "123 分享预览被截断（目录过大或翻页达上限），已中止而不是漏转；"
                         "请缩小范围或分批转存"}
    if episodes:
        want = set(int(x) for x in episodes)
        keep = []
        for f in files:
            e = None
            try:
                pairs = _epsmod.eps_from_filename(f["name"])
                if pairs:
                    e = int(pairs[0][1])
            except Exception:
                e = None
            if e is None:
                m = _re.search(r"(?<!\d)(\d{1,4})(?!\d)", f["name"])
                if m:
                    e = int(m.group(1))
            if e in want:
                keep.append(f)
        files = keep
    if not files:
        return {"ok": False, "error": "没有可转存的文件", "share_key": key}
    if not target_path:
        target_path = pv.get("top_name") or pv.get("share_name") or key
    if library:
        tp = target_path.strip("/")
        if not (tp == "EMBY" or tp.startswith("EMBY/")):
            target_path = "EMBY/" + tp
    base = pan123.ensure_folder_path("0", target_path)
    saved, fail = [], []
    for f in files[:max_files]:
        d = os.path.dirname(f["rel"])
        try:
            pid = pan123.ensure_folder_path(base, d) if d else base
            ok, nid, msg = pan123.save_share(key, pwd, f, pid)
            if ok:
                saved.append({"name": f["name"], "rel": f["rel"], "fileId": nid})
            else:
                fail.append({"name": f["name"], "error": msg})
        except Exception as e:
            fail.append({"name": f["name"], "error": str(e)})
    # A-06：ok 不再恒 True。至少保存成功 1 个且无失败且无截断才算完整成功。
    processed = min(len(files), max_files)
    truncated = len(files) > processed
    ok = (len(saved) > 0) and (len(fail) == 0) and not truncated
    partial = (len(fail) > 0) or truncated
    res = {"ok": ok, "partial": partial, "share_key": key, "target_path": target_path, "target_pid": base,
           "total": len(files), "total_count": len(files),
           "processed_count": processed, "truncated": truncated,
           "saved_count": len(saved), "fail_count": len(fail), "saved": saved, "failed": fail}
    if not ok and not fail:
        res["status"] = "all_fail" if not saved else "partial"
    if rename and saved:
        _rf = _rename_saved(saved, target_path, season)
        res["rename_failed_count"] = len(_rf)
        if _rf:
            res["rename_failed"] = _rf[:20]
    return res


def _rename_saved(saved, target_path, season):
    """按 `<剧名> SxxExx.ext` 重命名已保存文件；返回失败列表 [{name,error}]。

    pan123.rename 返回 False 不抛异常，旧实现完全静默 → 调用方以为已重命名。
    """
    tp2 = str(target_path).strip("/")
    if tp2.startswith("EMBY/"):
        tp2 = tp2[5:]
    parts = tp2.split("/", 1)
    nm = parts[1] if len(parts) > 1 else ""
    if not nm:
        return []
    import re as _re2
    for ent in saved:
        orig = ent.get("name") or ""
        m = _re2.search(r"E(\d+)", orig, _re2.I) or _re2.match(r"(\d{1,4})", orig)
        ep = int(m.group(1)) if m else 0
        if ep <= 0:
            continue
        ext = (orig.rsplit(".", 1)[-1] if "." in orig else "mp4")
        new = "%s S%02dE%02d.%s" % (nm, int(season), ep, ext)
        try:
            if pan123.rename(ent["fileId"], new):
                ent["renamed"] = new
            else:
                ent["rename_error"] = "重命名失败"
        except Exception as e:
            ent["rename_error"] = str(e) or e.__class__.__name__
    return [{"name": e.get("name"), "error": e.get("rename_error")}
            for e in saved if e.get("rename_error")]


# ---------------- 本地生成 .strm（TgtoDrive 式：本程序直接建立播放索引）----------------

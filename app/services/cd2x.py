"""CD2 跨云中转：迅雷分享 → CD2 秒存/直传 → 123 云盘（服务端复制，不占本地盘）。

职责边界：
- 只做「其他云盘 → 123」的中转；123 原生分享转存仍走 pan/pan123。
- 迅雷分享用 AddSharedLink 秒存到独立暂存目录 _subhub_xl，复制完成后清理。
"""
import re
import time
import uuid

from core import config
from integrations import cd2, pan

XL_CLOUD = "/迅雷云盘"
XL_ROOT = XL_CLOUD + "/_subhub_xl"


def _dirs(path):
    r = cd2.list_dir(path, force=True)
    return [f for f in (r.get("files") or []) if f.get("isDirectory")]


def _entries(path):
    """A-07：返回目录下全部条目（含文件），用于正确检测新增内容。"""
    r = cd2.list_dir(path, force=True)
    return list(r.get("files") or [])


def ensure_root():
    try:
        if not any(f.get("name") == "_subhub_xl" for f in _dirs(XL_CLOUD)):
            cd2.create_folder(XL_CLOUD, "_subhub_xl")
    except Exception:
        pass
    return XL_ROOT


def clean_root():
    """A-20：只清理「TTL 过期且无活动上传任务」的暂存槽，避免误删进行中的中转。"""
    ensure_root()
    try:
        ttl_h = float(config.g("CD2_XL_SLOT_TTL_HOURS", "24") or 24)
    except Exception:
        ttl_h = 24.0
    cutoff_ms = (time.time() - max(0.0, ttl_h) * 3600.0) * 1000.0
    # 收集 CD2 上传队列中仍在进行（未完成）的任务目标目录
    active_dests = []
    try:
        up = cd2.get_upload_list(page=1, per=200, get_all=True).get("uploadFiles") or []
        for t in up:
            if t.get("status") in ("Completed", "Failed", "Canceled", "Done"):
                continue
            try:
                if int(t.get("transfered") or 0) < int(t.get("size") or 1):
                    active_dests.append(str(t.get("destPath") or ""))
            except Exception:
                pass
    except Exception:
        pass
    for f in _dirs(XL_ROOT):
        name = f.get("name") or ""
        full = f.get("fullPath") or (XL_ROOT + "/" + name)
        # 槽名形如 <毫秒时间戳> 或 <毫秒时间戳>_<随机hex>
        try:
            ts = float(name.split("_", 1)[0])
        except Exception:
            ts = None
        if ts is None or ts > cutoff_ms:
            continue  # 无时间戳（非本模块槽）或尚未过期 → 保留
        if any(d == full or d.startswith(full + "/") for d in active_dests):
            continue  # 有活动上传任务 → 保留
        try:
            purge_temp(full)
        except Exception:
            pass


def search(keyword, limit=8):
    """搜索迅雷分享，按完整包/清晰度打分排序。"""
    try:
        d = pan.pansou_search(keyword, "xunlei")
    except Exception:
        return []
    mb = ((d.get("data") or {}).get("merged_by_type") or {}) if isinstance(d, dict) else {}
    links = mb.get("xunlei") or []

    def _score(it):
        n = it.get("note") or ""
        s = 0
        if re.search(r"全\s*\d+\s*集|全集|全\d+集|\d+\s*集全", n):
            s += 60
        if re.search(r"4K|2160", n, re.I):
            s += 40
        elif re.search(r"1080", n):
            s += 20
        if re.search(r"HDR|杜比|Atmos|高码", n, re.I):
            s += 8
        return s

    out = []
    for it in links:
        u = (it.get("url") or "").strip()
        if "pan.xunlei.com" not in u and "xunlei.com/s/" not in u:
            continue
        out.append({"url": u, "pwd": it.get("password") or it.get("pwd") or "",
                    "note": it.get("note") or "", "score": _score(it)})
    out.sort(key=lambda x: -x["score"])
    return out[:limit]


def new_slot():
    """创建独立暂存槽，返回槽路径。A-20：毫秒时间戳 + 随机后缀，避免并发毫秒撞名。"""
    ensure_root()
    suffix = uuid.uuid4().hex[:8]
    slot = XL_ROOT + "/" + str(int(time.time() * 1000)) + "_" + suffix
    cd2.create_folder(XL_ROOT, slot.rsplit("/", 1)[-1])
    return slot


def stage(url, pwd="", slot=None):
    """把迅雷分享秒存到暂存目录，返回实际目录 path/name。"""
    slot = slot or new_slot()
    before = {f.get("name") for f in _entries(slot)}
    r = cd2.add_shared_link(url, pwd or "", slot)
    if not r.get("ok"):
        return {"ok": False, "msg": "迅雷秒存失败：" + str(r.get("errmsg") or r.get("status"))}
    for _ in range(40):
        time.sleep(1)
        now = _entries(slot)
        new = [f for f in now if f.get("name") not in before]
        if new:
            # 优先取目录（剧集/文件夹），其次取文件
            f = next((x for x in new if x.get("isDirectory")), new[0])
            return {"ok": True, "path": f.get("fullPath") or (slot + "/" + f.get("name")),
                    "name": f.get("name"), "count": len(new), "slot": slot}
    return {"ok": False, "msg": "迅雷秒存超时：目录未出现"}


def tree(path, base=None, depth=0):
    """递归列出目录，返回节点 [{name,size,isDir,rel,fullPath}]。"""
    if base is None:
        base = path
    out = []
    if depth > 6:
        return out
    r = cd2.list_dir(path, force=True)
    for f in (r.get("files") or []):
        name = f.get("name") or ""
        fp = f.get("fullPath") or (path.rstrip("/") + "/" + name)
        rel = fp[len(base):].lstrip("/") if fp.startswith(base) else name
        isd = bool(f.get("isDirectory"))
        out.append({"name": name, "size": int(f.get("size") or 0), "isDir": isd,
                    "rel": rel, "fullPath": fp})
        if isd:
            out.extend(tree(fp, base, depth + 1))
    return out


def copy_files(src_paths, dest_path):
    if isinstance(src_paths, str):
        src_paths = [src_paths]
    r = cd2.copy_file(src_paths, dest_path)
    return {"ok": bool(r.get("success") or r.get("status") == "0"), "raw": r}


def wait_copy(dest_path, expect_names=None, timeout=None):
    """等 CD2 上传/复制任务完成：看目标目录文件出现 & upload 队列无该目录活动任务。"""
    timeout = int(timeout or config.g("PAN_XL_TIMEOUT", "5400") or 5400)
    expect = set(expect_names or [])
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            files = {f.get("name") for f in (cd2.list_dir(dest_path, force=True).get("files") or [])
                     if not f.get("isDirectory")}
        except Exception:
            files = set()
        tasks = []
        try:
            tasks = [t for t in (cd2.get_upload_list(page=1, per=100, get_all=True).get("uploadFiles") or [])
                     if (t.get("destPath") or "").startswith(dest_path.rstrip("/") + "/")]
        except Exception:
            pass
        active = [t for t in tasks if t.get("status") not in ("Completed", "Failed", "Canceled", "Done") and int(t.get("transfered") or 0) < int(t.get("size") or 1)]
        failed = [t for t in tasks if t.get("status") in ("Failed", "Canceled")]
        if failed and not active:
            return {"ok": False, "msg": "CD2 复制任务失败：%s" % (
                failed[0].get("name") or failed[0].get("error") or "未知错误"), "last": last}
        done_ok = (not expect or expect.issubset(files)) and not active
        last = {"files": len(files), "active": len(active),
                "progress": sum(int(t.get("transfered") or 0) for t in tasks),
                "total": sum(int(t.get("size") or 0) for t in tasks)}
        if done_ok and files:
            return {"ok": True, "files": sorted(files), **last}
        time.sleep(3)
    return {"ok": False, "msg": "CD2 复制超时", "last": last}


def purge_temp(path=None):
    """删除迅雷云盘临时/暂存目录。

    用户要求：迅雷云盘删除文件时直接永久删除，避免进入回收站。
    只对 `/迅雷云盘/...` 使用 DeleteFilePermanently；其他云盘保持原有
    DeleteFile 语义，避免误改 123 等云盘的删除策略。
    """
    if not path:
        return {"ok": False, "error": "purge_temp 需要显式 path"}
    try:
        is_xl = str(path).startswith(XL_CLOUD + "/")
        r = cd2.delete_permanent(path) if is_xl else cd2.delete_path(path)
        ok = bool(r.get("success") or r.get("status") == "0")
        return {"ok": ok, "permanent": is_xl, "raw": r}
    except Exception as e:
        return {"ok": False, "error": str(e), "permanent": str(path).startswith(XL_CLOUD + "/")}


def cleanup(path=None):
    """A-20：强制要求显式 path；未提供时不做任何清理（避免误清全量暂存槽）。

    迅雷暂存槽统一走永久删除，避免回收站持续膨胀。
    """
    if not path:
        return {"ok": False, "error": "cleanup 需要显式 path"}
    return purge_temp(path)


# ---------------- 本地文件 → CD2(123云盘) 直传（服务端秒传，不计算 md5）----------------
import os as _os

CD123 = "/123云盘"


def ensure_cd2_path(path):
    """确保 CD2 虚拟目录存在（path 形如 /123云盘/EMBY/日番/剧名）。返回最终目录。"""
    parts = [p for p in str(path).strip("/").split("/") if p]
    if not parts:
        return "/"
    cur = "/" + parts[0]
    for name in parts[1:]:
        files = [f for f in (cd2.list_dir(cur, force=True).get("files") or [])
                 if f.get("isDirectory")]
        if not any(f.get("name") == name for f in files):
            cd2.create_folder(cur, name)
        cur = cur + "/" + name
    return cur


def upload_local(local_path, dest_dir, name=None, chunk=4 * 1024 * 1024, progress=None):
    """把本地文件通过 CD2 的 CreateFile+WriteToFile+CloseFile 直传到 123 云盘。
    CD2/123 服务端自行做 hash 秒传，本端只读本地字节，不计算 md5。"""
    name = name or _os.path.basename(local_path)
    ensure_cd2_path(dest_dir)
    size = _os.path.getsize(local_path)
    cr = cd2.create_file(dest_dir, name)
    if cr.get("status") != "0" or not cr.get("handle"):
        return {"ok": False, "error": "CreateFile 失败: %s" % (cr.get("errmsg") or cr.get("status")),
                "name": name, "path": dest_dir + "/" + name}
    h = cr["handle"]
    pos = 0
    try:
        with open(local_path, "rb") as fh:
            while pos < size:
                buf = fh.read(chunk)
                if not buf:
                    break
                w = cd2.write_file(h, pos, buf)
                if w.get("status") != "0":
                    cd2.close_file(h)
                    return {"ok": False, "error": "WriteToFile 失败: %s" % (w.get("errmsg") or w.get("status")),
                            "name": name, "path": dest_dir + "/" + name}
                pos += len(buf)
                if progress:
                    try:
                        progress(pos, size)
                    except Exception:
                        pass
        cd2.close_file(h)
    except Exception as e:
        try:
            cd2.close_file(h)
        except Exception:
            pass
        return {"ok": False, "error": str(e), "name": name, "path": dest_dir + "/" + name}
    return {"ok": True, "name": name, "path": dest_dir + "/" + name, "size": size}

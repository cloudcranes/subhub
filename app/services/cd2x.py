"""CD2 跨云中转：迅雷分享 → CD2 秒存/直传 → 123 云盘（服务端复制，不占本地盘）。

职责边界：
- 只做「其他云盘 → 123」的中转；123 原生分享转存仍走 pan/pan123。
- 迅雷分享用 AddSharedLink 秒存到独立暂存目录 _subhub_xl，复制完成后清理。
"""
import re
import threading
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
    """A-07：返回目录下全部条目（含文件），用于正确检测新增内容。

    D3-P2：列举失败时返回 None 而不是 []——`[]` 会被上层当成「目录是空的」，
    进而把失败当成正常结果（秒存判超时、clean_root 误判无活动上传、暂存判空）。
    """
    try:
        r = cd2.list_dir(path, force=True) or {}
    except Exception as e:
        _alert_outage(path, "列举异常：%s" % e)
        return None
    if str(r.get("status") or "") not in ("", "0"):
        _alert_outage(path, "status=%s %s" % (r.get("status"), r.get("errmsg") or ""))
        return None
    return list(r.get("files") or [])


def _alert_outage(path, why):
    """CD2 不可用是全链路故障（秒存/清理/等待都依赖列举），必须告警而不是只返回 None。"""
    try:
        from core import alert as _alert
        _alert.fire("cd2.outage", "SubHub CD2 列举失败", "path=%s\n%s" % (path, str(why)[:200]))
    except Exception:
        pass


def ensure_root():
    try:
        if not any(f.get("name") == "_subhub_xl" for f in _dirs(XL_CLOUD)):
            cd2.create_folder(XL_CLOUD, "_subhub_xl")
    except Exception:
        pass
    return XL_ROOT


_UPLOAD_DONE = ("Completed", "Failed", "Canceled", "Done")


def upload_tasks(per=100, max_pages=50, path_prefix=None):
    """D3-02：翻页读全 CD2 上传队列，而不是只看第 1 页。

    旧实现固定 `page=1`，队列一旦超过一页（100/200 条），后面的活动任务就看不见：
    `clean_root` 会把「仍有活动上传」的暂存槽当空闲删掉（误删中转），
    `wait_copy` 会以为没有活动任务而提前判完成（漏文件就入库）。

    返回 (tasks, truncated)：
    - tasks 只包含 destPath 以 path_prefix 开头的条目（None 表示不过滤）；
    - truncated=True 表示翻到 max_pages 仍未取完，结果可能不完整，调用方必须当失败处理。
    """
    out = []
    total = None
    page = 1
    truncated = False
    while page <= max(1, int(max_pages or 1)):
        r = cd2.get_upload_list(page=page, per=per, get_all=True)
        if r.get("status") not in (None, "", "0"):
            # 中途失败：返回半截列表会让调用方误判，标记截断由上层中止。
            truncated = True
            break
        batch = r.get("uploadFiles") or []
        if total is None:
            try:
                total = int(r.get("totalCount") or 0) or None
            except Exception:
                total = None
        for t in batch:
            if path_prefix:
                if not str(t.get("destPath") or "").startswith(path_prefix):
                    continue
            out.append(t)
        if not batch:
            break
        if total is not None and page * int(per or 1) >= total:
            break
        page += 1
    if page > max(1, int(max_pages or 1)):
        truncated = True
    return out, truncated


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
    up, _up_trunc = upload_tasks(per=200, path_prefix=XL_ROOT + "/")
    for t in up:
        if t.get("status") in _UPLOAD_DONE:
            continue
        try:
            if int(t.get("transfered") or 0) < int(t.get("size") or 1):
                active_dests.append(str(t.get("destPath") or ""))
        except Exception:
            pass
    if _up_trunc:
        # D3-02：上传队列没取全时无法判断哪个槽仍在使用；宁可本轮不清理，
        # 也不能把正在中转的槽永久删除（下次 TTL 到期再清）。
        print("[cd2x] clean_root 跳过：CD2 上传队列翻页未取全", flush=True)
        return
    _slots = _entries(XL_ROOT)
    if _slots is None:
        # D3-P2：列举失败时不能当成「没有槽」而静默跳过，也不能拿空列表继续跑。
        print("[cd2x] clean_root 跳过：列举暂存根目录失败（CD2 不可用）", flush=True)
        return
    for f in [x for x in _slots if x.get("isDirectory")]:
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
    """创建独立暂存槽，返回槽路径。A-20：毫秒时间戳 + 随机后缀，避免并发毫秒撞名。

    D3-P2：旧实现丢弃 create_folder 的返回值，CD2 拒绝建目录（鉴权失效、磁盘满、
    同名冲突）时照样返回一个不存在的槽，后续 add_shared_link 落到别处或直接失败，
    排查时完全看不到「建槽就失败了」。现在失败直接抛，由调用方按错误处理。
    """
    ensure_root()
    suffix = uuid.uuid4().hex[:8]
    slot = XL_ROOT + "/" + str(int(time.time() * 1000)) + "_" + suffix
    leaf = slot.rsplit("/", 1)[-1]
    r = cd2.create_folder(XL_ROOT, leaf) or {}
    ok = bool(r.get("success")) or str(r.get("status") or "") == "0"
    if not ok:
        raise RuntimeError("创建 CD2 暂存槽失败：%s" % (r.get("errmsg") or r.get("status") or "unknown"))
    return slot


def stage(url, pwd="", slot=None):
    """把迅雷分享秒存到暂存目录，返回实际目录 path/name。"""
    slot = slot or new_slot()
    _b0 = _entries(slot)
    if _b0 is None:
        return {"ok": False, "msg": "暂存槽列举失败（CD2 不可用），无法判断秒存结果", "slot": slot}
    before = {f.get("name") for f in _b0}
    r = cd2.add_shared_link(url, pwd or "", slot)
    if not r.get("ok"):
        return {"ok": False, "msg": "迅雷秒存失败：" + str(r.get("errmsg") or r.get("status"))}
    for _ in range(40):
        time.sleep(1)
        now = _entries(slot)
        if now is None:
            # D3-P2：列举失败不能当成「还没有新条目」，否则 40 秒空等后报「超时」，
            # 掩盖真正的 CD2 故障（鉴权/网络）。这里立刻失败并给出原因。
            return {"ok": False, "msg": "迅雷秒存后列举暂存槽失败（CD2 不可用）", "slot": slot}
        new = [f for f in now if f.get("name") not in before]
        if new:
            # 优先取目录（剧集/文件夹），其次取文件
            f = next((x for x in new if x.get("isDirectory")), new[0])
            return {"ok": True, "path": f.get("fullPath") or (slot + "/" + f.get("name")),
                    "name": f.get("name"), "count": len(new), "slot": slot}
    return {"ok": False, "msg": "迅雷秒存超时：目录未出现"}


_TREE_MAX_NODES = 5000
_TREE_TRUNC = threading.local()


def tree(path, base=None, depth=0, max_nodes=None):
    """递归列出目录，返回节点 [{name,size,isDir,rel,fullPath}]。

    D3-P2：旧实现只有 depth>6 一个刹车，单层目录条目数完全不受限；一个上万文件的
    分享目录会让 list_dir 结果全量驻留内存并拼成巨型 dict，且没有「没列全」的标记。
    现在加节点上限，超限时整棵树作废（返回 []）并由 `last_tree_truncated()` 透出，
    调用方据此中止而不是拿半棵树当完整清单去规划转存。
    """
    root = base is None
    if root:
        base = path
        _TREE_TRUNC.v = False
    cap = _TREE_MAX_NODES if max_nodes is None else int(max_nodes)
    out = []
    if depth > 6:
        _TREE_TRUNC.v = True
        return out
    r = cd2.list_dir(path, force=True)
    for f in (r.get("files") or []):
        name = f.get("name") or ""
        fp = f.get("fullPath") or (path.rstrip("/") + "/" + name)
        rel = fp[len(base):].lstrip("/") if fp.startswith(base) else name
        isd = bool(f.get("isDirectory"))
        out.append({"name": name, "size": int(f.get("size") or 0), "isDir": isd,
                    "rel": rel, "fullPath": fp})
        if len(out) >= cap:
            _TREE_TRUNC.v = True
            return [] if root else out
        if isd:
            out.extend(tree(fp, base, depth + 1, max_nodes=cap))
            if _TREE_TRUNC.v:
                return [] if root else out
    return out


def last_tree_truncated():
    """上一次顶层 tree() 调用是否因为节点上限/深度上限没列全。"""
    return bool(getattr(_TREE_TRUNC, "v", False))


def copy_files(src_paths, dest_path):
    if isinstance(src_paths, str):
        src_paths = [src_paths]
    r = cd2.copy_file(src_paths, dest_path)
    return {"ok": bool(r.get("success") or r.get("status") == "0"), "raw": r}


def wait_copy(dest_path, expect_names=None, timeout=None):
    """等 CD2 上传/复制任务完成：看目标目录文件出现 & upload 队列无该目录活动任务。"""
    timeout = int(timeout or config.g("PAN_XL_TIMEOUT", "5400") or 5400)
    expect = set(expect_names or [])
    prefix = dest_path.rstrip("/") + "/"
    deadline = time.time() + timeout
    last = None
    while time.time() < deadline:
        try:
            files = {f.get("name") for f in (cd2.list_dir(dest_path, force=True).get("files") or [])
                     if not f.get("isDirectory")}
        except Exception:
            files = set()
        # D3-02：翻页读全上传队列；取不全时不能判「无活动任务」，否则会提前宣告完成。
        tasks, _trunc = upload_tasks(per=100, path_prefix=prefix)
        active = [t for t in tasks if t.get("status") not in _UPLOAD_DONE
                  and int(t.get("transfered") or 0) < int(t.get("size") or 1)]
        failed = [t for t in tasks if t.get("status") in ("Failed", "Canceled")]
        if failed and not active:
            return {"ok": False, "msg": "CD2 复制任务失败：%s" % (
                failed[0].get("name") or failed[0].get("error") or "未知错误"), "last": last}
        done_ok = (not expect or expect.issubset(files)) and not active and not _trunc
        last = {"files": len(files), "active": len(active),
                "queue_truncated": bool(_trunc),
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
    CD2/123 服务端自行做 hash 秒传，本端只读本地字节，不计算 md5。

    D3-01：旧实现有三处「假成功」——
      ① WriteToFile 只看 status，不比对返回的 written 字节数；
      ② CloseFile 的返回值直接丢弃（success=False 也算成功）；
      ③ 全程无条件 ok:True，调用方（services/fast123.py:224-231）据此累加
         uploaded_count，最终入库数与实际落盘数不符。
    现在：written 必须等于本次写入长度、CloseFile 必须 success、且回查目标目录
    里同名文件存在且大小一致，三条全过才 ok。
    """
    name = name or _os.path.basename(local_path)
    ensure_cd2_path(dest_dir)
    size = _os.path.getsize(local_path)
    path = dest_dir.rstrip("/") + "/" + name
    cr = cd2.create_file(dest_dir, name)
    if cr.get("status") != "0" or not cr.get("handle"):
        return {"ok": False, "error": "CreateFile 失败: %s" % (cr.get("errmsg") or cr.get("status")),
                "name": name, "path": path}
    h = cr["handle"]
    pos = 0

    def _fail(msg):
        try:
            cd2.close_file(h)
        except Exception:
            pass
        return {"ok": False, "error": msg, "name": name, "path": path}

    try:
        with open(local_path, "rb") as fh:
            while pos < size:
                buf = fh.read(chunk)
                if not buf:
                    break
                w = cd2.write_file(h, pos, buf)
                if w.get("status") != "0":
                    return _fail("WriteToFile 失败: %s" % (w.get("errmsg") or w.get("status")))
                # D3-01①：CD2 会返回实际写入字节数，短写必须当失败，否则文件残缺入库。
                try:
                    _wrote = int(w.get("written") if w.get("written") is not None else len(buf))
                except Exception:
                    _wrote = len(buf)
                if _wrote and _wrote != len(buf):
                    return _fail("WriteToFile 短写：写入 %d / 期望 %d（偏移 %d）"
                                 % (_wrote, len(buf), pos))
                pos += len(buf)
                if progress:
                    try:
                        progress(pos, size)
                    except Exception:
                        pass
        cl = cd2.close_file(h) or {}
        # D3-01②：CloseFile 的 success 是落盘确认，不能丢。
        if cl.get("status") not in (None, "", "0") or cl.get("success") is False:
            return {"ok": False, "name": name, "path": path,
                    "error": "CloseFile 失败: %s" % (cl.get("error") or cl.get("errmsg")
                                                     or cl.get("status") or "success=false")}
    except Exception as e:
        return _fail(str(e))
    # D3-01③：回查落盘（同名文件存在且大小一致），避免「返回成功但目录里没有文件」。
    try:
        got = [f for f in (cd2.list_dir(dest_dir, force=True).get("files") or [])
               if not f.get("isDirectory") and f.get("name") == name]
        if not got:
            return {"ok": False, "name": name, "path": path,
                    "error": "上传后回查失败：目标目录没有该文件（CD2 可能尚未落盘）"}
        gsz = int(got[0].get("size") or 0)
        if gsz and gsz != size:
            return {"ok": False, "name": name, "path": path,
                    "error": "上传后回查大小不一致：远端 %d / 本地 %d" % (gsz, size)}
    except Exception as e:
        return {"ok": False, "name": name, "path": path, "error": "上传后回查异常：%s" % e}
    return {"ok": True, "name": name, "path": path, "size": size}

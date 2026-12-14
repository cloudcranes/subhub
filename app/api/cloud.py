"""123 云盘媒体库文件管理（列目录 / 重命名 / 建目录 / 删除）+ strm 触发。

路径统一以 `/123云盘/EMBY` 为根；目录浏览优先走 CloudDrive2 加速，异常时回退 123 原生接口。
"""

from core import config, db, log
from core.errtext import safe_err
from integrations import pan, pan123, cd2

ROOT_PREFIX = "/123云盘/EMBY"


def _mgmt_denied(h):
    """A-01：handler 内兜底管理面鉴权（直接调用 handler、绕过 _dispatch 时）。"""
    try:
        from app import handler_mgmt_denied
        return handler_mgmt_denied(h)
    except Exception:
        # D4-P2：鉴权兜底异常时 fail-closed，避免异常路径绕过管理面。
        return True


def _audit(h, action, **kv):
    """A-24：破坏性/敏感操作审计日志（操作者 IP、动作、路径）。"""
    try:
        ca = getattr(h, "client_address", None)
        ip = ""
        if isinstance(ca, (tuple, list)):
            ip = str(ca[0] or "")
        elif ca:
            ip = str(ca)
        parts = ["ip=%s" % (ip or "-"), "action=%s" % action]
        for k, v in kv.items():
            parts.append("%s=%r" % (k, v))
        log.info("audit.cloud", " ".join(parts))
    except Exception:
        pass


def _clean(p):
    p = (p or ROOT_PREFIX).strip()
    if not p.startswith("/"):
        p = "/" + p
    # A-01/Phase4：拒绝路径穿越。CD2/123 是否折叠 ".." 在不同后端不一致，
    # 若放任 "/123云盘/EMBY/../x" 通过，ROOT_PREFIX 前缀校验会被绕过（逃逸到根）。
    # 任何 "." / ".." 段直接判非法（抛 ValueError，由调用方转 4xx），并拒绝 NUL。
    if "\x00" in p:
        raise ValueError("非法路径：包含空字节")
    segs = []
    for x in p.split("/"):
        if x in ("", "."):
            continue
        if x == "..":
            raise ValueError("非法路径：不允许 .. 路径穿越")
        segs.append(x)
    return "/" + "/".join(segs) if segs else "/"


def _root_id():
    fid = str(config.g("EMBY_CID") or "")
    if not fid:
        raise RuntimeError("EMBY_CID 未配置")
    return fid


def _children(fid):
    return pan123._list_dir(fid)


def _list_cd2(path):
    """CD2 浏览 123 目录（CD2 对同一路径只做一次目录查询，明显快于逐段解析）。"""
    r = cd2.list_dir(path, force=True)
    if str(r.get("status")) != "0":
        raise RuntimeError(r.get("errmsg") or "CD2 列目录失败")
    items = []
    for f in r.get("files") or []:
        nm = f.get("name") or ""
        items.append({"name": nm, "path": _path_of(path, nm),
                      "isDir": bool(f.get("isDirectory")), "size": int(f.get("size") or 0),
                      "fileId": str(f.get("id") or "")})
    items.sort(key=lambda x: (not x["isDir"], x["name"].lower()))
    return items


def _resolve(path):
    """返回 (folder_id, item)；根路径返回 (EMBY_CID, None)。"""
    p = _clean(path)
    if p in ("/123云盘", "/123云盘/EMBY", "/EMBY"):
        return _root_id(), None
    if not p.startswith(ROOT_PREFIX + "/"):
        raise RuntimeError("路径必须在 %s 下" % ROOT_PREFIX)
    rel = p[len(ROOT_PREFIX) + 1:]
    cur = _root_id()
    item = None
    for seg in [x for x in rel.split("/") if x]:
        found = None
        for it in _children(cur):
            if it.get("FileName") == seg and int(it.get("Type") or 0) == 1:
                found = it
                break
        if not found:
            raise RuntimeError("目录不存在：%s" % seg)
        item = found
        cur = str(found.get("FileId"))
    return cur, item


def _path_of(parent_path, name):
    base = _clean(parent_path).rstrip("/")
    return (base + "/" + name).replace("//", "/")


def _resolve_any(path):
    """返回 (parent_id, item, is_dir)；目录逻辑同 _resolve，但最后一段允许是文件。

    CD2 不可用时手动重命名要走 123 原生 rename，而旧 _resolve 只认目录（Type=1），
    重命名文件必然报「目录不存在」→ 文件重命名静默失效。
    """
    p = _clean(path)
    if p in ("/123云盘", "/123云盘/EMBY", "/EMBY"):
        return _root_id(), None, True
    if not p.startswith(ROOT_PREFIX + "/"):
        raise RuntimeError("路径必须在 %s 下" % ROOT_PREFIX)
    rel = p[len(ROOT_PREFIX) + 1:]
    segs = [x for x in rel.split("/") if x]
    cur = _root_id()
    item = None
    for i, seg in enumerate(segs):
        last = (i == len(segs) - 1)
        found = None
        for it in _children(cur):
            if (it.get("FileName") or "") != seg:
                continue
            typ = int(it.get("Type") or 0)
            if typ == 1 or (last and typ == 2):
                found = it
                break
        if not found:
            raise RuntimeError(("文件不存在：" if last else "目录不存在：") + seg)
        item = found
        if int(found.get("Type") or 0) == 1:
            cur = str(found.get("FileId"))
    return cur, item, int((item or {}).get("Type") or 1) == 1


def _strm_target(p, new_name):
    """从 `/123云盘/EMBY/<cat>/<show>/...` 解析 (category, show)；改剧名目录时用新名。"""
    try:
        cp = _clean(p)
    except ValueError:
        return "", ""
    rel = cp[len(ROOT_PREFIX) + 1:] if cp.startswith(ROOT_PREFIX + "/") else cp[len(ROOT_PREFIX):].lstrip("/")
    segs = [x for x in rel.split("/") if x]
    if len(segs) < 2:
        return "", ""
    cat, show = segs[0], segs[1]
    if len(segs) == 2 and new_name:
        show = new_name
    return cat, show


def _trigger_strm_best_effort(p, new_name):
    """重命名成功后 best-effort 触发 strm 增量（不等待，避免阻塞 300s）。"""
    cat, show = _strm_target(p, new_name)
    if not cat or not show:
        return ""
    try:
        from services import strm as _strm
        _strm.trigger(cat, show)
        return "triggered"
    except Exception as e:
        log.err("cloud.rename.strm", e, "%s/%s" % (cat, show))
        return "failed"


def handle(h, path, method, q, body):
    # Phase4：_clean 现在会对 "." / ".." / NUL 抛 ValueError；在入口统一兜底转 400，
    # 避免异常冒泡成 500 或泄露内部堆栈。
    def _safe_clean(val):
        try:
            return _clean(val), True
        except ValueError as e:
            h._json(400, {"success": False, "error": str(e)})
            return None, False

    if path == "/api/cloud/list" and method == "GET":
        p, _ok = _safe_clean((q.get("path") or [ROOT_PREFIX])[0])
        if not _ok:
            return True
        if not (p == ROOT_PREFIX or p.startswith(ROOT_PREFIX + "/")):
            h._json(403, {"success": False, "error": "path 超出媒体库根目录范围"})
            return True
        try:
            items = _list_cd2(p)
            h._json(200, {"success": True, "path": p, "items": items, "via": "cd2"})
        except Exception as e_cd2:
            try:
                fid, _ = _resolve(p)
                items = []
                for x in _children(fid):
                    nm = x.get("FileName") or ""
                    items.append({
                        "name": nm,
                        "path": _path_of(p, nm),
                        "isDir": int(x.get("Type") or 0) == 1,
                        "size": int(x.get("Size") or 0),
                        "fileId": str(x.get("FileId") or ""),
                    })
                items.sort(key=lambda x: (not x["isDir"], x["name"].lower()))
                h._json(200, {"success": True, "path": p, "items": items, "via": "pan123",
                              "cd2_error": str(e_cd2)[:120]})
            except Exception as e:
                h._json(200, {"success": False, "path": p, "items": [], "error": safe_err(e)})
        return True

    if path == "/api/cloud/rename" and method == "POST":
        if _mgmt_denied(h):
            h._json(403, {"success": False, "error": "forbidden"})
            return True
        p, nn = body.get("path", ""), (body.get("new_name") or "").strip()
        if not p or not nn:
            h._json(400, {"error": "path 和 new_name 必填"})
            return True
        _cleanp, _ok = _safe_clean(p)
        if not _ok:
            return True
        if not (_cleanp == ROOT_PREFIX or _cleanp.startswith(ROOT_PREFIX + "/")):
            h._json(403, {"success": False, "error": "path 超出媒体库根目录范围"})
            return True
        if _cleanp == ROOT_PREFIX:
            h._json(400, {"success": False, "error": "invalid path"})
            return True
        p = _cleanp
        _audit(h, "cloud_rename", path=p, new_name=nn)
        # 先算完 via/ok/strm，再统一响应一次：旧实现分支内先 _json，strm 状态来不及进响应体。
        _strm_state, _via, _err, ok = "skipped", "cd2", "", False
        try:
            r = cd2.rename_file(p, nn)
            if str(r.get("status")) == "0" and r.get("success"):
                ok = True
            else:
                # CD2 不可用时走 123 原生 rename；_resolve_any 允许最后一段是文件，
                # 否则重命名文件必然报「目录不存在」。
                _via = "pan123"
                _, item, _is_dir = _resolve_any(p)
                ok = bool(item) and pan123.rename(item.get("FileId"), nn)
                _err = "" if ok else "重命名失败"
            if ok:
                # 重命名后 strm 需重生成：只触发不等待，失败不影响重命名结果。
                _strm_state = _trigger_strm_best_effort(p, nn) or "skipped"
            _resp = {"success": ok, "via": _via, "strm": _strm_state}
            if not ok:
                _resp["error"] = _err or "重命名失败"
            # 先响应，再 best-effort 审计/通知：DB 锁或磁盘错误不得改写重命名结果。
            h._json(200, _resp)
            if ok:
                try:
                    from services import episode_learning
                    episode_learning.observe_cloud_rename(p, nn)
                except Exception as e:
                    log.err("cloud.rename.learn", e, "%s → %s" % (p, nn))
            try:
                db.add_job("cloud_rename", p, "done" if ok else "fail", "%s → %s" % (p, nn),
                           detail={"strm": _strm_state}
                           if _strm_state in ("triggered", "failed") else None)
            except Exception as e:
                log.err("cloud.rename.job", e, "%s → %s" % (p, nn))
            if not ok:
                try:
                    db.add_notif("err", "重命名失败 · %s → %s" % (p, nn), kind="cloud_rename", target=p)
                except Exception as e:
                    # A-39：失败通知写入是关键告警路径，写失败需记录。
                    log.err("cloud.rename.notif", e)
        except Exception as e:
            try:
                db.add_job("cloud_rename", p, "fail", str(e))
            except Exception as e1:
                log.err("cloud.rename.job", e1, "%s → %s" % (p, nn))
            try:
                db.add_notif("err", "重命名异常 · %s：%s" % (p, str(e)[:120]), kind="cloud_rename", target=p)
            except Exception as e2:
                # A-39：异常通知写入失败需记录（审计/告警写路径）。
                log.err("cloud.rename.notif_exc", e2)
            h._json(200, {"success": False, "error": safe_err(e), "strm": _strm_state})
        return True

    if path == "/api/cloud/mkdir" and method == "POST":
        # Phase4：建目录属破坏性/管理操作，补管理面鉴权（原来完全缺失）。
        if _mgmt_denied(h):
            h._json(403, {"success": False, "error": "forbidden"})
            return True
        parent, name = body.get("parent", ""), (body.get("name") or "").strip()
        if not name:
            h._json(400, {"error": "name 必填"})
            return True
        # name 不允许含分隔符/穿越，避免在 CD2/123 上建出越权目录。
        if ("/" in name) or ("\\" in name) or name in (".", "..") or "\x00" in name:
            h._json(400, {"success": False, "error": "name 非法"})
            return True
        # parent 必须落在媒体库根目录下（与 list/rename/delete 同口径）。
        _parentp, _ok = _safe_clean(parent)
        if not _ok:
            return True
        if not (_parentp == ROOT_PREFIX or _parentp.startswith(ROOT_PREFIX + "/")):
            h._json(403, {"success": False, "error": "parent 超出媒体库根目录范围"})
            return True
        parent = _parentp
        _audit(h, "cloud_mkdir", path=parent, name=name)
        try:
            r = cd2.create_folder(parent, name)
            if str(r.get("status")) == "0" and r.get("success"):
                h._json(200, {"success": True, "paths": r.get("paths") or [], "via": "cd2"})
            else:
                fid, _ = _resolve(parent)
                new_id = pan123.ensure_folder(fid, name)
                h._json(200, {"success": True, "fileId": new_id, "via": "pan123"})
        except Exception as e:
            h._json(200, {"success": False, "error": safe_err(e)})
        return True

    if path == "/api/cloud/delete" and method == "POST":
        # A-01：管理面鉴权 + 范围校验（公网无令牌拒绝；仅允许 ROOT_PREFIX 下路径）
        if _mgmt_denied(h):
            h._json(403, {"success": False, "error": "forbidden"})
            return True
        p = body.get("path", "")
        _cleanp, _ok = _safe_clean(p)
        if not _ok:
            return True
        if not (_cleanp == ROOT_PREFIX or _cleanp.startswith(ROOT_PREFIX + "/")):
            h._json(200, {"success": False, "error": "path 超出媒体库根目录范围"})
            return True
        if _cleanp == ROOT_PREFIX:
            h._json(200, {"success": False, "error": "invalid path"})
            return True
        _audit(h, "cloud_delete", path=_cleanp)
        p = _cleanp
        try:
            _, item = _resolve(p)
            ok = pan123.trash_item(item)
            db.add_job("cloud_delete", p, "done" if ok else "fail", "移入回收站")
            if not ok:
                try:
                    db.add_notif("err", "删除失败 · %s" % p, kind="cloud_delete", target=p)
                except Exception:
                    pass
            h._json(200, {"success": ok, "error": "" if ok else "删除失败"})
        except Exception as e:
            db.add_job("cloud_delete", p, "fail", str(e))
            try:
                db.add_notif("err", "删除异常 · %s：%s" % (p, str(e)[:120]), kind="cloud_delete", target=p)
            except Exception:
                pass
            h._json(200, {"success": False, "error": safe_err(e)})
        return True

    if path == "/api/strm/run" and method == "POST":
        try:
            ss = pan.ss_run("123")
            db.add_job("strm_run", "123", "done", str(ss)[:200])
            h._json(200, {"ok": True, "strm": ss})
        except Exception as e:
            db.add_job("strm_run", "123", "fail", str(e))
            try:
                db.add_notif("err", "strm 生成失败 · %s" % str(e)[:120], kind="strm_run", target="123")
            except Exception:
                pass
            h._json(200, {"ok": False, "error": safe_err(e)})
        return True
    return False

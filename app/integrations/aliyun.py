"""阿里云盘 Web API 客户端（纯标准库）。

用途：把阿里云盘分享转存到自己的阿里云盘，再由 CloudDrive2 的
「阿里云盘Open → 123云盘」跨云复制（哈希秒传）落到 123 库。

鉴权：
  ALIYUN_REFRESH_TOKEN  (必填，.env)
  ALIYUN_DRIVE_ID       (可选，默认取 refresh 返回的 default_drive_id)
刷新后的 access_token / refresh_token 缓存在 app 目录 aliyun_token.json。
"""
import json
import os
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from core.net import force_ipv4 as _force_ipv4
_force_ipv4()

BASE = os.environ.get("ALIYUN_API_BASE", "https://api.aliyundrive.com")
_APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_TOKEN_FILE = os.path.join(_APP_DIR, "aliyun_token.json")
_state = {"access_token": "", "refresh_token": "", "expires_at": 0, "drive_id": ""}
_LOCK = threading.RLock()


def reload_env():
    global BASE
    BASE = os.environ.get("ALIYUN_API_BASE", "https://api.aliyundrive.com")
    _state["access_token"] = ""
    _state["expires_at"] = 0


def _load_cache():
    try:
        with open(_TOKEN_FILE, "r", encoding="utf-8") as f:
            d = json.load(f)
        _state.update({k: d.get(k, _state[k]) for k in _state})
    except Exception:
        pass
    # D3-P2：旧实现无条件用环境变量覆盖缓存里的 refresh_token。阿里云每次刷新都会
    # 轮换 refresh_token，用旧值覆盖会把刚存下的新 token 打回旧值，下一次刷新即失效
    # （多进程/多次 refresh 后彻底登不上）。改为：仅当缓存里没有可用 refresh_token
    # 时才用环境变量引导一次。
    if os.environ.get("ALIYUN_REFRESH_TOKEN") and not _state.get("refresh_token"):
        _state["refresh_token"] = os.environ["ALIYUN_REFRESH_TOKEN"]
    if os.environ.get("ALIYUN_DRIVE_ID") and not _state.get("drive_id"):
        _state["drive_id"] = os.environ["ALIYUN_DRIVE_ID"]


def _save_cache():
    try:
        with open(_TOKEN_FILE, "w", encoding="utf-8") as f:
            json.dump(_state, f, ensure_ascii=False)
        os.chmod(_TOKEN_FILE, 0o600)
    except Exception:
        pass


def _req(method, path, body=None, headers=None, params=None, timeout=30):
    url = BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = None
    if body is not None:
        data = json.dumps(body, ensure_ascii=False).encode("utf-8")
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Content-Type", "application/json")
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 (KHTML, like Gecko) Chrome/146.0.0.0 Safari/537.36")
    for k, v in (headers or {}).items():
        req.add_header(k, v)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            return r.status, json.loads(r.read().decode("utf-8", "ignore") or "{}")
    except urllib.error.HTTPError as e:
        try:
            return e.code, json.loads(e.read().decode("utf-8", "ignore") or "{}")
        except Exception:
            return e.code, {}
    except Exception as e:
        return "EXC", {"message": str(e)}


def configured():
    _load_cache()
    return bool(_state.get("refresh_token"))


def refresh(force=False):
    # 多线程同时过期时只允许一个请求刷新；其余线程复用新 token。
    with _LOCK:
        _load_cache()
        if not force and _state.get("access_token") and _state.get("expires_at", 0) > time.time() + 300:
            return {"ok": True, "access_token": _state["access_token"], "drive_id": _state["drive_id"]}
        rt = _state.get("refresh_token")
        if not rt:
            return {"ok": False, "error": "ALIYUN_REFRESH_TOKEN 未配置"}
        st, j = _req("POST", "/v2/account/token", {"grant_type": "refresh_token", "refresh_token": rt})
        if st != 200 or not j.get("access_token"):
            return {"ok": False, "error": "refresh 失败: %s %s" % (st, j.get("message") or j.get("code") or "")}
        _state["access_token"] = j["access_token"]
        _state["refresh_token"] = j.get("refresh_token") or rt
        _state["expires_at"] = int(time.time()) + int(j.get("expires_in") or 7200) - 60
        _state["drive_id"] = j.get("default_drive_id") or _state.get("drive_id") or ""
        _save_cache()
        return {"ok": True, "access_token": _state["access_token"], "drive_id": _state["drive_id"]}


def _auth_headers():
    r = refresh()
    if not r.get("ok"):
        raise RuntimeError(r.get("error"))
    return {"Authorization": "Bearer " + r["access_token"]}


# ---------------- 分享（匿名 share_token） ----------------
def share_token(share_id, share_pwd=""):
    st, j = _req("POST", "/v2/share_link/get_share_token", {"share_id": share_id, "share_pwd": share_pwd or ""})
    if st != 200 or not j.get("share_token"):
        return {"ok": False, "error": "share_token 失败: %s %s" % (st, j.get("message") or j.get("code") or "")}
    return {"ok": True, "share_token": j["share_token"], "expires_in": j.get("expires_in", 7200)}


def share_info(share_id, share_pwd=""):
    st, j = _req("GET", "/adrive/v3/share_link/get_share_by_anonymous", params={"share_id": share_id})
    return {"ok": st == 200, "status": st, "data": j}


def share_list_page(share_id, share_token, parent_file_id="root", limit=100, marker=""):
    body = {"share_id": share_id, "parent_file_id": parent_file_id, "limit": limit,
            "order_by": "name", "order_direction": "ASC"}
    if marker:
        body["marker"] = marker
    st, j = _req("POST", "/v2/file/list", body, {"x-share-token": share_token})
    if st != 200:
        return {"ok": False, "error": "share/list %s %s" % (st, j.get("message") or j.get("code") or ""), "items": []}
    return {"ok": True, "items": j.get("items") or [], "next_marker": j.get("next_marker") or ""}


_MAX_LIST_PAGES = 200


def share_list_all(share_id, share_token, parent_file_id="root"):
    items, marker = [], ""
    truncated = False
    for _ in range(_MAX_LIST_PAGES):
        r = share_list_page(share_id, share_token, parent_file_id, 100, marker)
        if not r["ok"]:
            return r
        items.extend(r["items"])
        marker = r.get("next_marker") or ""
        if not marker:
            break
    else:
        truncated = bool(marker)  # 跑满页数上限仍有下一页 → 截断
    return {"ok": True, "items": items, "truncated": truncated}


def preview_share(share_id, share_pwd=""):
    """递归返回分享树：[{name,size,isDir,rel,fileId,driveId}]"""
    t = share_token(share_id, share_pwd)
    if not t.get("ok"):
        return {"ok": False, "error": t.get("error"), "tree": []}
    tok = t["share_token"]

    def walk(parent_id, relbase, depth=0):
        if depth > 8:
            return []
        r = share_list_all(share_id, tok, parent_id)
        if not r.get("ok"):
            return []
        out = []
        for it in r["items"]:
            name = it.get("name") or ""
            rel = (relbase + "/" + name) if relbase else name
            node = {"name": name, "size": int(it.get("size") or 0),
                    "isDir": (it.get("type") == "folder"), "rel": rel,
                    "fileId": it.get("file_id") or "", "driveId": it.get("drive_id") or ""}
            out.append(node)
            if node["isDir"]:
                out.extend(walk(node["fileId"], rel, depth + 1))
        return out

    trunc_state = {"v": False}

    def walk2(parent_id, relbase, depth=0):
        if depth > 8:
            return []
        r = share_list_all(share_id, tok, parent_id)
        if not r.get("ok"):
            return []
        if r.get("truncated"):
            trunc_state["v"] = True
        out = []
        for it in r["items"]:
            name = it.get("name") or ""
            rel = (relbase + "/" + name) if relbase else name
            node = {"name": name, "size": int(it.get("size") or 0),
                    "isDir": (it.get("type") == "folder"), "rel": rel,
                    "fileId": it.get("file_id") or "", "driveId": it.get("drive_id") or ""}
            out.append(node)
            if node["isDir"]:
                out.extend(walk2(node["fileId"], rel, depth + 1))
        return out

    tree = walk2("root", "")
    if not tree:
        return {"ok": False, "error": "分享为空或无法列出", "tree": [], "truncated": trunc_state["v"]}
    return {"ok": True, "tree": tree, "share_token": tok, "truncated": trunc_state["v"]}


# ---------------- 自己的盘 ----------------
def list_dir(parent_file_id="root", drive_id=None, limit=100):
    h = _auth_headers()
    did = drive_id or refresh().get("drive_id") or ""
    items, marker = [], ""
    truncated = False
    for _ in range(_MAX_LIST_PAGES):
        body = {"drive_id": did, "parent_file_id": parent_file_id, "limit": limit,
                "order_by": "name", "order_direction": "ASC"}
        if marker:
            body["marker"] = marker
        st, j = _req("POST", "/v2/file/list", body, h)
        if st != 200:
            return {"ok": False, "error": "list %s %s" % (st, j.get("message") or j.get("code") or ""), "items": []}
        items.extend(j.get("items") or [])
        marker = j.get("next_marker") or ""
        if not marker:
            break
    else:
        truncated = bool(marker)
    return {"ok": True, "items": items, "drive_id": did, "truncated": truncated}


def create_folder(name, parent_file_id="root", drive_id=None):
    h = _auth_headers()
    did = drive_id or refresh().get("drive_id") or ""
    st, j = _req("POST", "/adrive/v2/file/create", {
        "drive_id": did, "parent_file_id": parent_file_id, "name": name,
        "type": "folder", "check_name_mode": "refuse"}, h)
    if st == 200 and j.get("file_id"):
        return {"ok": True, "file_id": j["file_id"], "name": name}
    # 已存在同名：列出后返回
    r = list_dir(parent_file_id, did)
    if r.get("ok"):
        for it in r["items"]:
            if it.get("name") == name and it.get("type") == "folder":
                return {"ok": True, "file_id": it["file_id"], "name": name}
    return {"ok": False, "error": "create_folder %s %s" % (st, j.get("message") or j.get("code") or "")}


def ensure_folder(names, drive_id=None):
    """names 可以是 'a/b/c' 或 [a,b,c]，逐级创建，返回最后一级 file_id。"""
    if isinstance(names, str):
        names = [x for x in names.split("/") if x]
    parent = "root"
    for n in names:
        r = create_folder(n, parent, drive_id)
        if not r.get("ok"):
            return r
        parent = r["file_id"]
    return {"ok": True, "file_id": parent}


def save_share(share_id, share_pwd, file_ids, to_parent_file_id, drive_id=None):
    """把分享中的 file_id 列表转存到自己的 to_parent_file_id。"""
    h = _auth_headers()
    h["x-share-token"] = share_token(share_id, share_pwd).get("share_token", "")
    did = drive_id or refresh().get("drive_id") or ""
    reqs = []
    for i, fid in enumerate(file_ids):
        reqs.append({"id": str(i + 1), "method": "POST", "url": "/file/copy",
                     "headers": {"Content-Type": "application/json"},
                     "body": {"share_id": share_id, "file_id": fid, "auto_rename": True,
                              "to_drive_id": did, "to_parent_file_id": to_parent_file_id}})
    st, j = _req("POST", "/adrive/v2/batch", {"requests": reqs, "resource": "file"}, h, timeout=60)
    if st != 200:
        return {"ok": False, "error": "batch %s %s" % (st, j.get("message") or j.get("code") or ""), "raw": j}
    # D3-P2：batch 逐条返回 status，旧实现无条件 ok:True 直接丢 responses。
    # 部分 file_id 转存失败（已存在/无权限/超限）时调用方会误以为全部成功，
    # 造成订阅被标完成但缺集。这里逐条校验，任一非 2xx 即整体失败并带上失败项。
    responses = j.get("responses") or []
    failed = []
    for resp in responses:
        try:
            _st = int(resp.get("status") or 0)
        except Exception:
            _st = 0
        if _st < 200 or _st >= 300:
            failed.append({"id": resp.get("id"), "status": _st,
                           "message": ((resp.get("body") or {}).get("message")
                                       or (resp.get("body") or {}).get("code") or "")})
    if failed:
        return {"ok": False, "error": "batch 部分失败：%d/%d" % (len(failed), len(responses)),
                "responses": responses, "failed": failed, "raw": j}
    return {"ok": True, "responses": responses, "raw": j}


def delete_file(file_id, drive_id=None):
    h = _auth_headers()
    did = drive_id or refresh().get("drive_id") or ""
    st, j = _req("POST", "/v2/recyclebin/trash", {"drive_id": did, "file_id": file_id}, h)
    return {"ok": st in (200, 204), "status": st, "raw": j}


def rename_file(file_id, new_name, drive_id=None):
    h = _auth_headers()
    did = drive_id or refresh().get("drive_id") or ""
    st, j = _req("POST", "/v2/file/update", {"drive_id": did, "file_id": file_id, "name": new_name}, h)
    return {"ok": st == 200, "status": st, "raw": j}

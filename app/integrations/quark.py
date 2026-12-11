"""夸克网盘客户端（分享浏览 + 文件 MD5/直链）。

用法：
- 分享匿名 token/detail 可直接读目录（无需登录）。
- 取文件 MD5/下载直链需要 QUARK_COOKIE（网页登录态），且必须使用夸克客户端 UA。
- 取得 MD5 后交给 pan123.upload_request 尝试 123 秒传；未命中再下载上传。
"""
import base64
import json
import os
import re
import threading
import time
import urllib.parse

from core.net import force_ipv4 as _force_ipv4
_force_ipv4()

import requests

from core.config import g

API = "https://drive-pc.quark.cn/1/clouddrive"
PC_API = "https://pc-api.uc.cn/1/clouddrive"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) quark-cloud-drive/3.14.2 Chrome/112.0.5615.165 "
      "Electron/24.1.3.8 Safari/537.36 Channel/pckk_other_ch")

_SHARE_RE = re.compile(r"https?://(?:www\.)?(?:pan\.quark\.cn|drive\.quark\.cn)/s/([A-Za-z0-9]+)")
_PWD_RE = re.compile(r"[?&](?:pwd|password)=([^&#]+)")


def _decode_md5(v):
    """夸克部分接口把 MD5 以 base64(16 字节) 形式返回（形如 '...=='）。
    这里统一归一化成 32 位小写 hex；32 位直接返回；无法识别返回 ''。

    与 integrations/pan123.py:decode_md5 保持一致的语义（避免夸克→123 秒传因
    md5 形式不同而漏命中）。"""
    s = (v or "").strip()
    if not s:
        return ""
    low = s.lower()
    if len(low) == 32:
        return low
    if "==" in s or len(s) == 24:
        try:
            raw = base64.b64decode(s + "=" * ((4 - len(s) % 4) % 4))
            if len(raw) == 16:
                return raw.hex()
        except Exception:
            pass
    return ""


def configured():
    return bool((g("QUARK_COOKIE", "") or "").strip())


def reload_env():
    pass


def parse_share(url, pwd=""):
    m = _SHARE_RE.search(url or "")
    if not m:
        return None
    p = pwd or ""
    if not p:
        pm = _PWD_RE.search(url or "")
        if pm:
            p = urllib.parse.unquote(pm.group(1))
    return {"shareId": m.group(1), "pwd": p}


def _headers(json_body=True):
    h = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Referer": "https://pan.quark.cn/",
        "Origin": "https://pan.quark.cn",
        "Cookie": (g("QUARK_COOKIE", "") or "").strip(),
    }
    if json_body:
        h["Content-Type"] = "application/json"
    return h


def _get(path, params=None, timeout=30):
    r = requests.get(API + path, headers=_headers(False), params=params or {}, timeout=timeout)
    try:
        return r.json()
    except Exception:
        return {"status": r.status_code, "code": -1, "message": r.text[:200]}


def _post(path, body, timeout=40, base=API):
    r = requests.post(base + path, headers=_headers(True), json=body, timeout=timeout)
    try:
        return r.json()
    except Exception:
        return {"status": r.status_code, "code": -1, "message": r.text[:200]}


def share_token(share_id, pwd=""):
    q = {"pr": "ucpro", "fr": "pc", "uc_param_str": ""}
    r = _post("/share/sharepage/token?" + urllib.parse.urlencode(q),
              {"pwd_id": share_id, "passcode": pwd or ""})
    if r.get("code") != 0:
        raise RuntimeError("夸克分享 token 失败：%s" % (r.get("message") or r.get("code")))
    d = r.get("data") or {}
    return d.get("stoken") or ""


_PAGE_SIZE = 100
_MAX_PAGES = 60


def _detail_raw(share_id, stoken, pdir_fid="0", page=1, size=None):
    """单页查询，返回 (list, total)。"""
    size = size or _PAGE_SIZE
    q = {"pr": "ucpro", "fr": "pc", "uc_param_str": "", "pwd_id": share_id,
         "stoken": stoken, "pdir_fid": str(pdir_fid), "force": "0",
         "_page": str(page), "_size": str(size), "_fetch_banner": "0",
         "_fetch_share": "0", "_fetch_total": "1",
         "_sort": "file_type:asc,updated_at:desc"}
    r = _get("/share/sharepage/detail", q)
    if r.get("code") != 0:
        raise RuntimeError("夸克分享列表失败：%s" % (r.get("message") or r.get("code")))
    data = r.get("data") or {}
    lst = data.get("list") or []
    meta = data.get("metadata") or {}
    try:
        total = int(meta.get("_total") or data.get("total") or 0)
    except Exception:
        total = 0
    return lst, total


def _detail(share_id, stoken, pdir_fid="0", page=1, size=_PAGE_SIZE):
    """取单目录全部条目（自动翻页）。

    D3-P2：旧实现只取 _page=1 的 100 条，超过 100 个文件的目录被静默截断，
    多余的集永远拿不到。现在按 _total 翻页取全；触达 _MAX_PAGES 仍未取全时
    由 last_list_truncated() 标记，交给上层中止而不是拿子集去转存。
    """
    _LIST_TRUNC.v = False
    out = []
    page = max(1, int(page or 1))
    first = True
    total = 0
    while page <= _MAX_PAGES:
        lst, tot = _detail_raw(share_id, stoken, pdir_fid, page, size)
        if first:
            total = tot
            first = False
        if not lst:
            break
        out.extend(lst)
        if total and len(out) >= total:
            break
        if len(lst) < (size or _PAGE_SIZE):
            break
        page += 1
    if total and len(out) < total:
        # 页数上限截断（或服务端 total 与实际不一致）
        _LIST_TRUNC.v = True
    elif not total and page > _MAX_PAGES:
        _LIST_TRUNC.v = True
    return out


_LIST_TRUNC = threading.local()


def last_list_truncated():
    """最近一次 _detail（当前线程）是否因翻页上限而截断。"""
    return bool(getattr(_LIST_TRUNC, "v", False))


def preview_share(share_id, pwd="", depth=4, max_nodes=500):
    """返回分享树：node={name,size,isDir,rel,fid,shareFidToken,depth}。"""
    try:
        st = share_token(share_id, pwd)
    except Exception as e:
        return {"success": False, "error": str(e), "tree": []}
    tree = []
    state = {"n": 0, "trunc": False}

    def walk(items, d, relbase):
        for it in items:
            if state["n"] >= max_nodes:
                state["trunc"] = True
                return
            state["n"] += 1
            name = it.get("file_name") or ""
            isdir = bool(it.get("dir"))
            rel = (relbase + "/" + name) if relbase else name
            node = {"depth": d, "name": name, "size": int(it.get("size") or 0),
                    "isDir": isdir, "rel": rel, "fid": it.get("fid") or "",
                    "shareFidToken": it.get("share_fid_token") or ""}
            tree.append(node)
            if isdir and d + 1 < depth:
                try:
                    sub = _detail(share_id, st, str(it.get("fid") or "0"))
                    if last_list_truncated():
                        state["trunc"] = True
                except Exception:
                    sub = []
                walk(sub, d + 1, rel)

    try:
        root = _detail(share_id, st, "0")
        if last_list_truncated():
            state["trunc"] = True
        walk(root, 0, "")
    except Exception as e:
        return {"success": False, "error": str(e), "tree": []}
    return {"success": True, "tree": tree, "truncated": state["trunc"], "stoken": st,
            "share_id": share_id}


def get_file_links(share_id, stoken, nodes, timeout=60):
    """批量取文件 md5 / download_url。nodes 需含 fid/shareFidToken。返回 {fid: {...}}。"""
    out = {}
    files = [n for n in nodes if not n.get("isDir")]
    for i in range(0, len(files), 10):
        batch = files[i:i + 10]
        body = {"fids": [n["fid"] for n in batch],
                "pwd_id": share_id, "stoken": stoken,
                "fids_token": [n.get("shareFidToken") or "" for n in batch]}
        url = ("https://pc-api.uc.cn/1/clouddrive/file/download?pr=ucpro&fr=pc&uc_param_str="
               "&__dt=%d&__t=%d" % (int(time.time() * 1000) % 240000, int(time.time() * 1000)))
        try:
            r = requests.post(url, headers=_headers(True), json=body, timeout=timeout)
            d = r.json()
        except Exception as e:
            d = {"code": -1, "message": str(e)}
        if d.get("code") != 0:
            raise RuntimeError("夸克取文件信息失败：%s" % (d.get("message") or d.get("code")))
        for item in d.get("data") or []:
            fid = item.get("fid") or ""
            out[fid] = {"md5": _decode_md5(item.get("md5") or item.get("hash") or ""),
                        "downloadUrl": item.get("download_url") or "",
                        "size": int(item.get("size") or 0),
                        "name": item.get("file_name") or ""}
        time.sleep(0.2)
    return out


def download_to_file(url, path, timeout=1800):
    """下载 Quark 直链到本地，返回 (ok, size, error)。"""
    h = {"User-Agent": UA, "Referer": "https://pan.quark.cn/",
         "Cookie": (g("QUARK_COOKIE", "") or "").strip()}
    tmp = path + ".part"
    try:
        with requests.get(url, headers=h, stream=True, timeout=(20, 60)) as r:
            if r.status_code not in (200, 206):
                return False, 0, "HTTP %s" % r.status_code
            n = 0
            os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
            with open(tmp, "wb") as f:
                for chunk in r.iter_content(1024 * 1024):
                    if chunk:
                        f.write(chunk)
                        n += len(chunk)
            os.replace(tmp, path)
            return True, n, ""
    except Exception as e:
        try:
            if os.path.exists(tmp):
                os.remove(tmp)
        except Exception:
            pass
        return False, 0, str(e)


def account_info():
    """读取当前 Cookie 的会员信息；返回 (ok, member_type, error)。"""
    try:
        r = _get("/member", {"pr": "ucpro", "fr": "pc", "uc_param_str": ""})
        if r.get("code") == 0:
            return True, str((r.get("data") or {}).get("member_type") or "普通用户"), ""
        return False, "", str(r.get("message") or r.get("code"))
    except Exception as e:
        return False, "", str(e)


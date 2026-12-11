"""123 云盘直连客户端（模拟官方客户端协议）。

用途：
- 分享列表读取（含「单文件分享」，CloudSaver 只解析文件夹分享）
- 单文件分享转存（mshare 子域 copy/save，官方客户端同款接口）
- 123 目录树操作（建目录 / 重命名 / 列目录）

协议参考：YunX(Pan123Api.kt) / quarklite(netdisk123_client.dart)，实测 2026-11-23。
"""
import base64
import hashlib
import json
import os
import re
import threading
import time
import uuid
import urllib.parse
import urllib.request
import urllib.error

from core.config import g

API = "https://yun.123pan.cn"
LOGIN_URL = "https://www.123865.com/b/api/user/sign_in"
UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")

_TOKEN = {"token": "", "ts": 0.0, "exp": 0.0}
_TOKEN_LOCK = threading.Lock()
_LAST_LOGIN = 0.0
try:
    _RELOGIN_COOLDOWN = max(60.0, float(os.environ.get("PAN123_RELOGIN_COOLDOWN", "1800") or 1800))
except Exception:
    _RELOGIN_COOLDOWN = 1800.0
_CREDS = None
_UUID = ""

# 全局限流：所有 123 请求（元数据/分享/转存）共用同一闸门，
# 避免多订阅并发/批量预演同时打爆接口触发限流与超时。
try:
    _CONC_MAX = max(1, int(os.environ.get("PAN123_MAX_CONC", "4") or 4))
except Exception:
    _CONC_MAX = 4
_CONC_SEM = threading.BoundedSemaphore(_CONC_MAX)


def _token_path():
    envfile = os.environ.get("SUBHUB_ENV") or ""
    if envfile:
        return os.path.join(os.path.dirname(envfile), "pan123_token.json")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".pan123_token.json")


def _jwt_exp(tok):
    try:
        p = tok.split(".")[1]
        p += "=" * (-len(p) % 4)
        return float(json.loads(base64.urlsafe_b64decode(p)).get("exp") or 0)
    except Exception:
        return 0.0


def _cred_hash(user, pwd):
    return hashlib.sha256(("%s\n%s" % (user, pwd)).encode("utf-8")).hexdigest()[:16]


def _load_disk_token():
    try:
        with open(_token_path(), "r", encoding="utf-8") as f:
            d = json.load(f)
        user = (g("PAN123_USER", "") or "").strip()
        pwd = g("PAN123_PASS", "") or ""
        if d.get("user") != user or d.get("ph") != _cred_hash(user, pwd):
            return ""
        tok = d.get("token") or ""
        exp = float(d.get("exp") or _jwt_exp(tok) or 0)
        if tok and exp > time.time() + 300:
            _TOKEN.update({"token": tok, "ts": float(d.get("ts") or time.time()), "exp": exp})
            return tok
    except Exception:
        pass
    return ""


def _save_disk_token(tok, exp):
    try:
        path = _token_path()
        os.makedirs(os.path.dirname(path), exist_ok=True)
        user = (g("PAN123_USER", "") or "").strip()
        pwd = g("PAN123_PASS", "") or ""
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"token": tok, "exp": exp, "ts": time.time(),
                       "user": user, "ph": _cred_hash(user, pwd)}, f)
        try:
            os.chmod(path, 0o600)
        except Exception:
            pass
    except Exception:
        pass


def reload_env():
    global _CREDS
    creds = ((g("PAN123_USER", "") or "").strip(), g("PAN123_PASS", "") or "")
    if _CREDS is not None and creds == _CREDS:
        return
    _CREDS = creds
    _TOKEN.update({"token": "", "ts": 0.0, "exp": 0.0})
    _load_disk_token()


def _device_path():
    envfile = os.environ.get("SUBHUB_ENV") or ""
    if envfile:
        return os.path.join(os.path.dirname(envfile), "pan123_device.json")
    return os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".pan123_device.json")


def _device_uuid():
    """稳定设备标识：同一部署只生成一次，避免每次登录都被 123 当成新设备。"""
    global _UUID
    if _UUID:
        return _UUID
    path = _device_path()
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        dev = str((d or {}).get("uuid") or "").strip()
        if dev:
            _UUID = dev
            return _UUID
    except Exception:
        pass
    _UUID = str(uuid.uuid4())
    try:
        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"uuid": _UUID, "ts": time.time()}, f)
        os.chmod(path, 0o600)
    except Exception:
        pass
    return _UUID


def _headers(auth=True, extra=None):
    h = {
        "User-Agent": UA,
        "Accept": "application/json, text/plain, */*",
        "Origin": "https://www.123pan.com",
        "Referer": "https://www.123pan.com/",
        "platform": "web",
        "app-version": "3.0.0",
        "Content-Type": "application/json;charset=UTF-8",
        "LoginUuid": _device_uuid(),
    }
    if auth:
        t = login()
        h["Authorization"] = "Bearer " + t
    if extra:
        h.update(extra)
    return h


def _req(url, body=None, auth=True, timeout=30):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, headers=_headers(auth), method="POST" if body is not None else "GET")
    try:
        with _CONC_SEM:  # 全局并发闸门（仅包住网络往返，_headers/login 在闸门外，避免嵌套死锁）
            raw = urllib.request.urlopen(req, timeout=timeout).read().decode("utf-8", "ignore")
        res = json.loads(raw)
    except urllib.error.HTTPError as e:
        try:
            res = json.loads(e.read().decode("utf-8", "ignore"))
        except Exception:
            res = {"code": e.code, "message": "HTTP %s" % e.code}
    except Exception as e:
        res = {"code": -1, "message": str(e)}
    try:  # 可观测性：123 调用量 + 限流命中
        from core import metrics
        metrics.inc("pan123_calls")
        _code = (res or {}).get("code")
        _msg = str((res or {}).get("message") or "").lower()
        if _code == 429 or any(_k in _msg for _k in ("频繁", "too many", "rate limit", "frequency")):
            metrics.inc("pan123_rate_limit")
    except Exception:
        pass
    return res


def login(force=False):
    """账号密码登录，优先复用内存/磁盘缓存的 123 登录态（JWT 有效期约 90 天）。"""
    global _CREDS, _LAST_LOGIN
    now = time.time()
    if not force and _TOKEN["token"] and _TOKEN["exp"] > now + 300:
        return _TOKEN["token"]
    if not force:
        tok = _load_disk_token()
        if tok:
            return tok
    # 401 后的强制重登默认冷却 30 分钟：token 被安卓端挤掉时，
    # 不再每个请求都重新登录，避免反复把安卓端踢下线。
    # 冷却期内直接复用现有 token——这是一条无需账号密码的短路，
    # 必须在凭据校验之前判定，否则测试/无凭据环境下会误抛「未配置」。
    if force and _TOKEN["token"] and now - _LAST_LOGIN < _RELOGIN_COOLDOWN:
        return _TOKEN["token"]
    user = (g("PAN123_USER", "") or "").strip()
    pwd = g("PAN123_PASS", "") or ""
    if not user or not pwd:
        raise RuntimeError("未配置 PAN123_USER / PAN123_PASS")
    with _TOKEN_LOCK:
        now = time.time()
        if not force and _TOKEN["token"] and _TOKEN["exp"] > now + 300:
            return _TOKEN["token"]
        if force and _TOKEN["token"] and now - _LAST_LOGIN < _RELOGIN_COOLDOWN:
            return _TOKEN["token"]
        r = _req(LOGIN_URL, {"passport": user, "password": pwd, "remember": True}, auth=False)
        tok = ((r.get("data") or {}) if isinstance(r.get("data"), dict) else {}).get("token") or ""
        if r.get("code") != 200 or not tok:
            raise RuntimeError("123 登录失败：%s" % (r.get("message") or r.get("code")))
        exp = _jwt_exp(tok) or (now + 3000)
        _TOKEN.update({"token": tok, "ts": now, "exp": exp})
        _LAST_LOGIN = now
        _CREDS = (user, pwd)
        _save_disk_token(tok, exp)
        return tok


def share_info(share_key):
    r = _req("%s/b/api/share/info?shareKey=%s" % (API, urllib.parse.quote(share_key)), auth=False)
    return r.get("data") or {}


_LAST_SHARE_TRUNC = threading.local()


def share_list(share_key, pwd="", parent_id="0", max_pages=20):
    """读取分享内文件列表（匿名）。返回 InfoList。

    D3-09：翻页达上限 max_pages 时置线程局部截断标记 last_share_list_truncated()，
    上层（preview_share）据此把「翻页上限截断」并入 truncated，避免静默少集。
    """
    _LAST_SHARE_TRUNC.v = False
    out = []
    more = False
    for page in range(1, max_pages + 1):
        q = {
            "limit": "100", "next": "0", "orderBy": "file_name", "orderDirection": "asc",
            "shareKey": share_key, "ParentFileId": str(parent_id), "Page": str(page),
            "event": "HomeRequest", "operateType": "4", "OrderId": "",
        }
        if pwd:
            q["SharePwd"] = pwd
        url = "%s/b/api/share/get?%s" % (API, urllib.parse.urlencode(q))
        r = _req(url, auth=False)
        if r.get("code") != 0:
            raise RuntimeError("分享列表失败：%s" % (r.get("message") or r.get("code")))
        data = r.get("data") or {}
        items = data.get("InfoList") or []
        out.extend(items)
        nxt = str(data.get("Next"))
        if nxt == "-1" or not items:
            more = False
            break
        more = True
    if more:  # 循环跑满 max_pages 且仍有下一页 → 截断
        _LAST_SHARE_TRUNC.v = True
    return out


def last_share_list_truncated():
    """最近一次 share_list（当前线程）是否因翻页上限而截断。"""
    return bool(getattr(_LAST_SHARE_TRUNC, "v", False))


def preview_share(share_key, pwd="", depth=3, max_nodes=400):
    """返回分享文件树（支持单文件与文件夹，纯 API 不落地）。"""
    info = share_info(share_key)
    if info.get("Expired"):
        return {"success": False, "error": "分享已过期", "tree": []}
    try:
        root = share_list(share_key, pwd)
    except Exception as e:
        return {"success": False, "error": str(e), "tree": []}
    # D3-09：根目录本身翻页截断时，后面 walk 到的只是分享的前 2000 个条目，
    # 必须在整份预览上标 truncated，否则上层会把「没列出来」当成「分享里没有」。
    root_trunc = last_share_list_truncated()
    if not root:
        return {"success": False, "error": "分享为空（0 文件）", "tree": []}
    tree = []
    state = {"n": 0, "trunc": False, "page_trunc": False, "err": None}

    def walk(items, d, relbase):
        if state["err"]:
            return
        for it in items:
            if state["n"] >= max_nodes:
                state["trunc"] = True
                return
            state["n"] += 1
            name = it.get("FileName") or ""
            isdir = int(it.get("Type") or 0) == 1
            rel = (relbase + "/" + name) if relbase else name
            node = {"depth": d, "name": name, "size": it.get("Size") or 0,
                    "isDir": isdir, "rel": rel,
                    "fileId": it.get("FileId"), "s3": it.get("S3KeyFlag") or "",
                    "etag": it.get("Etag") or "", "storage": it.get("StorageNode") or ""}
            tree.append(node)
            if isdir and d + 1 < depth:
                try:
                    sub = share_list(share_key, pwd, str(it.get("FileId")))
                    if last_share_list_truncated():
                        state["page_trunc"] = True
                except Exception as e:
                    # 子目录列举失败不能当成空目录：否则分享预览会静默少集，
                    # 上层按缺失转存后仍永远补不齐。
                    state["err"] = str(e)
                    return
                walk(sub, d + 1, rel)

    walk(root, 0, "")
    _trunc = bool(state["trunc"] or state["page_trunc"] or root_trunc)
    if state["err"]:
        return {"success": False, "error": "分享子目录预览失败：%s" % state["err"],
                "tree": tree, "truncated": _trunc}
    return {"success": True, "tree": tree, "truncated": _trunc,
            "share_name": info.get("ShareName") or "", "is_split": info.get("is_split"),
            "split_role": info.get("split_role")}


# 123 的限流文案（"请勿频繁操作，请稍后再试"）走 code!=0 分支，原来的重试只等
# 0.8s/1.6s 就放弃，于是高峰期（库审计 + 订阅预演 + 转存同时列目录）大量列目录失败，
# 上层把它当成"目录为空/无文件"，导致审计误判缺集、订阅误判无源甚至重复转存。
_RATE_RE = re.compile(r"频繁|稍后再试|稍后重试|too\s+many\s+requests|rate\s*limit|429", re.I)


def _is_rate_limit(msg):
    try:
        return bool(_RATE_RE.search(str(msg or "")))
    except Exception:
        return False


_LAST_TRUNCATED = threading.local()


def last_list_truncated():
    """最近一次 _list_dir（当前线程）是否因翻页上限而截断。

    截断意味着「已列举到的集合可能不完整」；调用方（尤其判断缺失集的地方）
    必须把它当成扫描失败/不完整，而不是当成目录为空——否则会误判整季缺失而重复转存。
    """
    return bool(getattr(_LAST_TRUNCATED, "v", False))


def _list_dir(parent_id, max_pages=40, page_size=500, tries=3):
    """列目录（自动翻页 + 失败重试）。

    123 的 /b/api/file/list/new 单页最多返回 500 条，旧实现只取第一页，
    大目录（名侦探柯南 4836 个文件等）会漏，导致"已有集数"被严重低估、
    订阅误判缺集而重复转存。这里按 next=末条 FileId + Page++ 继续翻页。

    翻页中途失败时整目录重试（而不是返回半截列表）：半截列表会让"已有集数"
    随机偏低，订阅误判缺集并重复转存。
    """
    last_err = ""
    _rate_hit = False
    _LAST_TRUNCATED.v = False
    for attempt in range(max(1, int(tries or 1))):
        _rate_hit = False
        out = []
        nxt = "0"
        page = 1
        total = None
        ok = True
        while page <= max_pages:
            q = {"driveId": "0", "limit": str(page_size), "next": str(nxt),
                 "orderBy": "file_name", "orderDirection": "asc",
                 "parentFileId": str(parent_id), "trashed": "false",
                 "Page": str(page), "event": "homeListFile", "operateType": "4"}
            r = _req("%s/b/api/file/list/new?%s" % (API, urllib.parse.urlencode(q)))
            if r.get("code") != 0:
                msg = str(r.get("message") or r.get("code"))
                if not out:
                    # 会话失效时刷新登录态再试一次
                    if "未登录" in msg or "登录" in msg:
                        try:
                            login(force=True)
                        except Exception:
                            pass
                    last_err = "列目录失败：%s" % msg
                    ok = False
                    _rate_hit = _is_rate_limit(msg)
                    break
                last_err = "列目录失败：%s" % msg
                ok = False
                _rate_hit = _is_rate_limit(msg)
                break
            data = r.get("data") or {}
            items = data.get("InfoList") or []
            if total is None:
                try:
                    total = int(data.get("Total") or 0) or None
                except Exception:
                    total = None
            out.extend(items)
            if not items:
                break
            if total is not None and len(out) >= total:
                break
            if total is None and len(items) < page_size:
                break
            nxt = items[-1].get("FileId") or nxt
            if not nxt:
                break
            page += 1
        if ok:
            # 翻页上限命中（还有下一页但已达 max_pages）：标记截断，别让调用方
            # 误把不完整列表当成完整目录。
            truncated = bool(total is not None and len(out) < total) or (
                page > max_pages and len(items) >= page_size)
            _LAST_TRUNCATED.v = truncated
            if truncated:
                print("[pan123] _list_dir truncated parent=%s got=%d total=%s max_pages=%d"
                      % (parent_id, len(out), total, max_pages), flush=True)
            return out
        if attempt + 1 < max(1, int(tries or 1)):
            if _rate_hit:
                # 限流要等得更久才有意义：2.5s / 10s / 22.5s…
                time.sleep(2.5 * (attempt + 1) ** 2)
            else:
                time.sleep(0.8 * (attempt + 1))
    raise RuntimeError(last_err or "列目录失败")


def create_folder(parent_id, name):
    body = {"driveId": 0, "parentFileId": int(parent_id or 0), "fileName": name, "size": 0,
            "type": 1, "etag": "", "duplicate": 1, "NotReuse": True, "RequestSource": None}
    r = _req("%s/b/api/file/upload_request" % API, body)
    if r.get("code") != 0:
        raise RuntimeError("建目录失败：%s" % (r.get("message") or r.get("code")))
    d = r.get("data") or {}
    fid = ((d.get("Info") or {}).get("FileId") or d.get("FileId") or d.get("fileId") or 0)
    if not fid:
        raise RuntimeError("建目录未返回 FileId")
    return str(fid)


def ensure_folder(parent_id, name):
    """在 parent 下按名称找目录（支持去年份前缀匹配），没有则创建。返回 folder id。"""
    name = re.sub(r'[\\/:*?"<>|]', "_", (name or "").strip())
    items = _list_dir(parent_id)
    dirs = {i.get("FileName"): i.get("FileId") for i in items if int(i.get("Type") or 0) == 1}
    if name in dirs:
        return str(dirs[name])
    base = re.sub(r"\s*\(\d{4}\)\s*$", "", name).strip()
    for nm, fid in dirs.items():
        if base and (nm == base or nm.startswith(base + " ") or nm.startswith(base + "(") or nm.startswith(base + "（")):
            return str(fid)
    return create_folder(parent_id, name)


def ensure_folder_path(parent_id, path):
    """按 '电影/华语电影' 这类多级路径逐级查找/创建目录，返回最末级 folder id。

    ensure_folder() 会把 '/' 换成 '_'，无法命中已有的嵌套分类目录
    （电影/华语电影、外语电影、动画电影）。这里逐级下钻，复用每级的
    ensure_folder 语义（精确名 + 去年份前缀匹配）。
    """
    cur = str(parent_id)
    for seg in [s.strip() for s in str(path or "").split("/") if s.strip()]:
        cur = ensure_folder(cur, seg)
    return cur


def rename(file_id, name):
    body = {"driveId": 0, "fileId": int(file_id or 0), "fileName": name, "duplicate": 1,
            "event": "fileRename", "operatePlace": "right", "RequestSource": None}
    r = _req("%s/b/api/file/rename" % API, body)
    return r.get("code") == 0


def move_files(file_ids, parent_id):
    """批量移动文件/文件夹到 parent_id。"""
    lst = [{"FileId": int(x)} for x in (file_ids or []) if str(x).isdigit()]
    if not lst:
        return False
    body = {"fileIdList": lst, "parentFileId": int(parent_id or 0),
            "event": "fileMove", "operatePlace": 1, "RequestSource": None}
    r = _req("%s/b/api/file/mod_pid" % API, body)
    return r.get("code") == 0


def trash_item(item):
    """把一个文件/文件夹移入回收站（文件夹必须 S3KeyFlag='0'）。"""
    if not item:
        return False
    isdir = int(item.get("Type") or 0) == 1
    rec = {"FileId": int(item.get("FileId") or 0),
           "Size": int(item.get("Size") or 0),
           "S3KeyFlag": "0" if isdir else (item.get("S3KeyFlag") or ""),
           "Etag": item.get("Etag") or ""}
    body = {"driveId": 0, "fileTrashInfoList": [rec], "operation": True,
            "event": "intoRecycle", "operatePlace": 1, "safeBox": False}
    r = _req("%s/b/api/file/trash" % API, body)
    return r.get("code") == 0 and bool((r.get("data") or {}).get("InfoList"))


# D3-13：S3KeyFlag 形如 "<host>-<...>"，host 段会被拼进请求域名
# （https://<host>.mshare.123pan.cn）。若该值被污染（来自分享元数据，属于不可信输入），
# 可能拼出任意子域甚至带点的注入值，把请求引到非 123 主机。这里只放行纯字母数字/短横
# 且不含点的主机段，否则回退官方默认域名。
_S3_HOST_SAFE = re.compile(r"^[A-Za-z0-9]{1,32}$")


def _safe_s3_host(s3):
    raw = (str(s3 or "").split("-")[0] if "-" in str(s3 or "") else "")
    return raw if _S3_HOST_SAFE.match(raw) else ""


def save_share(share_key, pwd, item, parent_id, timeout=90):
    """把分享里的一个文件转存到 parent_id。返回 (ok, new_file_id, msg)。"""
    s3 = item.get("s3") or item.get("S3KeyFlag") or ""
    host = _safe_s3_host(s3)
    base = ("https://%s.mshare.123pan.cn" % host) if host else "https://www.123865.com"
    fl = {
        "fileID": item.get("fileId") or item.get("FileId"),
        "fileId": item.get("fileId") or item.get("FileId"),
        "size": item.get("size") or item.get("Size") or 0,
        "etag": item.get("etag") or item.get("Etag") or "",
        "type": 0,
        "parentFileID": int(parent_id or 0),
        "parentFileId": int(parent_id or 0),
        "fileName": item.get("name") or item.get("FileName") or "",
        "driveID": 0, "driveId": 0,
        "s3keyFlag": s3, "S3KeyFlag": s3,
        "StorageNode": item.get("storage") or item.get("StorageNode") or "",
    }
    body = {"fileList": [fl], "shareKey": share_key, "sharePwd": pwd or "",
            "currentLevel": 1, "superAdmin": None}
    r = _req("%s/b/api/restful/goapi/v1/file/copy/save" % base, body)
    if r.get("code") != 0:
        return False, "", "转存失败：%s" % (r.get("message") or r.get("code"))
    d = r.get("data") or {}
    tid = d.get("taskID")
    fid = (d.get("fileIds") or [None])[0]
    if not tid:
        return bool(fid), str(fid or ""), "转存任务未返回 taskID"
    deadline = time.time() + timeout
    _cancel_fn = None
    try:
        from services import transfer as _t
        _cancel_fn = _t.is_cancelled
    except Exception:
        _cancel_fn = None
    while time.time() < deadline:
        time.sleep(1.5)  # （M-23）固定 1.5s 轮询一次，停止延迟 ≤1.5s；总超时仍取 timeout，重试次数不变
        if _cancel_fn is not None:
            try:
                if _cancel_fn():
                    return False, "", "已取消（转存中断）"
            except Exception:
                pass
        p = _req("%s/b/api/restful/goapi/v1/file/copy/save/get?taskID=%s" % (base, tid))
        pd = p.get("data") or {}
        st = str(pd.get("status"))
        state = str(pd.get("state") or "").lower()
        if st == "2" or state in ("success", "done"):
            nid = pd.get("fileId") or pd.get("FileId") or pd.get("newFileId") or fid
            return True, str(nid or ""), "ok"
        if st in ("-1", "3") or state in ("fail", "failed", "error"):
            return False, "", "转存任务失败：%s" % (pd.get("errorCode") or pd.get("reason") or st)
    return False, "", "转存任务超时"


def find_file_id(parent_id, name):
    for it in _list_dir(parent_id):
        if int(it.get("Type") or 0) == 0 and it.get("FileName") == name:
            return str(it.get("FileId"))
    return ""


def decode_md5(v):
    """把各种形式的 MD5/etag 归一化成 32 位小写 hex；无法识别返回 ""。

    兼容三种来源（参考 123FastLinkPlus / 123link 的 decodeMd5 逻辑）：
    - 32 位 hex（大小写均可）—— 直接返回小写
    - base64 编码的 16 字节原始摘要（夸克部分接口返回形如 '1B2M2Y8AsgTpgAmY7PhCfg=='）
    - 其它长度 → 尝试 base64 解出 16 字节再转 hex，失败返回 ""
    """
    s = (v or "").strip()
    if not s:
        return ""
    low = s.lower()
    if len(low) == 32:          # 123 etag 恰为 32 位，保持旧行为不做 hex 校验
        return low
    if "==" in s or len(s) == 24:
        try:
            raw = base64.b64decode(s + "=" * ((4 - len(s) % 4) % 4))
            if len(raw) == 16:
                return raw.hex()
        except Exception:
            pass
    return ""


def upload_request(parent_id, name, size, etag):
    """创建上传任务：命中 Reuse 即秒传。返回 data dict。"""
    body = {"driveId": 0, "duplicate": 1, "etag": etag or "", "fileName": name,
            "parentFileId": int(parent_id or 0), "size": int(size or 0), "type": 0}
    r = _req("%s/b/api/file/upload_request" % API, body)
    if r.get("code") != 0:
        raise RuntimeError("123 上传任务创建失败：%s" % (r.get("message") or r.get("code")))
    return r.get("data") or {}


def upload_file(local_path, parent_id, name="", etag="", timeout=1800):
    """上传本地文件到 123：Reuse 秒传优先，否则 16MiB 预签名分片上传。

    返回 (ok, file_id, msg)。
    """
    try:
        size = os.path.getsize(local_path)
        if not etag:
            h = hashlib.md5()
            with open(local_path, "rb") as f:
                for chunk in iter(lambda: f.read(1024 * 1024), b""):
                    h.update(chunk)
            etag = h.hexdigest()
        name = name or os.path.basename(local_path)
        d = upload_request(parent_id, name, size, etag)
        fid = str(((d.get("Info") or {}).get("FileId")) or d.get("FileId") or d.get("fileId") or "")
        if d.get("Reuse") and fid and fid != "0":
            return True, fid, "秒传"
        if not d.get("Key"):
            return False, "", "上传任务未返回 Key"
        common = {"StorageNode": d.get("StorageNode"), "bucket": d.get("Bucket"),
                  "key": d.get("Key"), "uploadId": d.get("UploadId")}
        chunk = 16 * 1024 * 1024
        count = max(1, (size + chunk - 1) // chunk)
        with open(local_path, "rb") as f:
            for i in range(count):
                bp = dict(common)
                bp["partNumberStart"] = i + 1
                bp["partNumberEnd"] = i + 2
                auth_path = ("/b/api/file/s3_upload_object/auth" if count == 1
                             else "/b/api/file/s3_repare_upload_parts_batch")
                ar = _req(API + auth_path, bp)
                if ar.get("code") != 0:
                    return False, "", "取上传地址失败：%s" % (ar.get("message") or ar.get("code"))
                urls = ((ar.get("data") or {}).get("presignedUrls") or {})
                url = urls.get(str(i + 1)) or urls.get(i + 1)
                if not url:
                    return False, "", "缺少第 %d 片上传地址" % (i + 1)
                f.seek(i * chunk)
                data = f.read(min(chunk, size - i * chunk))
                pr = requests_put(url, data, tries=_PUT_TRIES)
                if pr is None:
                    return False, "", "第 %d 片上传失败（已重试 %d 次）" % (i + 1, _PUT_TRIES)
        bp = dict(common)
        bp["fileId"] = ((d.get("Info") or {}).get("FileId") or d.get("FileId") or 0)
        bp["fileSize"] = size
        bp["isMultipart"] = count > 1
        cr = _req(API + "/b/api/file/upload_complete/v2", bp)
        if cr.get("code") != 0:
            return False, "", "合并上传失败：%s" % (cr.get("message") or cr.get("code"))
        nid = str(((cr.get("data") or {}).get("file_info") or {}).get("FileId") or bp["fileId"] or "")
        return bool(nid and nid != "0"), nid, "上传完成"
    except Exception as e:
        return False, "", str(e)


_LAST_PUT_ERROR = {"error": ""}
_PUT_TRIES = 3
_PUT_TIMEOUT = 60
_PUT_BACKOFF = 1.5


def requests_put(url, data, tries=_PUT_TRIES):
    """预签名分片 PUT。

    低带宽链路（VPS→123 约 0.7–1.2Mbps）下单次 PUT 偶发超时/断连属正常抖动，
    不能一次失败就判整文件失败：最多 tries 次，单次 timeout=_PUT_TIMEOUT 秒，
    失败按 _PUT_BACKOFF*(i+1) 退避；全部失败才返回 None。
    """
    import urllib.request
    n = max(1, int(tries or 1))
    last = None
    for i in range(n):
        req = urllib.request.Request(url, data=data, method="PUT")
        req.add_header("Content-Length", str(len(data)))
        try:
            with urllib.request.urlopen(req, timeout=_PUT_TIMEOUT) as r:
                return r.status
        except Exception as e:  # 超时/断连/5xx 均重试
            last = e
            if i < n - 1:
                try:
                    time.sleep(_PUT_BACKOFF * (i + 1))
                except Exception:
                    pass
    _LAST_PUT_ERROR["error"] = str(last or "")
    return None


_CREDS = ((g("PAN123_USER", "") or "").strip(), g("PAN123_PASS", "") or "")
_load_disk_token()

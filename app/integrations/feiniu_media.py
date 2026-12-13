"""飞牛影视（trim.media）只读 HTTP 客户端。

同机部署时 api/feiniu.py 默认直读 trim.media 的 SQLite；在 .env 配置
FEINIU_URL / FEINIU_USER / FEINIU_PASS 后改为调用飞牛影视官方 Web API
（v2 登录 + authx 签名），便于远程部署或数据库不可读时仍能浏览媒体库。

凭据只从 .env 读取，不写入日志或响应；海报由后端代理，令牌不下发浏览器。
"""
import hashlib
import json
import os
import random
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

from core import config

# Web 客户端内置的签名盐/密钥（来自 /v/assets 前端包，不是用户凭据）。
_SIGN_PREFIX = "NDzZTVxnRKP8Z0jXg1VAMonaG8akvh"
_API_KEY = "16CCEB3D-AB42-077D-36A1-F355324E4237"
_CLIENT_HEADERS = {"X-Trim-Client": "web", "X-Trim-Client-Version": "640"}
_MAX_BODY = 8 * 1024 * 1024
_MAX_POSTER = 12 * 1024 * 1024
_TOKEN_TTL = 1800

_TOKEN = {"value": "", "ts": 0.0, "base": "", "user": ""}
_LOCK = threading.Lock()


class Error(RuntimeError):
    pass


def base_url():
    raw = str(config.g("FEINIU_URL", "") or "").strip().rstrip("/")
    if not raw:
        return ""
    if not raw.startswith(("http://", "https://")):
        raw = "http://" + raw
    return raw


def configured():
    return bool(base_url()
                and str(config.g("FEINIU_USER", "") or "").strip()
                and str(config.g("FEINIU_PASS", "") or ""))


def server_label():
    """给页面显示的服务器标识（不含凭据）。"""
    b = base_url()
    if not b:
        return ""
    p = urllib.parse.urlsplit(b)
    return p.netloc + (p.path.rstrip("/") or "")


def _md5(s):
    return hashlib.md5(s.encode("utf-8")).hexdigest()


def _query_string(query):
    if not query:
        return ""
    pairs = []
    for k in sorted(query):
        v = query[k]
        if v is None:
            continue
        pairs.append((str(k), str(v)))
    return urllib.parse.urlencode(pairs, quote_via=urllib.parse.quote)


def _authx(method, path, query, body_bytes):
    if method == "GET":
        payload = urllib.parse.unquote(_query_string(query))
    else:
        payload = body_bytes.decode("utf-8") if body_bytes else ""
    nonce = str(random.randint(100000, 999999))
    ts = str(int(time.time() * 1000))
    sign = _md5("_".join([_SIGN_PREFIX, path, nonce, ts, _md5(payload), _API_KEY]))
    return "nonce=%s&timestamp=%s&sign=%s" % (nonce, ts, sign)


def _http(method, base, path, query=None, body=None, token="", raw=False):
    qs = _query_string(query)
    url = base + path + ("?" + qs if qs else "")
    data = None
    if method != "GET":
        data = json.dumps(body if body is not None else {},
                          ensure_ascii=False,
                          separators=(",", ":")).encode("utf-8")
    headers = dict(_CLIENT_HEADERS)
    headers["Content-Type"] = "application/json"
    if token:
        headers["Authorization"] = token
        # 签名路径必须带部署前缀（如 /v），与浏览器端 new URL(...).pathname 一致。
        full_path = urllib.parse.urlsplit(base + path).path
        headers["authx"] = _authx(method, full_path, query, data)
    req = urllib.request.Request(url, data=data, method=method, headers=headers)
    try:
        with urllib.request.urlopen(req, timeout=20) as r:
            blob = r.read(_MAX_POSTER if raw else _MAX_BODY)
            ctype = r.headers.get("Content-Type") or ""
    except urllib.error.HTTPError as e:
        snippet = ""
        try:
            snippet = e.read().decode("utf-8", "replace")[:300]
        except Exception:
            pass
        raise Error("飞牛影视 HTTP %s：%s" % (e.code, snippet or e.reason))
    except Exception as e:
        raise Error("飞牛影视连接失败：%s" % e)
    if raw:
        return blob, ctype
    try:
        d = json.loads(blob.decode("utf-8"))
    except Exception:
        raise Error("飞牛影视返回非 JSON")
    code = d.get("code")
    if code not in (0, "0"):
        raise Error("飞牛影视：%s" % (d.get("msg") or "code %s" % code))
    return d.get("data")


def _login(base):
    user = str(config.g("FEINIU_USER", "") or "").strip()
    pw = str(config.g("FEINIU_PASS", "") or "")
    if not user or not pw:
        raise Error("未配置飞牛影视账号")
    body = {
        "username": user,
        "password": hashlib.sha256(pw.encode("utf-8")).hexdigest(),
        "app_name": "trimemedia-web",
    }
    data = _http("POST", base, "/api/v2/user/loginByPassword", body=body)
    token = str((data or {}).get("token") or "")
    if not token:
        raise Error("飞牛影视登录未返回 token")
    return token


def _token(base, force=False):
    user = str(config.g("FEINIU_USER", "") or "").strip()
    with _LOCK:
        fresh = (not force and bool(_TOKEN["value"])
                 and _TOKEN["base"] == base and _TOKEN["user"] == user
                 and time.time() - _TOKEN["ts"] < _TOKEN_TTL)
        if fresh:
            return _TOKEN["value"]
        tok = _login(base)
        _TOKEN.update({"value": tok, "ts": time.time(),
                       "base": base, "user": user})
        return tok


def _request(method, path, query=None, body=None):
    base = base_url()
    if not base:
        raise Error("未配置 FEINIU_URL")
    tok = _token(base)
    try:
        return _http(method, base, path, query=query, body=body, token=tok)
    except Error as e:
        msg = str(e).lower()
        if not any(k in msg for k in ("token", "auth", "登录", " 401", " 403")):
            raise
        tok = _token(base, force=True)
        return _http(method, base, path, query=query, body=body, token=tok)


def _poster_url(p):
    p = str(p or "")
    if not p:
        return ""
    return "/api/feiniu/poster?p=" + urllib.parse.quote("remote:" + p, safe="")


def _poster_path(d):
    p = d.get("posters")
    if isinstance(p, list):
        p = p[0] if p else ""
    if isinstance(p, dict):
        p = p.get("path") or p.get("url") or ""
    if not p:
        p = d.get("poster") or ""
    return p


def _year(x):
    return str(x.get("release_date") or x.get("air_date") or "")[:4]


def _map_item(x):
    t = str(x.get("type") or "")
    return {
        "guid": str(x.get("guid") or ""),
        "type": t,
        "title": x.get("title") or "",
        "original_title": x.get("original_title") or "",
        "posters": x.get("poster") or "",
        "release_date": x.get("release_date") or "",
        "first_air_date": x.get("air_date") or "",
        "number_of_seasons": x.get("number_of_seasons") or 0,
        "number_of_episodes": x.get("number_of_episodes") or 0,
        "vote_average": x.get("vote_average") or 0,
        "year": _year(x),
        "poster": _poster_url(x.get("poster")),
        "kind": "剧集" if t == "TV" else "电影",
    }


def libraries():
    raw = _request("GET", "/api/v1/mediadb/list") or []
    sums = _request("GET", "/api/v1/mediadb/sum") or {}
    out = []
    for x in raw:
        if not isinstance(x, dict):
            continue
        guid = str(x.get("guid") or "")
        try:
            count = int(sums.get(guid) or 0)
        except Exception:
            count = 0
        out.append({"guid": guid, "title": x.get("title") or "",
                    "category": x.get("category") or "",
                    "tv_count": 0, "movie_count": 0, "count": count})
    return out


def items(library, q, offset, limit):
    limit = max(1, min(200, int(limit or 80)))
    offset = max(0, int(offset or 0))
    page = offset // limit + 1
    if q:
        rows = _request("GET", "/api/v1/search/list",
                        query={"q": q, "page": page,
                               "page_size": limit}) or []
        rows = [x for x in rows
                if isinstance(x, dict) and x.get("type") in ("TV", "Movie")]
        total = offset + len(rows) + (1 if len(rows) >= limit else 0)
    else:
        body = {"tags": {"type": ["Movie", "TV"]},
                "exclude_grouped_video": 1,
                "page": page, "page_size": limit,
                "sort_column": "Title", "sort_type": "Asc"}
        if library and library != "all":
            body["ancestor_guid"] = library
        res = _request("POST", "/api/v1/item/list", body=body) or {}
        rows = [x for x in (res.get("list") or []) if isinstance(x, dict)]
        try:
            total = int(res.get("total") or 0)
        except Exception:
            total = len(rows)
    return {"items": [_map_item(x) for x in rows
                      if x.get("type") in ("TV", "Movie")],
            "total": total, "offset": offset, "limit": limit}


def _file_name(f):
    p = str(f.get("file_path") or "")
    return os.path.basename(p) if p else str(f.get("filename") or "")


def item(guid):
    g = urllib.parse.quote(str(guid), safe="")
    d = _request("GET", "/api/v1/item/" + g) or {}
    if not isinstance(d, dict) or not d.get("guid"):
        return None
    out = _map_item(d)
    out["overview"] = d.get("overview") or ""
    out["poster"] = _poster_url(_poster_path(d))
    out["seasons"] = []
    out["files"] = []
    try:
        files = _request("GET", "/api/v1/media/itemfile/" + g) or []
    except Error:
        files = []
    fmap = {}
    for f in files:
        if isinstance(f, dict) and f.get("item_guid"):
            fmap.setdefault(str(f.get("item_guid")), f)
    if out["type"] == "TV":
        seasons = _request("GET", "/api/v1/season/list/" + g) or []
        seasons = [s for s in seasons if isinstance(s, dict)]
        seasons.sort(key=lambda s: (s.get("season_number") is None,
                                    s.get("season_number") or 0))
        for s in seasons:
            sguid = str(s.get("guid") or "")
            try:
                eps = _request("GET", "/api/v1/episode/list/"
                               + urllib.parse.quote(sguid, safe="")) or []
            except Error:
                eps = []
            eps = [e for e in eps if isinstance(e, dict)]
            eps.sort(key=lambda e: (e.get("episode_number") or 0))
            sd = {"guid": sguid, "title": s.get("title") or "",
                  "season": s.get("season_number") or 0,
                  "episode_count": len(eps), "episodes": []}
            for e in eps:
                eg = str(e.get("guid") or "")
                f = fmap.get(eg) or {}
                ep = {"guid": eg, "title": e.get("title") or "",
                      "season": e.get("season_number") or sd["season"],
                      "episode": e.get("episode_number") or 0,
                      "path": _file_name(f) if f else "",
                      "size": f.get("size") or 0}
                sd["episodes"].append(ep)
                out["files"].append(ep)
            out["seasons"].append(sd)
    else:
        out["files"] = [{"path": _file_name(f), "size": f.get("size") or 0,
                         "season": f.get("season_number") or 0,
                         "episode": f.get("episode_number") or 0,
                         "title": out.get("title") or ""}
                        for f in files if isinstance(f, dict)]
    return out


def poster_bytes(path):
    p = str(path or "")
    if not p.startswith("/") or ".." in p or "\\" in p:
        raise Error("海报路径非法")
    base = base_url()
    if not base:
        raise Error("未配置 FEINIU_URL")
    tok = _token(base)
    blob, ctype = _http("GET", base, "/api/v1/sys/img" + p,
                        token=tok, raw=True)
    if not str(ctype).lower().startswith("image/") or not blob:
        raise Error("海报响应非法")
    if len(blob) > _MAX_POSTER:
        raise Error("海报过大")
    return blob, ctype

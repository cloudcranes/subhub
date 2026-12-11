"""网盘引擎：PanSou 搜索 + CloudSaver /pan123 转存 + CD2 校验/管理 + SmartStrm 触发。"""
import json, re, time, threading, html as _html, urllib.request, urllib.parse, urllib.error, http.cookiejar

from core.net import force_ipv4 as _force_ipv4
_force_ipv4()
from core.config import g, CATEGORY_CID
from integrations import cd2

PANSOU = g("PANSOU_BASE", "http://127.0.0.1:8889/api")
CS_BASE = g("CLOUDSAVER_BASE", "http://127.0.0.1:8008/api")
CS_USER = g("CLOUDSAVER_USER", "admin")
CS_PASS = g("CLOUDSAVER_PASS", "")
SS_BASE = g("SMARTSTRM_BASE", "http://127.0.0.1:8024")
SS_USER = g("SMARTSTRM_USER", "Alanmaster")
SS_PASS = g("SMARTSTRM_PASS", "")


def reload_env():
    global PANSOU, CS_BASE, CS_USER, CS_PASS, SS_BASE, SS_USER, SS_PASS
    PANSOU = g("PANSOU_BASE", "http://127.0.0.1:8889/api")
    CS_BASE = g("CLOUDSAVER_BASE", "http://127.0.0.1:8008/api")
    CS_USER = g("CLOUDSAVER_USER", "admin")
    CS_PASS = g("CLOUDSAVER_PASS", "")
    SS_BASE = g("SMARTSTRM_BASE", "http://127.0.0.1:8024")
    SS_USER = g("SMARTSTRM_USER", "Alanmaster")
    SS_PASS = g("SMARTSTRM_PASS", "")
    global _ss_cj
    _ss_cj = None
    try:
        _ss_webhook_cache.clear()
    except Exception:
        pass
    _cs_token["t"] = None
    _cs_token["ts"] = 0
    # v2.29.0：排除源 / 健康缓存随配置刷新
    try:
        _HEALTH_CACHE["data"] = None
        _HEALTH_CACHE["ts"] = 0
    except Exception:
        pass

# D3-P2：旧正则 `123[^\s]*\.(com|cn)/s/` 会把 123abc.com、123456.cn 之类任意站点的
# /s/ 路径当成 123 分享链接（甚至 12306.cn 之类的链接也会命中），抓取到错误 share_code。
# 收敛为只认 123pan 官方域名（含已知镜像）下的 /s/<code>，以及旧式 123pan.cn/123pan/。
_P123_HOST_RE = r"(?:123pan\.com|123684\.com|123865\.com|123912\.com|123pan\.cn|www\.123pan\.com|www\.123684\.com|www\.123865\.com|www\.123912\.com|www\.123pan\.cn)"
SHARE_RE = re.compile(r"https?://(?:[A-Za-z0-9\-]+\.)?" + _P123_HOST_RE +
                      r"(?:/s/|/123pan/)([A-Za-z0-9_\-]+)")

# ---------- PanSou ----------
# ---------- PanSou 源可见性与排除（v2.29.0）----------
# PanSou 的 src/exclude/plugins 参数全部被服务端忽略，没有服务端过滤，
# 只能按响应 item 的 `source` 字段（形如 `plugin:5266ys` / `tg:MCPH03`）客户端后过滤。
_HEALTH_CACHE = {"ts": 0.0, "data": None}


def _excluded_sources():
    raw = g("PANSOU_EXCLUDE_SOURCES", "dy4k,kkv") or ""
    out = set()
    for part in str(raw).split(","):
        s = part.strip().lower()
        if s:
            out.add(s)
    return out


def _bare_source(name):
    s = str(name or "").strip().lower()
    for pre in ("plugin:", "tg:"):
        if s.startswith(pre):
            return s[len(pre):]
    return s


def _source_excluded(source, excluded):
    """source 大小写不敏感；同时比对原值与去 plugin:/tg: 前缀后的裸名。"""
    if not excluded:
        return False
    s = str(source or "").strip().lower()
    if not s:
        return False
    return s in excluded or _bare_source(s) in excluded


def filter_source_items(obj, excluded=None):
    """递归丢弃 `source` 命中排除集的 dict 项，其余结构与字段原样保留。"""
    if excluded is None:
        excluded = _excluded_sources()
    if isinstance(obj, dict):
        return {k: filter_source_items(v, excluded) for k, v in obj.items()}
    if isinstance(obj, list):
        out = []
        for it in obj:
            if isinstance(it, dict) and _source_excluded(it.get("source"), excluded):
                continue
            out.append(filter_source_items(it, excluded))
        return out
    return obj


def pansou_search(keyword, cloud="123", exclude=None):
    body = json.dumps({"kw": keyword, "cloud_types": [cloud], "res": "merge"}).encode()
    req = urllib.request.Request(PANSOU + "/search", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=30) as r:
        data = json.loads(r.read().decode("utf-8", "ignore"))
    if exclude is None:
        exclude = _excluded_sources()
    if exclude:
        try:
            data = filter_source_items(data, exclude)
        except Exception:
            pass
    return data


def pansou_health(timeout=3):
    """GET PANSOU_BASE/health；模块级 TTL 缓存；失败返回 {ok:False,error}，绝不抛。"""
    try:
        ttl = float(g("PANSOU_HEALTH_TTL", "60") or 60)
    except Exception:
        ttl = 60.0
    now = time.time()
    cached = _HEALTH_CACHE.get("data")
    if cached is not None and (now - float(_HEALTH_CACHE.get("ts") or 0)) < ttl:
        return cached
    try:
        url = str(PANSOU).rstrip("/") + "/health"
        with urllib.request.urlopen(url, timeout=timeout) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
        if not isinstance(data, dict):
            data = {"ok": False, "error": "health 返回非对象"}
    except Exception as e:
        data = {"ok": False, "error": "%s: %s" % (type(e).__name__, e)}
    _HEALTH_CACHE["data"] = data
    _HEALTH_CACHE["ts"] = now
    return data


def _status_names(v):
    res = []
    if isinstance(v, list):
        for x in v:
            if isinstance(x, str) and x.strip():
                res.append(x.strip())
            elif isinstance(x, dict) and x.get("name"):
                res.append(str(x["name"]).strip())
    return res


def pansou_source_status(timeout=3):
    """基于 pansou_health 的紧凑健康摘要；兼容字段缺失/异常，绝不抛。"""
    out = {"ok": False, "error": None, "plugins": 0,
           "plugin_failing": [], "plugin_degraded": [],
           "channel_failing": [], "failing_sources": [],
           "excluded": sorted(_excluded_sources())}
    try:
        h = pansou_health(timeout=timeout)
    except Exception as e:
        out["error"] = "%s: %s" % (type(e).__name__, e)
        return out
    if not isinstance(h, dict):
        out["error"] = "health 返回非对象"
        return out
    if h.get("ok") is False:
        out["error"] = str(h.get("error") or "health 不可用")
        return out
    out["ok"] = True
    live = h.get("liveness") if isinstance(h.get("liveness"), dict) else {}
    ps = live.get("plugin_status") if isinstance(live.get("plugin_status"), dict) else {}
    # plugins 数量：plugin_status 里各计数求和；若给出名单则取名单长度
    total = 0
    for k in ("ok", "failing", "degraded", "zero_yield"):
        v = ps.get(k)
        if isinstance(v, int) and not isinstance(v, bool):
            total += v
        else:
            total += len(_status_names(v))
    out["plugins"] = total
    # live 真实字段：liveness.failing_plugins / degraded_plugins / failing_channels（详细 list）
    fp = live.get("failing_plugins")
    dp = live.get("degraded_plugins")
    fc = live.get("failing_channels")
    out["plugin_failing"] = _status_names(fp) or _status_names(ps.get("failing"))
    out["plugin_degraded"] = _status_names(dp) or _status_names(ps.get("degraded"))
    ch = live.get("channel_status") if isinstance(live.get("channel_status"), dict) else {}
    out["channel_failing"] = (_status_names(fc)
                              or _status_names(ch.get("failing"))
                              or _status_names(live.get("channel_failing")))
    # failing_sources：优先 failing_plugins + degraded_plugins 的 {name,last_error}
    fs = []
    for lst in (fp, dp):
        for it in (lst if isinstance(lst, list) else []):
            if isinstance(it, dict) and str(it.get("name") or it.get("plugin") or "").strip():
                fs.append({"name": str(it.get("name") or it.get("plugin")).strip(),
                           "error": str(it.get("last_error") or it.get("error") or "")})
    if not fs:
        # 兼容旧结构：liveness.plugins[] 明细，其次 plugin_status.failing 名单
        plist = live.get("plugins")
        if isinstance(plist, list):
            for it in plist:
                if not isinstance(it, dict):
                    continue
                st = str(it.get("status") or "").lower()
                lerr = it.get("last_error") or it.get("error")
                if lerr or st in ("failing", "error", "degraded", "zero_yield"):
                    nm = str(it.get("name") or it.get("plugin") or "").strip()
                    if nm:
                        fs.append({"name": nm, "error": str(lerr or st)})
        if not fs:
            for it in ps.get("failing") if isinstance(ps.get("failing"), list) else []:
                if isinstance(it, dict) and it.get("name"):
                    fs.append({"name": str(it["name"]), "error": str(it.get("last_error") or it.get("error") or "failing")})
    out["failing_sources"] = fs[:10]
    return out

def link_type_stats(keyword):
    """统计 PanSou 全量结果里各网盘链接数量（用于无 123 源时给换源建议）。"""
    try:
        body = json.dumps({"kw": keyword, "res": "merge"}).encode()
        req = urllib.request.Request(PANSOU + "/search", data=body, method="POST")
        req.add_header("Content-Type", "application/json")
        with urllib.request.urlopen(req, timeout=20) as r:
            data = json.loads(r.read().decode("utf-8", "ignore"))
    except Exception:
        return {}
    stats = {}
    try:
        mb = (data.get("data") or {}).get("merged_by_type") if isinstance(data.get("data"), dict) else None
        if isinstance(mb, dict):
            for t, lst in mb.items():
                if isinstance(lst, list) and lst:
                    stats[str(t).lower()] = len(lst)
            if stats:
                return stats
    except Exception:
        pass
    def walk(o):
        if isinstance(o, dict):
            lk = o.get("links")
            if isinstance(lk, list):
                for x in lk:
                    if isinstance(x, dict):
                        t = (x.get("type") or "").lower()
                        if t:
                            stats[t] = stats.get(t, 0) + 1
            for v in o.values():
                if isinstance(v, (dict, list)):
                    walk(v)
        elif isinstance(o, list):
            for v in o:
                walk(v)
    walk(data)
    return stats

def extract_123_links(obj, out=None, depth=0):
    """递归从 PanSou 结果里抽取 123 分享 (url,pwd,备注)。"""
    if out is None:
        out = []
    if depth > 8:
        return out
    if isinstance(obj, dict):
        # 常见: {url/link, password/pwd, note/title}
        u = obj.get("url") or obj.get("link") or ""
        pwd = obj.get("password") or obj.get("pwd") or ""
        note = obj.get("note") or obj.get("title") or ""
        if isinstance(u, str) and SHARE_RE.search(u):
            out.append({"url": u, "pwd": pwd, "note": note})
        for v in obj.values():
            extract_123_links(v, out, depth + 1)
    elif isinstance(obj, list):
        for v in obj:
            extract_123_links(v, out, depth + 1)
    elif isinstance(obj, str):
        m = SHARE_RE.search(obj)
        if m:
            out.append({"url": obj, "pwd": "", "note": ""})
    if depth == 0:
        # 去重：同一 123 分享（按归一化 shareCode/url）只保留第一次出现，并尽量补全 pwd / note
        idx = {}
        uniq = []
        for it in out:
            ps = parse_share(it.get("url", "")) or {}
            key = ps.get("shareCode") or (it.get("url", "").split("?")[0])
            if key in idx:
                prev = uniq[idx[key]]
                if not prev.get("pwd") and it.get("pwd"):
                    prev["pwd"] = it["pwd"]
                if not prev.get("note") and it.get("note"):
                    prev["note"] = it["note"]
                continue
            idx[key] = len(uniq)
            uniq.append(it)
        return uniq
    return out

def parse_share(url, pwd=""):
    url = urllib.parse.unquote(url or "")
    m = SHARE_RE.search(url)
    if not m:
        return None
    share_code = m.group(1)
    receive = pwd or ""
    q = urllib.parse.urlparse(url).query
    if not receive and q:
        p = urllib.parse.parse_qs(q)
        receive = (p.get("pwd") or [""])[0]
    if not receive:
        mm = re.search(r"提取码[：:]\s*([A-Za-z0-9]{4})", url)
        if mm:
            receive = mm.group(1)
    return {"shareCode": share_code, "receiveCode": receive}

# ---------- CloudSaver ----------
_cs_token = {"t": None, "ts": 0}
# D3-P2：cs_tok() 被多个下载/搜索线程并发调用，token 过期时每个线程都会各自
# cs_login()（CloudSaver 有登录频控），且 "_cs_token['t'] = tok; ts = time.time()"
# 在两行之间不是原子的，可能读到新 token 配旧 ts。这里用锁把「检查过期→登录→写回」串行化。
_CS_LOCK = threading.Lock()
def cs_login():
    body = json.dumps({"username": CS_USER, "password": CS_PASS}).encode()
    req = urllib.request.Request(CS_BASE + "/user/login", data=body, method="POST")
    req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=15) as r:
        d = json.loads(r.read().decode())
    tok = (d.get("data") or {}).get("token") or d.get("token")
    _cs_token["t"] = tok; _cs_token["ts"] = time.time()
    return tok

def cs_tok():
    with _CS_LOCK:
        if not _cs_token["t"] or time.time() - _cs_token["ts"] > 1800:
            cs_login()
        return _cs_token["t"]

def _cs(method, path, params=None, body=None, timeout=25):
    url = CS_BASE + path
    if params:
        url += "?" + urllib.parse.urlencode(params)
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(url, data=data, method=method)
    req.add_header("Authorization", "Bearer " + (cs_tok() or ""))
    if data:
        req.add_header("Content-Type", "application/json")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read().decode("utf-8", "ignore"))

def cs_share_info(share_code, receive_code):
    return _cs("GET", "/pan123/share-info", {"shareCode": share_code, "receiveCode": receive_code})

def cs_save(share_code, receive_code, files, folder_id):
    share_info_list = files
    fids = [f.get("fileId") for f in files]
    body = {"shareInfoList": share_info_list, "shareCode": share_code,
            "receiveCode": receive_code, "fileId": fids[0] if fids else "",
            "folderId": str(folder_id), "fids": fids}
    return _cs("POST", "/pan123/save", body=body)

def cs_folders(parent_cid=""):
    params = {"parentCid": parent_cid} if parent_cid else {}
    return _cs("GET", "/pan123/folders", params)

def cs_search(keyword, channel_id="", last=""):
    """调用 CloudSaver 聚合搜索（自身频道 + 外部源 PanSou）。返回原始结构。"""
    params = {"keyword": keyword}
    if channel_id:
        params["channelId"] = channel_id
    if last:
        params["lastMessageId"] = last
    return _cs("GET", "/search", params, timeout=60)

def _cc_links(batches):
    out=[]
    for b in (batches or []):
        if not isinstance(b, dict):
            continue
        for it in (b.get("list") or []):
            raw_title = it.get("title") or it.get("completeTitle") or ""
            title = re.sub(r"^\s*名称[:：]\s*", "", raw_title).strip() or raw_title
            title = re.sub(r"^[^\w]+", "", title).strip() or title
            img = it.get("image") or ""
            if not img and isinstance(it.get("images"), list) and it["images"]:
                img = it["images"][0] if isinstance(it["images"][0], str) else ""
            content_html = it.get("content") or ""
            desc = re.sub(r"<[^>]+>", "", content_html)
            try:
                desc = _html.unescape(desc)
            except Exception:
                pass
            desc = re.sub(r"^\s*名称[:：].*?描述[:：]\s*", "", desc)
            desc = re.sub(r"^[^\w]+", "", desc.strip()) if desc else desc
            desc = re.sub(r"[\U0001F000-\U0001FAFF\u2600-\u27BF\uFE0F\u2B00-\u2BFF]+", " ", desc)
            desc = re.sub(r"\s+", " ", desc).strip()[:220]
            channel = it.get("channel") or ""
            pub = it.get("pubDate") or it.get("datetime") or ""
            for l in (it.get("cloudLinks") or []):
                if str(l.get("cloudType")) != "pan123":
                    continue
                url = l.get("link") or l.get("url") or ""
                ps = parse_share(url)
                if not ps:
                    continue
                out.append({"url": url, "pwd": ps.get("receiveCode", ""),
                            "note": title, "title": title, "image": img, "desc": desc,
                            "channel": channel, "pubDate": str(pub)[:10],
                            "shareCode": ps["shareCode"], "receiveCode": ps.get("receiveCode", "")})
    return out

# 优先并行点查的 123 相关 TG 频道（避免 CloudSaver 全量 95 频道 40s+ 慢查询）
CS123_CHANNELS = ["xx123pan", "zyzhpd123", "yp123pan", "yingshifenxiang123",
                  "zyfb123", "wp123zy", "taoxgzy", "a123fxme", "pan_guangya"]

def cs_search_links(keyword, chan_budget=1.8, channels=None):
    """PanSou 直连先返回(快) + 并行点查 123 相关频道(限时 chan_budget)，合并按 shareCode 去重。
    典型首搜 1-3s，避免 CloudSaver 全量 95 频道 40s+ 慢查询。
    返回 [{url,pwd,note,title,image,desc,channel,pubDate,shareCode,receiveCode}]。"""
    from concurrent.futures import ThreadPoolExecutor, as_completed
    chans = channels or CS123_CHANNELS
    def _chan(ch):
        try:
            d = _cs("GET", "/search", {"keyword": keyword, "channelId": ch}, timeout=10)
            return _cc_links(d.get("data") if isinstance(d.get("data"), list) else [])
        except Exception:
            return []
    def _pansou():
        try:
            res=[]
            for x in extract_123_links(pansou_search(keyword)):
                ps = parse_share(x.get("url", "")) or {}
                res.append({"url": x.get("url", ""), "pwd": x.get("pwd", ""),
                            "note": x.get("note", ""), "title": x.get("note", ""),
                            "image": "", "desc": "", "channel": "PanSou", "pubDate": "",
                            "shareCode": ps.get("shareCode", ""), "receiveCode": ps.get("receiveCode", "")})
            return res
        except Exception:
            return []
    out = _pansou()
    try:
        cs_tok()
    except Exception:
        pass
    ex = ThreadPoolExecutor(max_workers=len(chans))
    futs = [ex.submit(_chan, ch) for ch in chans]
    try:
        for f in as_completed(futs, timeout=chan_budget):
            try:
                out.extend(f.result() or [])
            except Exception:
                pass
    except Exception:
        pass
    try:
        ex.shutdown(wait=False, cancel_futures=True)
    except Exception:
        pass
    if not out:
        try:
            d = cs_search(keyword)
            out = _cc_links(d.get("data") if isinstance(d.get("data"), list) else [])
        except Exception:
            out = []
    seen, order = {}, []
    for it in out:
        k = it.get("shareCode") or it.get("url", "").split("?")[0]
        if not k:
            continue
        if k in seen:
            prev = seen[k]
            if not prev.get("receiveCode") and it.get("receiveCode"):
                prev["receiveCode"] = it["receiveCode"]; prev["pwd"] = it["receiveCode"]
            if not prev.get("image") and it.get("image"):
                prev["image"] = it["image"]
            if not prev.get("desc") and it.get("desc"):
                prev["desc"] = it["desc"]
            if not prev.get("title") and it.get("title"):
                prev["title"] = it["title"]
            continue
        seen[k] = it; order.append(k)
    return [seen[k] for k in order]

# ---------- SmartStrm ----------
_ss_cj = None
_ss_webhook_cache = {"url": "", "ts": 0.0}

def _ss_opener():
    """登录 SmartStrm 并返回带 cookie 的 opener。"""
    global _ss_cj
    if _ss_cj is None:
        _ss_cj = http.cookiejar.CookieJar()
    op = urllib.request.build_opener(urllib.request.HTTPCookieProcessor(_ss_cj))
    # SmartStrm /login 必须 form-urlencoded（JSON 会返回登录页 HTML）
    body = urllib.parse.urlencode({"username": SS_USER, "password": SS_PASS}).encode()
    r = op.open(urllib.request.Request(SS_BASE + "/login", data=body, method="POST",
               headers={"Content-Type": "application/x-www-form-urlencoded"}), timeout=15)
    r.read()
    return op


def ss_run(task="123"):
    op = _ss_opener()
    r2 = op.open(urllib.request.Request(SS_BASE + "/api/run",
                data=json.dumps({"name": task}).encode(), method="POST",
                headers={"Content-Type": "application/json"}), timeout=15)
    return json.loads(r2.read().decode("utf-8", "ignore"))


def ss_webhook(timeout=15):
    """从 SmartStrm /api/settings 读取带 token 的 webhook 地址（缓存 10 分钟）。"""
    now = time.time()
    cached = _ss_webhook_cache.get("url") or ""
    if cached and now - float(_ss_webhook_cache.get("ts") or 0) < 600:
        return cached
    op = _ss_opener()
    r = op.open(urllib.request.Request(SS_BASE + "/api/settings"), timeout=timeout)
    d = json.loads(r.read().decode("utf-8", "ignore"))
    url = ((d.get("webhook") or {}).get("url") or "").strip()
    if not url:
        raise RuntimeError("SmartStrm 未返回 webhook 地址")
    _ss_webhook_cache.update({"url": url, "ts": now})
    return url


def ss_trigger_a_task(storage_path, task="123", timeout=15):
    """直接调用 SmartStrm a_task webhook，增量触发出片；无需 CD2 事件。"""
    url = ss_webhook()
    body = {"event": "a_task",
            "task": {"name": task, "storage_path": storage_path,
                     "incremental": True, "keep_local_asset": True},
            "delay": 0, "debounce": 2}
    req = urllib.request.Request(url, data=json.dumps(body, ensure_ascii=False).encode(),
                                 method="POST", headers={"Content-Type": "application/json"})
    r = urllib.request.urlopen(req, timeout=timeout)
    return json.loads(r.read().decode("utf-8", "ignore"))

# ---------- 分享预览（临时转存 -> CD2 列目录 -> 清理）----------
PREVIEW_ROOT = "/123云盘"          # 放在 123 根下，避开 /EMBY 以免被 SmartStrm 扫描出 strm
def preview_share(share_code, receive_code, depth=3, max_nodes=400, keep=False):
    """返回分享内部文件树。文件夹分享走临时转存+CD2列举（秒传、无带宽），列完立即删除临时目录。"""
    info = cs_share_info(share_code, receive_code)
    data = (info or {}).get("data") or {}
    root = data.get("list") or []
    items = [{"name": x.get("fileName"), "size": x.get("fileSize") or 0,
              "isDir": bool(x.get("isFolder")), "id": x.get("fileId")} for x in root]
    if not root:
        return {"success": False, "error": "分享为空或无法解析（可能失效/需提取码）", "tree": []}
    only_files = all(not x.get("isFolder") for x in root)
    if only_files:
        tree = [{"depth": 0, "name": i["name"], "size": i["size"], "isDir": False, "rel": i["name"]} for i in items]
        return {"success": True, "root": items, "tree": tree, "truncated": False, "transferred": False}
    tmp_name = "_preview_%d" % int(time.time())
    tmp_path = "%s/%s" % (PREVIEW_ROOT, tmp_name)
    try:
        cd2.create_folder(PREVIEW_ROOT, tmp_name)
        listing = cd2.list_dir(PREVIEW_ROOT, force=True)
        if listing.get("status") != "0":
            # CD2 鉴权失效时原实现只看到空 files，误报「临时目录创建失败」，把用户引向错误方向
            return {"success": False,
                    "error": "CD2 不可用：status=%s %s（请检查 CD2 token / CD2_BASE）" % (
                        listing.get("status"), listing.get("errmsg") or ""),
                    "cd2_error": True, "tree": []}
        tid = None
        for f in listing.get("files", []):
            if f.get("name") == tmp_name and f.get("isDirectory"):
                tid = f.get("id"); break
        if not tid:
            return {"success": False, "error": "临时目录创建失败", "tree": []}
        save = cs_save(share_code, receive_code, root, tid)
        if not (save or {}).get("success"):
            return {"success": False, "error": (save or {}).get("message") or "转存失败", "tree": []}
        time.sleep(1)
        tree = []; state = {"n": 0, "trunc": False}
        def walk(path, d, relbase):
            if state["n"] >= max_nodes:
                state["trunc"] = True; return
            r = cd2.list_dir(path, force=True)
            for f in r.get("files", []):
                if state["n"] >= max_nodes:
                    state["trunc"] = True; return
                state["n"] += 1
                rel = relbase + "/" + (f.get("name") or "")
                tree.append({"depth": d, "name": f.get("name"),
                             "size": f.get("size") or 0, "isDir": bool(f.get("isDirectory")), "rel": rel})
                if f.get("isDirectory") and d + 1 < depth:
                    walk(f.get("fullPath"), d + 1, rel)
        for i in items:
            tree.append({"depth": 0, "name": i["name"], "size": i["size"], "isDir": True, "rel": i["name"]})
            state["n"] += 1
            walk("%s/%s" % (tmp_path, i["name"]), 1, i["name"])
        return {"success": True, "root": items, "tree": tree,
                "truncated": state["trunc"], "transferred": True,
                "tmp_path": (tmp_path if keep else None), "tmp_name": tmp_name}
    finally:
        if not keep:
            try:
                cd2.delete_path(tmp_path)
            except Exception:
                pass

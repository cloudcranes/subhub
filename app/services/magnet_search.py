"""磁力搜索：聚合公开索引站，返回统一结果。

设计原则：
- 外部站点结构易变，每个源独立适配，单源失败只记 errors，不抛异常；
- 只接受 magnet:?xt=urn:btih:，其它链接一律丢弃；
- 结果按 infoHash 去重，优先保留 seeders 更高的条目；
- 固定请求站点，不接收用户提供的 URL，避免 SSRF。
"""
import html
import re
import time
import urllib.parse
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, wait

import requests

from core import config
from core.cache import LRUDict
from integrations import jiaofu

_UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
       "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")
_CACHE = LRUDict(256)
_CACHE_TTL = 300
_HASH_RE = re.compile(r"(?i)^[0-9a-f]{40}$|^[0-9a-z]{32}$")
_MAGNET_RE = re.compile(r"(?i)^magnet:\?xt=urn:btih:([0-9a-z]{32,40})")
_SIZE_RE = re.compile(r"(?i)([\d.]+)\s*(B|KB|KiB|MB|MiB|GB|GiB|TB|TiB)")

# D-19：视频扩展名白名单 / 非视频黑名单 / 最小体积阈值（默认 50MB）
VIDEO_EXTS = {
    ".mp4", ".mkv", ".avi", ".rmvb", ".rm", ".ts", ".m2ts", ".mov",
    ".wmv", ".flv", ".webm", ".mpg", ".mpeg", ".m4v", ".vob", ".3gp",
    ".ogv", ".divx", ".xvid", ".f4v", ".asf",
}
NONVIDEO_EXTS = {
    ".txt", ".nfo", ".srt", ".ass", ".ssa", ".sub", ".idx", ".sup",
    ".jpg", ".jpeg", ".png", ".gif", ".webp", ".bmp", ".pdf",
    ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".epub", ".mobi",
    ".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".exe", ".apk", ".dmg",
    ".mp3", ".flac", ".wav", ".ape", ".m4a", ".aac", ".ogg",
}
_EXT_RE = re.compile(r"\.([a-z]{2,5})(?=[\s\]\)]|$)", re.I)

# 搜索词里的显式季标：「第3季 / 第三季 / S03 / Season 3」。
# \b 在中文与字母相邻时不可靠，故用前后 lookaround。
_SEASON_Q_RE = re.compile(
    r"(?:第\s*([0-9一二三四五六七八九十]+)\s*季)"
    r"|(?i:(?<![a-z0-9])s0?(\d{1,2})(?![0-9]))"
    r"|(?i:(?<![a-z0-9])season\s*0?(\d{1,2})(?![0-9]))")
_CN_SEASON = {"一": 1, "二": 2, "三": 3, "四": 4, "五": 5,
              "六": 6, "七": 7, "八": 8, "九": 9, "十": 10}


def clean_query(query):
    s = re.sub(r"[《》]", "", str(query or "")).strip()
    return re.sub(r"\s+", " ", s)


def _season_num(raw):
    if raw in _CN_SEASON:
        return _CN_SEASON[raw]
    try:
        return int(raw)
    except Exception:
        return 0


def parse_season_query(query):
    """把「剧名 第3季 / 剧名 S03」拆成 (剧名, 季号)；无显式季标返回 (剧名, 0)。

    只有显式季标才拆分，避免把「三体2」这类以数字结尾的标题误当季号。
    """
    q = clean_query(query)
    m = _SEASON_Q_RE.search(q)
    if not m:
        return q, 0
    season = _season_num(next((x for x in m.groups() if x), ""))
    if season <= 0:
        return q, 0
    base = clean_query((q[:m.start()] + " " + q[m.end():]).strip())
    base = re.sub(r"[\s,，、+/|·:：;；\-—_]+$", "", base).strip()
    if not base:
        return q, 0
    return base, season


def _min_size_mb():
    try:
        return max(0, int(float(config.g("MAGNET_MIN_SIZE_MB", "50"))))
    except Exception:
        return 50


def _ext_of(title):
    """取标题里最后的字母扩展名（忽略 1080/264 等纯数字 token）。"""
    exts = _EXT_RE.findall(str(title or "").lower())
    return ("." + exts[-1]) if exts else ""


def classify_item(it, min_bytes=0):
    """D-19：给单条结果打 video/too_small/suspicious 标记（原地修改并返回）。"""
    ext = _ext_of((it or {}).get("title"))
    it["ext"] = ext
    if ext in VIDEO_EXTS:
        it["video"] = True
    elif ext in NONVIDEO_EXTS:
        it["video"] = False
    else:
        it["video"] = None
    sz = int((it or {}).get("size_bytes") or 0)
    it["too_small"] = bool(min_bytes and sz > 0 and sz < min_bytes)
    it["suspicious"] = bool(it["video"] is False or it["too_small"])
    return it


def enabled():
    return str(config.g("MAGNET_SEARCH_ENABLED", "1")).strip().lower() not in (
        "0", "false", "no", "off")


def _sources():
    raw = str(config.g("MAGNET_SEARCH_SOURCES", "jiaofu") or "")
    out = []
    for s in raw.split(","):
        s = s.strip().lower()
        if s and s not in out:
            out.append(s)
    return out or ["jiaofu"]


def _timeout():
    # 20s：教父冷启动要登录/PoW/搜索/详情，8s 会让服务重启后的首次磁力搜索误报 timeout。
    try:
        return max(3, min(30, int(float(config.g("MAGNET_SEARCH_TIMEOUT", "20")))))
    except Exception:
        return 20


def _get(url, timeout=None):
    r = requests.get(url, timeout=timeout or _timeout(),
                     headers={"User-Agent": _UA, "Accept-Language": "zh-CN,zh;q=0.9"})
    r.raise_for_status()
    return r


def _size_bytes(text):
    s = str(text or "").replace(",", "").strip()
    m = _SIZE_RE.search(s)
    if not m:
        try:
            return int(float(s))
        except Exception:
            return 0
    try:
        n = float(m.group(1))
    except Exception:
        return 0
    unit = m.group(2).lower()
    mult = {"b": 1, "kb": 1024, "kib": 1024, "mb": 1024 ** 2, "mib": 1024 ** 2,
            "gb": 1024 ** 3, "gib": 1024 ** 3, "tb": 1024 ** 4, "tib": 1024 ** 4}
    return int(n * mult.get(unit, 1))


def _fmt_size(n):
    try:
        n = int(n)
    except Exception:
        return ""
    for unit, base in (("TiB", 1024 ** 4), ("GiB", 1024 ** 3), ("MiB", 1024 ** 2), ("KiB", 1024)):
        if n >= base:
            return "%.2f %s" % (n / base, unit)
    return "%d B" % n


def _clean_title(s):
    s = html.unescape(str(s or ""))
    s = re.sub(r"<[^>]+>", " ", s)
    s = re.sub(r"\s+", " ", s).strip()
    return s[:300]


def _item(title, magnet, info_hash, size_bytes=0, seeders=0, leechers=0,
          source="", category="", pub_date="", files=None, show=""):
    m = _MAGNET_RE.match(str(magnet or "").strip())
    h = str(info_hash or "").strip().lower()
    if not m:
        return None
    if not h:
        h = m.group(1).lower()
    if not _HASH_RE.match(h):
        return None
    return {
        "title": _clean_title(title),
        "show": _clean_title(show),
        "magnet": str(magnet).strip(),
        "info_hash": h,
        "size_bytes": _size_bytes(size_bytes),
        "size_text": _fmt_size(_size_bytes(size_bytes)),
        "seeders": int(seeders or 0),
        "leechers": int(leechers or 0),
        "source": source,
        "category": str(category or ""),
        "pub_date": str(pub_date or ""),
        # 整季包：种子内文件清单 [{name,size_bytes}]，用于按集补缺（见 services/sub_magnet.py）
        "files": [f for f in (files or []) if isinstance(f, dict)],
    }


def _fetch_solidtorrents(q):
    url = "https://solidtorrents.to/api/v1/search?" + urllib.parse.urlencode({"q": q, "page": 1})
    data = _get(url).json()
    rows = data.get("results") or []
    out = []
    for row in rows:
        h = str(row.get("infohash") or row.get("infoHash") or "").strip()
        if not h:
            continue
        title = row.get("title") or row.get("name") or ""
        magnet = "magnet:?xt=urn:btih:%s&dn=%s" % (h, urllib.parse.quote(title))
        out.append(_item(title, magnet, h, row.get("size") or 0,
                         row.get("seeders") or 0, row.get("leechers") or 0,
                         "solidtorrents", row.get("category") or "", row.get("createdAt") or ""))
    return [x for x in out if x]


def _fetch_bt4g(q):
    url = "https://bt4gprx.com/search?" + urllib.parse.urlencode({"q": q, "page": "rss"})
    root = ET.fromstring(_get(url).content)
    out = []
    for item in root.iter("item"):
        title = item.findtext("title") or ""
        link = item.findtext("link") or ""
        desc = html.unescape(item.findtext("description") or "")
        size = _SIZE_RE.search(desc)
        m = re.search(r"(?i)([0-9a-f]{40})", desc)
        info_hash = m.group(1) if m else ""
        category = ""
        cm = re.search(r"<br>\s*([^<]+?)\s*<br>", desc)
        if cm:
            category = _clean_title(cm.group(1))
        pub = item.findtext("pubDate") or ""
        out.append(_item(title, link, info_hash, _size_bytes(size.group(0) if size else 0),
                         0, 0, "bt4g", category, pub))
    return [x for x in out if x]


def _fetch_nyaa(q):
    url = "https://nyaa.si/?" + urllib.parse.urlencode(
        {"page": "rss", "q": q, "c": "0_0", "f": "0"})
    root = ET.fromstring(_get(url).content)
    ns = {"nyaa": "https://nyaa.si/xmlns/nyaa"}
    out = []
    for item in root.iter("item"):
        title = item.findtext("title") or ""
        h = (item.findtext("nyaa:infoHash", namespaces=ns) or "").strip()
        if not h:
            continue
        seed = item.findtext("nyaa:seeders", namespaces=ns) or 0
        leech = item.findtext("nyaa:leechers", namespaces=ns) or 0
        size = item.findtext("nyaa:size", namespaces=ns) or ""
        cat = item.findtext("nyaa:category", namespaces=ns) or ""
        pub = item.findtext("pubDate") or ""
        magnet = "magnet:?xt=urn:btih:%s&dn=%s" % (h, urllib.parse.quote(title))
        out.append(_item(title, magnet, h, _size_bytes(size), seed, leech, "nyaa", cat, pub))
    return [x for x in out if x]


def _fetch_jiaofu(q, season=0):
    rows = jiaofu.search_magnets(q, limit=50, season=season)
    out = []
    for row in rows:
        sz = row.get("size_bytes") or _size_bytes(row.get("size"))
        out.append(_item(row.get("title") or "", row.get("magnet") or "", "",
                         size_bytes=sz, source="jiaofu", category="教父",
                         files=row.get("files") or [], show=row.get("show") or ""))
    return [x for x in out if x]


_FETCHERS = {
    "jiaofu": _fetch_jiaofu,
    "solidtorrents": _fetch_solidtorrents,
    "bt4g": _fetch_bt4g,
    "nyaa": _fetch_nyaa,
}


# 支持按季过滤的源（一个 magnet 可能是一整季，需按季号挑 show）。
_FETCHERS_SEASON = {"jiaofu"}


def _call_fetcher(name, q, season):
    fn = _FETCHERS.get(name)
    if fn is None:
        return []
    if name in _FETCHERS_SEASON:
        return fn(q, season)
    return fn(q)


def search(query, limit=20, sources=None, season=0):
    """聚合搜索。返回 {ok,items,sources,errors,cached}，永不抛出。

    season>0 时传给支持按季过滤的源（目前只有教父），避免把别的季的磁力混进来。
    """
    q = clean_query(query)
    if not q:
        return {"ok": False, "error": "q required", "items": [], "sources": [], "errors": []}
    if not enabled():
        return {"ok": False, "error": "磁力搜索已关闭", "items": [], "sources": [], "errors": []}
    try:
        limit = max(1, min(50, int(limit or 20)))
    except Exception:
        limit = 20
    try:
        season = max(0, int(season or 0))
    except Exception:
        season = 0
    srcs = [x for x in (sources or _sources()) if x in _FETCHERS]
    key = "%s|%s|%s|%s" % (q.lower(), ",".join(srcs), limit, season)
    hit = _CACHE.get(key)
    if hit and time.time() - hit[0] < _CACHE_TTL:
        out = dict(hit[1])
        out["cached"] = True
        return out

    merged = {}
    errors = []
    source_stats = []
    pool = ThreadPoolExecutor(max_workers=min(3, max(1, len(srcs))))
    futs = {pool.submit(_call_fetcher, s, q, season): s for s in srcs}
    # 总时限硬上限：某个源卡住时不能让整个搜索一直等它。
    deadline = time.monotonic() + max(1, _timeout())
    try:
        done, pending = wait(futs, timeout=max(0.05, deadline - time.monotonic()))
    except Exception:
        done, pending = set(), set(futs)
    for fut in done:
        s = futs[fut]
        try:
            rows = fut.result()
            source_stats.append({"name": s, "ok": True, "count": len(rows)})
            for row in rows:
                h = row["info_hash"].lower()
                old = merged.get(h)
                if old is None or int(row.get("seeders") or 0) > int(old.get("seeders") or 0):
                    merged[h] = row
        except Exception as e:
            source_stats.append({"name": s, "ok": False, "count": 0, "error": str(e)[:160]})
            errors.append("%s: %s" % (s, str(e)[:160]))
    for fut in pending:
        s = futs[fut]
        source_stats.append({"name": s, "ok": False, "count": 0, "error": "timeout"})
        errors.append("%s: timeout" % s)
    pool.shutdown(wait=False, cancel_futures=True)

    min_mb = _min_size_mb()
    min_bytes = min_mb * 1024 * 1024
    for _it in merged.values():
        classify_item(_it, min_bytes)
    # D-19：疑似非视频/过小结果排到后面（标灰），但保留以便用户二次确认
    items = sorted(
        merged.values(),
        key=lambda x: (bool(x.get("suspicious")), -int(x.get("seeders") or 0),
                       -int(x.get("size_bytes") or 0)),
    )[:limit]
    # F-P2-13：部分源失败或结果为空时，不写缓存（避免把失败态冻结 300s），并标 partial。
    partial = bool(errors) or not items
    out = {"ok": True, "query": q, "season": season, "count": len(items), "items": items,
           "min_size_mb": min_mb, "partial": partial,
           "sources": source_stats, "errors": errors, "cached": False}
    if not partial:
        _CACHE[key] = (time.time(), out)
    return out

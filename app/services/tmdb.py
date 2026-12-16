"""TMDB lookup: search titles and fetch full TV/movie details."""
import datetime
import json
import os
import re
import time
import threading
import requests

from core import config, log
from core.state import DATA_DIR
from core.cache import LRUDict

_SEARCH = LRUDict(512)   # R-15 有界化
_DETAIL = LRUDict(1024)  # R-15 有界化
_POSTER = LRUDict(2048)  # 海报地址独立缓存：订阅页批量拉取不再逐卡打 TMDB
_AIR = LRUDict(1024)     # R-15 有界化
_EPISODES = LRUDict(512)  # v2.47.0：分集播出日期缓存（追更日历/开播调度）
_EP_TTL = 6 * 3600
_RELEASE = LRUDict(512)  # v2.50.0：电影发行日期缓存（上映窗口守卫）
_RELEASE_TTL = 12 * 3600
_RELEASE_SCHEMA = 1
_RELEASE_REGIONS = ("CN", "HK", "TW", "US")
_RELEASE_TYPE_KIND = {1: "premiere", 2: "theatrical", 3: "theatrical",
                      4: "digital", 5: "physical", 6: "tv"}
_DISCOVER = LRUDict(256)  # M-21：榜单短 TTL 缓存
_DISCOVER_TTL = 300
_DISCOVER_KINDS = {"trending": "/trending/tv/week",
                   "on_the_air": "/tv/on_the_air",
                   "popular": "/tv/popular"}
_TTL = 12 * 3600
# 缓存结构版本：季集数裁剪（已播口径）等逻辑变更时递增，令磁盘/内存旧缓存自动失效。
_SCHEMA = 2

# 磁盘缓存：TMDB 拉取成功即落盘；拉取失败（限流/网络）时沿用上次成功结果。
_CACHE_FILE = os.path.join(DATA_DIR, "tmdb_detail_cache.json")
_DISK = None
_DLK = threading.Lock()


def _disk_load():
    global _DISK
    if _DISK is not None:
        return _DISK
    try:
        with open(_CACHE_FILE, "r", encoding="utf-8") as f:
            _DISK = json.load(f) or {}
    except Exception:
        _DISK = {}
    return _DISK


def _disk_entry(ck):
    return _disk_load().get("|".join(map(str, ck))) or None


def _disk_val(entry):
    if not entry:
        return None
    if isinstance(entry, dict) and "v" in entry:
        return entry.get("v")
    return entry


def _disk_fresh(ck, now):
    entry = _disk_entry(ck)
    if not entry:
        return None
    ts = entry.get("_ts") if isinstance(entry, dict) else None
    if ts and now - float(ts) < _TTL:
        return _disk_val(entry)
    return None


def _disk_bound(d, maxn):
    """按条目 `_ts` 淘汰最旧，把磁盘缓存条目数压到 maxn 以内（maxn<=0 视为不限制）。"""
    try:
        if not maxn or maxn <= 0 or len(d) <= maxn:
            return
        items = []
        for k, ent in d.items():
            ts = ent.get("_ts") if isinstance(ent, dict) else None
            try:
                ts = float(ts or 0)
            except Exception:
                ts = 0.0
            items.append((ts, k))
        items.sort(key=lambda x: x[0])
        for _ts, k in items[:len(d) - maxn]:
            d.pop(k, None)
    except Exception:
        pass


def _disk_put(ck, out):
    # 载入→改键→落盘全过程持锁：并发预取各自 _disk_load 会拿到独立快照，
    # 若在锁外改键再落盘，后写者会覆盖前者刚写入的键（丢键→缓存击穿）。
    with _DLK:
        d = _disk_load()
        d["|".join(map(str, ck))] = {"_ts": time.time(), "v": out}
        try:
            _max = int(config.g("TMDB_DISK_MAX", "2000") or 2000)
        except Exception:
            _max = 2000
        _disk_bound(d, _max)
        try:
            os.makedirs(os.path.dirname(_CACHE_FILE), exist_ok=True)
            tmp = _CACHE_FILE + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(d, f, ensure_ascii=False)
            os.replace(tmp, _CACHE_FILE)
        except Exception as e:
            log.err("tmdb.disk_put", e, str(ck))

# 标题 → TMDB id 覆盖表：TMDB 中文搜索会把同名/近名的其它剧排在前面，
# 对已确认的剧锁定条目，避免订阅完成度按错误的剧计算。
_ID_OVERRIDES = {
    "校园之外": 273240,      # TMDB zh-CN 名「校外」/ Off Campus (2026)
    "你的好邻居蜘蛛侠": 138503,    # Your Friendly Neighborhood Spider-Man (2025)
    "你的友好邻居蜘蛛侠": 138503,
    # 成何体统有三个同名条目：2024 动画版(256783)/2025 短剧(291021)/2026 真人版(280632)。
    # 库里放的是动画版（国漫），锁到动画条目，否则口径会按真人版 32 集算、季集错位。
    "成何体统": 256783,
}
_ID_CFG = {"raw": None, "map": {}}

# 季结构覆盖：个别剧 TMDB 季数据畸形（把两季合并成一季，或把续季塞进 season 0
# specials），会导致订阅永远显示「缺集」。这里显式声明真实季集数：
#   "标题": [[季号, 集数, 首播日期], ...]
_SEASON_OVERRIDES = {
    "地狱乐": [[1, 13, "2023-04-01"], [2, 12, "2026-01-11"]],   # 地獄楽：S1 13集 + S2 12集
    "地獄楽": [[1, 13, "2023-04-01"], [2, 12, "2026-01-11"]],
    "hell's paradise": [[1, 13, "2023-04-01"], [2, 12, "2026-01-11"]],
    # 憧憬成为魔法少女：TMDB S2 目前只是空占位季（1 个 "Episode 1"，air_date 为空）；
    # 官方已于 2026-11-14 宣布 S2 定档 2027 年，尚未播出，故此处只声明 S1 13 集。
    # S2 真正开播后 TMDB 会带上 air_date，_override_stale() 会自动作废本表回调真实季数据。
    "憧憬成为魔法少女": [[1, 13, "2024-01-03"]],
    "魔法少女にあこがれて": [[1, 13, "2024-01-03"]],
}
_SEASON_CFG = {"raw": None, "map": {}}
_IMG = "https://image.tmdb.org/t/p/w500"
_BACK = "https://image.tmdb.org/t/p/w780"

_STATUS_CN = {
    "Returning Series": "连载中",
    "Ended": "已完结",
    "Canceled": "已取消",
    "In Production": "制作中",
    "Planned": "计划中",
    "Pilot": "试播",
    "Released": "已上映",
}


def _key():
    return config.g("TMDB_API_KEY", "").strip()


def _base():
    return (config.g("TMDB_API_BASE", "https://api.themoviedb.org/3") or "").rstrip("/")


def _kind(media_type):
    return "movie" if str(media_type or "").lower() == "movie" else "tv"


def _override_map():
    """内置覆盖表 + 配置 TMDB_ID_OVERRIDES（JSON: {"标题": tmdb_id}）。"""
    raw = str(config.g("TMDB_ID_OVERRIDES", "") or "")
    if _ID_CFG["raw"] == raw:
        return _ID_CFG["map"]
    m = dict(_ID_OVERRIDES)
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                for k, v in data.items():
                    try:
                        m[str(k).strip()] = int(v)
                    except Exception:
                        pass
        except Exception:
            pass
    _ID_CFG["raw"] = raw
    _ID_CFG["map"] = m
    return m


def _override_id(title):
    """返回标题对应的强制 TMDB id，没有则 0。"""
    t = _norm(title)
    if not t:
        return 0
    for k, v in _override_map().items():
        if _norm(k) == t:
            try:
                return int(v)
            except Exception:
                return 0
    return 0


def _norm(s):
    return re.sub(r"\s+", "", str(s or "")).casefold()


def _season_override_map():
    """内置季覆盖表 + 配置 TMDB_SEASON_OVERRIDES（JSON: {"标题": [[季,集数,首播日], ...]}）。"""
    raw = str(config.g("TMDB_SEASON_OVERRIDES", "") or "")
    if _SEASON_CFG["raw"] == raw:
        return _SEASON_CFG["map"]
    m = dict(_SEASON_OVERRIDES)
    if raw:
        try:
            data = json.loads(raw)
            if isinstance(data, dict):
                for k, v in data.items():
                    try:
                        rows = []
                        for it in (v or []):
                            if isinstance(it, (list, tuple)) and len(it) >= 2:
                                rows.append([int(it[0]), int(it[1]),
                                             str(it[2]) if len(it) > 2 else ""])
                        if rows:
                            m[str(k).strip()] = rows
                    except Exception:
                        pass
        except Exception:
            pass
    _SEASON_CFG["raw"] = raw
    _SEASON_CFG["map"] = m
    return m


def _season_override(title):
    """返回标题对应的季结构覆盖（列表 of dict），没有则 None。"""
    t = _norm(title)
    if not t:
        return None
    for k, rows in _season_override_map().items():
        if _norm(k) != t:
            continue
        out = []
        for row in rows or []:
            try:
                sn, cnt = int(row[0]), int(row[1])
            except Exception:
                continue
            ad = str(row[2]) if len(row) > 2 else ""
            out.append({
                "season_number": sn,
                "name": "第 %d 季" % sn,
                "episode_count": cnt,
                "air_date": ad,
                "overview": "",
                "poster": "",
                "vote_average": 0.0,
            })
        if out:
            return out
    return None


def _override_stale(rows, seasons):
    """覆盖表是否已过期：TMDB 出现了覆盖表里没有、但已经定档的新季。

    覆盖表是为「TMDB 季数据畸形」写死的快照。一旦该剧真的播了新一季
    （TMDB 里新季 air_date 非空），快照就成了漏季的来源——例如
    《憧憬成为魔法少女》S2 2027 年开播后，写死只有 S1 的覆盖会让订阅永远看不到 S2。
    这里发现新季就整体退让，交给正常的 _cap_unaired 流程。
    """
    if not rows or not seasons:
        return False
    known = set()
    for r in rows:
        try:
            known.add(int(r.get("season_number") or 0))
        except Exception:
            pass
    for s in seasons:
        try:
            sn = int(s.get("season_number") or 0)
        except Exception:
            continue
        if sn <= 0 or sn in known:
            continue
        if (s.get("air_date") or "").strip() and int(s.get("episode_count") or 0) > 0:
            return True
    return False


_TRIES = 3          # 出站 HTTPS 间歇 SSL_ERROR_SYSCALL，单次失败不能毒化缓存
_BACKOFF = (0.4, 0.8)
# D3-P2：负缓存 —— 某条请求连续失败后，短时间内不再重复打 TMDB（旧实现每次调用都
# 3 次重试 + 退避，TMDB 宕机/网络断时订阅列表刷新会被拖成 O(条目数 × 3 次超时)）。
# 只缓存「明确失败」，查询成功不会被它影响；TTL 短（默认 60s），恢复后很快自愈。
_NEG = {}
_NEG_LK = threading.Lock()
def _neg_ttl():
    try:
        return float(config.g("TMDB_NEG_TTL", "60") or 60)
    except Exception:
        return 60.0


def _get(path, params):
    """GET 一个 TMDB 接口；最多 3 次尝试。

    只有 HTTP 200 且 JSON 解析出 dict 才算成功；所有尝试都失败返回 ``None``
    （调用方据此区分「查询失败」与「查询成功但无结果」，失败不得写缓存）。
    """
    _negk = "%s|%s" % (path, json.dumps(params, sort_keys=True, ensure_ascii=False))
    _ttl = _neg_ttl()
    if _ttl > 0:
        with _NEG_LK:
            _e = _NEG.get(_negk)
            if _e and time.time() - _e < _ttl:
                return None
    last = ""
    # D3-P2：api_key 若放在 query 里，会整条出现在 access log / 反代日志 / 异常栈里，
    # 等于把凭据写进多处日志。TMDB v3 支持 Authorization: Bearer <v4token>，但用户
    # 配的是 v3 key，所以这里优先用请求头 X-Api-Key 之外的方式：v3 key 无法走 Bearer，
    # 只能继续 query。折中：仅当显式配置 TMDB_USE_HEADER=1 时改用 header（v4 token）。
    if str(config.g("TMDB_USE_HEADER", "") or "").strip() in ("1", "true", "yes"):
        _creq = dict(params={"language": "zh-CN", **params},
                     headers={"Authorization": "Bearer " + _key(),
                              "Accept": "application/json"})
    else:
        _creq = dict(params={"api_key": _key(), "language": "zh-CN", **params})
    for attempt in range(_TRIES):
        try:
            r = requests.get(_base() + path, timeout=8, **_creq)
            if r.status_code == 200:
                try:
                    data = r.json()
                except Exception as exc:
                    last = "json: %s" % exc
                else:
                    if isinstance(data, dict):
                        return data
                    last = "json: not a dict (%s)" % type(data).__name__
            else:
                last = "http %s" % r.status_code
        except Exception as exc:
            last = "%s: %s" % (type(exc).__name__, exc)
        if attempt < _TRIES - 1:
            time.sleep(_BACKOFF[attempt])
    # 只记一次（不是每次尝试都刷屏）
    try:
        log.warn("tmdb", "GET %s failed after %d tries: %s" % (path, _TRIES, last))
    except Exception:
        pass
    if _ttl > 0:
        with _NEG_LK:
            _NEG[_negk] = time.time()
            if len(_NEG) > 4000:  # 防止长时间运行无限增长
                _cut = sorted(_NEG.values())[len(_NEG) - 2000]
                for _k in [k for k, v in _NEG.items() if v <= _cut]:
                    _NEG.pop(_k, None)
    return None


def _search_item(title, media_type="tv", tmdb_id=0):
    """Return the best matching TMDB search row, cached for 12h.

    When tmdb_id is given (user picked a specific TMDB entry on the search
    page), skip title search and bind directly to that id.
    """
    title = (title or "").strip()
    if not _key():
        return {}
    kind = _kind(media_type)
    if tmdb_id:
        return {"id": int(tmdb_id)}
    if not title:
        return {}
    ck = (kind, title)
    now = time.time()
    hit = _SEARCH.get(ck)
    if hit and now - hit[1] < _TTL:
        return hit[0]
    data = _get("/search/" + kind, {"query": title, "include_adult": "false"})
    if data is None:
        return None   # 查询失败：不写 _SEARCH，避免一次 SSL 抖动毒化 12h
    results = data.get("results") or []
    chosen = {}
    for item in results[:10]:
        names = {_norm(item.get("name")), _norm(item.get("title")),
                 _norm(item.get("original_name")), _norm(item.get("original_title"))}
        if _norm(title) in names:
            chosen = item
            break
    if not chosen and results:
        chosen = results[0]
    _SEARCH[ck] = (chosen, now)
    return chosen


def search_candidates(title, limit=12):
    """Return a list of TMDB candidate rows for a free-text query.

    Used by the resource-search page so the user can pick the exact show/movie
    before any 123 search or subscription is created. Cached for 12h.
    Each row: {id, media_type, title, original_title, year, poster, overview,
    vote_average}. Locked overrides (_ID_OVERRIDES) are floated to the top.
    """
    title = (title or "").strip()
    if not title or not _key():
        return []
    ck = ("multi", title)
    now = time.time()
    hit = _SEARCH.get(ck)
    if hit and now - hit[1] < _TTL:
        return hit[0]
    data = _get("/search/multi", {"query": title, "include_adult": "false"})
    if data is None:
        return []     # 查询失败：不写 _SEARCH
    rows = []
    for item in (data.get("results") or []):
        mt = item.get("media_type")
        if mt not in ("tv", "movie"):
            continue
        date = item.get("first_air_date") or item.get("release_date") or ""
        rows.append({
            "id": item.get("id"),
            "media_type": mt,
            "title": item.get("name") or item.get("title") or "",
            "original_title": item.get("original_name") or item.get("original_title") or "",
            "year": date[:4] if date else "",
            "first_air_date": date,
            "poster": (_IMG + item["poster_path"]) if item.get("poster_path") else "",
            "overview": item.get("overview") or "",
            "vote_average": round(float(item.get("vote_average") or 0), 1),
        })
    # 锁定条目置顶：同名/近名时把已确认的 id 排到最前
    ov = _override_id(title)
    if ov:
        rows.sort(key=lambda r: 0 if r.get("id") == ov else 1)
    rows = rows[:limit]
    _SEARCH[ck] = (rows, now)
    return rows


def poster_url(title, media_type="tv", tmdb_id=0):
    """Return a direct TMDB image URL, or '' when unavailable. Cached for 12h.

    订阅页会一次为几十到几百个订阅取海报；旧实现每条都打一次 TMDB 详情，
    冷启动要十几秒。这里按 (标题, 类型, tmdb_id) 做内存 + 磁盘缓存，并复用
    details() 已取到的海报。失败结果不落 12h 缓存，靠 _get 的短负缓存重试。
    """
    title = (title or "").strip()
    tmdb_id = int(tmdb_id or 0)
    kind = _kind(media_type)
    ck = ("poster", kind, title, tmdb_id)
    now = time.time()
    hit = _POSTER.get(ck)
    if hit and now - hit[1] < _TTL:
        return hit[0]
    fresh = _disk_fresh(ck, now)
    if fresh is not None:
        _POSTER[ck] = (fresh, now)
        return fresh
    # 详情缓存通常已由订阅 meta 预取；有海报就直接复用，省一次 TMDB 请求。
    dck = (kind, title, tmdb_id, _SCHEMA)
    dh = _DETAIL.get(dck)
    if dh and now - dh[1] < _TTL:
        p = str((dh[0] or {}).get("poster") or "")
        if p:
            _POSTER[ck] = (p, now)
            return p
    df = _disk_fresh(dck, now)
    if df:
        p = str((df or {}).get("poster") or "")
        if p:
            _POSTER[ck] = (p, now)
            return p
    url = ""
    failed = False
    ov = tmdb_id or _override_id(title)
    if ov:
        data = _get("/%s/%s" % (kind, ov), {})
        if data is None:
            failed = True
        else:
            p = ((data.get("poster_path") or "")).strip()
            if p:
                url = _IMG + p
    if not url:
        item = _search_item(title, media_type, tmdb_id)
        if item is None:
            failed = True
        else:
            p = (item.get("poster_path") or "").strip()
            if p:
                url = _IMG + p
    if not failed:
        _POSTER[ck] = (url, now)
        _disk_put(ck, url)
    return url


def _season_rows(data):
    rows = []
    for s in (data.get("seasons") or []):
        try:
            sn = int(s.get("season_number") or 0)
        except Exception:
            continue
        if sn <= 0:
            continue
        rows.append({
            "season_number": sn,
            "name": s.get("name") or ("第 %d 季" % sn),
            "episode_count": int(s.get("episode_count") or 0),
            "air_date": s.get("air_date") or "",
            "overview": s.get("overview") or "",
            "poster": (_IMG + s["poster_path"]) if s.get("poster_path") else "",
            "vote_average": round(float(s.get("vote_average") or 0), 1),
        })
    rows.sort(key=lambda x: x["season_number"])
    return rows


def _max_hole():
    """应集数允许超出「已播计数」的编号空洞上限（SUBHUB_TMDB_MAX_HOLE，默认 3）。

    空洞超过该阈值说明不是同一套编号（高编号特番 / 分季连续编号），此时退回「已播计数」，
    避免把 E100 这种特番当成应集数上界。
    """
    try:
        return max(0, int(float(str(config.g("SUBHUB_TMDB_MAX_HOLE", 3) or 3))))
    except Exception:
        return 3


def _episode_rows(data):
    """把 TMDB /tv/{id}/season/{n} 的 episodes 规范为 [{episode_number,name,air_date}]。"""
    eps = []
    for e in (data or {}).get("episodes") or []:
        try:
            en = int(e.get("episode_number") or 0)
        except Exception:
            en = 0
        if en <= 0:
            continue
        eps.append({
            "episode_number": en,
            "name": str(e.get("name") or ""),
            "air_date": str(e.get("air_date") or "").strip()[:10],
        })
    eps.sort(key=lambda x: x["episode_number"])
    return eps


def season_episodes(tv_id, season_number):
    """一季的分集播出日期（含未播集），失败返回 None；缓存 6h。

    供追更日历/开播感知调度使用；_aired_count 拉到的同季明细也会写入此缓存。
    """
    try:
        tv_id = int(tv_id)
        season_number = int(season_number)
    except Exception:
        return None
    if tv_id <= 0 or season_number <= 0:
        return None
    ck = (tv_id, season_number)
    now = time.time()
    hit = _EPISODES.get(ck)
    if hit and now - hit[1] < _EP_TTL:
        return hit[0]
    try:
        data = _get("/tv/%s/season/%s" % (tv_id, season_number), {})
    except Exception:
        data = None
    if data is None:
        return None
    eps = _episode_rows(data)
    _EPISODES[ck] = (eps, now)
    return eps


def _aired_count(tv_id, season_number, today):
    """该季已播集数（按逐集 air_date 统计）；取不到明细时返回 None。

    TMDB 的 season.episode_count 会把「尚未播出的续集占位」也算进去，
    连播剧（如《沧元图》S1 共 121 集、末 16 集排在 2026-12 起）会因此永远显示缺集。
    """
    try:
        ck = (int(tv_id), int(season_number), today)
    except Exception:
        return None
    hit = _AIR.get(ck)
    if hit and time.time() - hit[1] < _TTL:
        return hit[0]
    try:
        data = _get("/tv/%s/season/%s" % (tv_id, season_number), {})
    except Exception:
        data = None
    if data is None:
        return None   # 查询失败：不写 _AIR（空结果才缓存 None）
    try:
        _EPISODES[(int(tv_id), int(season_number))] = (_episode_rows(data), time.time())
    except Exception:
        pass
    eps = data.get("episodes") or []
    if not eps:
        _AIR[ck] = (None, time.time())
        return None
    aired_nums = set()
    unaired_nums = set()
    for e in eps:
        try:
            _en = int(e.get("episode_number") or 0)
        except Exception:
            _en = 0
        if _en <= 0:
            continue
        ad = str(e.get("air_date") or "").strip()[:10]
        # 空 air_date / 未来 air_date 多为 TMDB 尚未定档的占位集（如新一季批量入库但未排期），
        # 不计入已播；只有明确带播出日期且不晚于今天才算已播。
        if ad and ad <= today:
            aired_nums.add(_en)
        else:
            unaired_nums.add(_en)
    aired = len(aired_nums)
    # R4-A P1-5 与 F-P2-10 的口径合并（两条修复目标曾互斥）：
    #   · F-P2-10：季内有编号空洞（E06 整集缺失、E01-05+E07-E12 已播）时，用「已播计数」会把
    #     应集数算成 11 → E12 被误判「多集」；上界要取已播集的最大集号（12）。
    #   · A-P1-5：空洞处若是**未排期占位集**（有 episode_number、无/未来 air_date），上界必须
    #     收缩到该占位集之前（E01-05 已播 + E06-E09 占位 + E10 已播 → 应集数 5），
    #     否则订阅补全会去下载未播的 E06-E09。
    #   · 高编号特番 / 分季连续编号（E01-E12 + E100）会让最大集号严重高估，
    #     此时空洞数远超阈值，退回「已播计数」。
    upper = max(aired_nums) if aired_nums else 0
    if unaired_nums:
        _first_unaired = min(unaired_nums)
        if _first_unaired <= upper:
            upper = _first_unaired - 1
    _val = upper
    if _val - aired > _max_hole():
        _val = aired
    if _val <= 0:
        _val = aired
    _AIR[ck] = (_val, time.time())
    return _val


def _cap_unaired(seasons, tv_id, today, status=""):
    """把每季的应集数裁到「已播集数」，未播占位集不计入缺集。

    性能优化：只有「正在更新的最新一季」才需要逐集拉 /tv/{id}/season/{n} 明细；
    完结剧集、以及所有非最新一季都早已播完，直接用 episode_count 即可。
    这样可省掉大量 TMDB 请求（长篇剧如航海王 23 季、银魂 11 季，冷启动从数百次
    请求降到每部剧仅 1 次），显著加快订阅列表/预演的首次加载。
    """
    if not seasons or not tv_id:
        return seasons
    ended = str(status or "").lower() in ("ended", "canceled", "cancelled")
    try:
        last_sn = max(int(s.get("season_number") or 0) for s in seasons)
    except Exception:
        last_sn = None
    out = []
    for s in seasons:
        s = dict(s)
        total = int(s.get("episode_count") or 0)
        if total > 0:
            sn = int(s.get("season_number") or 0)
            s["_season_total"] = total
            # 已完结剧组，或非最新一季：视为整季播完，跳过逐集明细请求。
            if ended or (last_sn is not None and sn != last_sn):
                s["_unaired"] = 0
            else:
                try:
                    aired = _aired_count(tv_id, sn, today)
                except Exception:
                    aired = None
                if aired is not None:
                    s["_unaired"] = max(0, total - aired)
                    if aired < total:
                        # 以「已播集数」为应集数；含 0 的情况（整季尚未开播或全部为
                        # 未定档占位集）也按 0 计，避免把占位集算成永久缺集。
                        s["episode_count"] = max(0, aired)
        out.append(s)
    return out


def details(title, media_type="tv", tmdb_id=0):
    """Fetch full TMDB detail (title, overview, seasons, episodes, genres, rating).

    Returns {} when TMDB is not configured or lookup fails. Cached for 12h.
    """
    title = (title or "").strip()
    tmdb_id = int(tmdb_id or 0)
    if not _key() or (not title and not tmdb_id):
        return {}
    kind = _kind(media_type)
    ck = (kind, title, tmdb_id, _SCHEMA)
    now = time.time()
    hit = _DETAIL.get(ck)
    if hit and now - hit[1] < _TTL:
        return hit[0]
    fresh = _disk_fresh(ck, now)
    if fresh:
        _DETAIL[ck] = (fresh, now)
        return fresh
    item = _search_item(title, media_type, tmdb_id)
    if item is None:
        # 搜索这一步就失败了（TMDB 不可达）：先回落磁盘缓存，无缓存返回 {} 且不写 _DETAIL
        cached = _disk_val(_disk_entry(ck))
        if cached:
            _DETAIL[ck] = (cached, now - _TTL + 600)
            return cached
        return {}
    ov = tmdb_id or _override_id(title)
    if ov:
        item = dict(item)
        item["id"] = ov
    if not item.get("id"):
        cached = _disk_val(_disk_entry(ck))
        if cached:
            _DETAIL[ck] = (cached, now - _TTL + 600)
            return cached
        return {}
    data = _get("/%s/%s" % (kind, item["id"]), {})
    if data is None:
        # 详情请求失败：同样只回落磁盘缓存，不把空结果写进 _DETAIL
        cached = _disk_val(_disk_entry(ck))
        if cached:
            _DETAIL[ck] = (cached, now - _TTL + 600)
            return cached
        return {}
    status = data.get("status") or ""
    seasons = _season_rows(data) if kind == "tv" else []
    if kind == "tv":
        _so = _season_override(title)
        if _so and _override_stale(_so, seasons):
            # TMDB 已出现覆盖表里没有的定档新季 → 快照过期，退让给真实季数据
            try:
                log.info("tmdb", "season override stale, ignored: %s" % title)
            except Exception:
                pass
            _so = None
        if _so:
            # 覆盖季结构：保留原海报（同名季），其余用声明值
            _by_num = {s.get("season_number"): s for s in seasons}
            for s in _so:
                _old = _by_num.get(s["season_number"]) or {}
                s["poster"] = _old.get("poster") or ""
                s["vote_average"] = _old.get("vote_average") or 0.0
                s["overview"] = _old.get("overview") or ""
            seasons = _so
        else:
            # 连播剧：TMDB 季集数含尚未播出的占位集，按逐集 air_date 裁到已播集数
            seasons = _cap_unaired(seasons, item.get("id"), time.strftime("%Y-%m-%d"), status)
    total_eps = sum(s["episode_count"] for s in seasons)
    if not total_eps:
        total_eps = int(data.get("number_of_episodes") or 0)
    date = (data.get("first_air_date") or data.get("release_date") or item.get("first_air_date")
            or item.get("release_date") or "")
    status = data.get("status") or ""
    out = {
        "id": data.get("id") or item.get("id"),
        "media_type": kind,
        "title": data.get("name") or data.get("title") or item.get("name") or item.get("title") or title,
        "original_title": data.get("original_name") or data.get("original_title")
                          or item.get("original_name") or item.get("original_title") or "",
        "overview": data.get("overview") or "",
        "year": date[:4] if date else "",
        "first_air_date": date,
        "status": status,
        "status_cn": _STATUS_CN.get(status, status),
        "vote_average": round(float(data.get("vote_average") or 0), 1),
        "vote_count": int(data.get("vote_count") or 0),
        "genres": [g.get("name") for g in (data.get("genres") or []) if g.get("name")],
        "networks": [n.get("name") for n in (data.get("networks") or []) if n.get("name")],
        "origin_country": data.get("origin_country") or [],
        "original_language": data.get("original_language") or "",
        "number_of_seasons": len(seasons) if seasons else int(data.get("number_of_seasons") or 0),
        "number_of_episodes": total_eps,
        "poster": (_IMG + data["poster_path"]) if data.get("poster_path") else (
            (_IMG + item["poster_path"]) if item.get("poster_path") else ""),
        "backdrop": (_BACK + data["backdrop_path"]) if data.get("backdrop_path") else "",
        "seasons": seasons,
    }
    _DETAIL[ck] = (out, now)
    _disk_put(ck, out)
    return out


def _release_dates_map(data, regions=None):
    """把 /movie/{id}/release_dates 响应整理为 {地区: {类型: 最早日期}}。

    仅保留关注地区（默认 CN/HK/TW/US），类型合并为 premiere / theatrical /
    digital / physical / tv；日期只认合法的 YYYY-MM-DD。
    """
    want = set(regions or _RELEASE_REGIONS)
    out = {}
    for block in (data or {}).get("results") or []:
        if not isinstance(block, dict):
            continue
        cc = str(block.get("iso_3166_1") or "").strip().upper()
        if not cc or cc not in want:
            continue
        row = out.setdefault(cc, {})
        for rd in block.get("release_dates") or []:
            if not isinstance(rd, dict):
                continue
            date = str(rd.get("release_date") or "").strip()[:10]
            if len(date) != 10:
                continue
            try:
                datetime.date.fromisoformat(date)
            except Exception:
                continue
            try:
                rtype = int(rd.get("type") or 0)
            except Exception:
                rtype = 0
            kind = _RELEASE_TYPE_KIND.get(rtype)
            if not kind:
                continue
            cur = row.get(kind)
            if not cur or date < cur:
                row[kind] = date
    return out


def _pick_movie_release(by_region, regions=None):
    """按地区优先级挑选电影可观看发行日期。

    优先取 CN/HK/TW/US 中最早的数字/实体/电视发行（同日按区域顺序），
    全无时回退最早的院线/首映日期；同时给出各类别的最早日期用于展示。
    """
    order = [str(r or "").strip().upper() for r in (regions or _RELEASE_REGIONS)
             if str(r or "").strip()] or list(_RELEASE_REGIONS)
    prio = {"digital": 0, "physical": 1, "tv": 2, "theatrical": 3, "premiere": 4}
    best = None
    for kind in ("digital", "physical", "tv"):
        for ri, cc in enumerate(order):
            date = (by_region.get(cc) or {}).get(kind)
            if not date:
                continue
            cand = (date, prio[kind], ri, cc, kind)
            if best is None or cand < best:
                best = cand
    if best is None:
        for kind in ("theatrical", "premiere"):
            for ri, cc in enumerate(order):
                date = (by_region.get(cc) or {}).get(kind)
                if not date:
                    continue
                cand = (date, prio[kind], ri, cc, kind)
                if best is None or cand < best:
                    best = cand
    picks = {"digital_date": "", "physical_date": "", "theatrical_date": ""}
    for kind, key in (("digital", "digital_date"), ("physical", "physical_date"),
                      ("theatrical", "theatrical_date")):
        vals = []
        for ri, cc in enumerate(order):
            date = (by_region.get(cc) or {}).get(kind)
            if date:
                vals.append((date, ri))
        if vals:
            vals.sort()
            picks[key] = vals[0][0]
    return {
        "date": best[0] if best else "",
        "kind": best[4] if best else "",
        "region": best[3] if best else "",
        **picks,
    }


def movie_release(title, tmdb_id=0, regions=None, now=None):
    """获取电影发行日期并选出可观看发行日（v2.50.0 电影上映窗口守卫）。

    返回 dict（永不抛异常）：
      ok / error / tmdb_id / title / date / kind / region /
      digital_date / physical_date / theatrical_date / regions / fetched_ts
    未配置 TMDB 或条目无法解析时 ok=False；接口成功但无日期时 ok=True 且 date=""。
    12h 内存+磁盘缓存；请求失败时回落上次成功缓存。
    """
    title = (title or "").strip()
    try:
        tmdb_id = int(tmdb_id or 0)
    except Exception:
        tmdb_id = 0
    now = time.time() if now is None else float(now)
    base = {
        "ok": False, "error": "", "tmdb_id": tmdb_id, "title": title,
        "date": "", "kind": "", "region": "",
        "digital_date": "", "physical_date": "", "theatrical_date": "",
        "regions": {}, "fetched_ts": int(now),
    }
    if not _key() or (not title and not tmdb_id):
        out = dict(base)
        out["error"] = "TMDB 未配置"
        return out
    regs = tuple(str(r or "").strip().upper() for r in (regions or _RELEASE_REGIONS)
                 if str(r or "").strip()) or _RELEASE_REGIONS
    ck = ("movie_release", title, tmdb_id, ".".join(regs), _RELEASE_SCHEMA)
    hit = _RELEASE.get(ck)
    if hit and now - hit[1] < _RELEASE_TTL:
        return dict(hit[0])
    fresh = _disk_fresh(ck, now)
    if isinstance(fresh, dict):
        _RELEASE[ck] = (fresh, now)
        return dict(fresh)
    item = None
    try:
        item = _search_item(title, "movie", tmdb_id)
    except Exception:
        item = None
    if item is None:
        cached = _disk_val(_disk_entry(ck))
        if isinstance(cached, dict):
            _RELEASE[ck] = (cached, now - _TTL + 600)
            return dict(cached)
        out = dict(base)
        out["error"] = "TMDB 未匹配"
        return out
    mid = tmdb_id or _override_id(title) or item.get("id")
    if not mid:
        cached = _disk_val(_disk_entry(ck))
        if isinstance(cached, dict):
            _RELEASE[ck] = (cached, now - _TTL + 600)
            return dict(cached)
        out = dict(base)
        out["error"] = "TMDB 条目缺少 id"
        return out
    data = _get("/movie/%s/release_dates" % mid, {})
    if data is None:
        cached = _disk_val(_disk_entry(ck))
        if isinstance(cached, dict):
            _RELEASE[ck] = (cached, now - _TTL + 600)
            return dict(cached)
        out = dict(base)
        out["error"] = "TMDB 发行日期获取失败"
        return out
    by_region = _release_dates_map(data, regs)
    picked = _pick_movie_release(by_region, regs)
    out = dict(base)
    out.update({
        "ok": True, "error": "", "tmdb_id": int(mid), "title": title,
        "regions": by_region, "fetched_ts": int(now),
    })
    out.update(picked)
    _RELEASE[ck] = (out, now)
    _disk_put(ck, out)
    return dict(out)


def _poster_url(path):
    return ("https://image.tmdb.org/t/p/w300" + path) if path else ""


def discover(kind="trending", page=1, media="all"):
    """TMDB 榜单（trending / on_the_air / popular），供「发现」页无限滚动。

    M-21：短 TTL 缓存（kind+page，默认 300s），翻页/回退时不反复打 TMDB；
    非法 kind 明确抛 ValueError，供 api 层识别（api 已先行归一化，正常不会触发）。
    """
    kind = str(kind or "trending").strip().lower()
    if kind not in _DISCOVER_KINDS:
        raise ValueError("invalid discover kind: %r（期望 trending/on_the_air/popular）" % kind)
    media = str(media or "all").strip().lower()
    if media not in ("all", "movie", "tv"):
        media = "all"
    _PATHS = {
        ("trending", "all"): "/trending/all/week",
        ("trending", "movie"): "/trending/movie/week",
        ("trending", "tv"): "/trending/tv/week",
        ("popular", "all"): "/trending/all/day",
        ("popular", "movie"): "/movie/popular",
        ("popular", "tv"): "/tv/popular",
        ("on_the_air", "all"): "/tv/on_the_air",
        ("on_the_air", "tv"): "/tv/on_the_air",
        ("on_the_air", "movie"): "/movie/now_playing",
    }
    path = _PATHS.get((kind, media), _DISCOVER_KINDS[kind])
    try:
        page = max(1, int(page or 1))
    except Exception:
        page = 1
    if not _key():
        return {"results": [], "page": page, "total_pages": 0, "note": "TMDB_API_KEY 未配置"}
    ck = (kind, media, page)
    now = time.time()
    hit = _DISCOVER.get(ck)
    if hit and now - hit[1] < _DISCOVER_TTL:
        return hit[0]
    data = _get(path, {"page": page})
    if data is None:
        # TMDB 不可达：返回显式错误且不写 _DISCOVER（否则空榜单会被缓存 300s）
        return {"results": [], "page": page, "total_pages": 0, "error": "tmdb unavailable"}
    out = []
    for it in (data.get("results") or [])[:20]:
        name = it.get("name") or it.get("title") or it.get("original_name") or ""
        mt = it.get("media_type") or ("movie" if (it.get("title") and not it.get("name")) else "tv")
        out.append({
            "id": it.get("id"),
            "title": name,
            "original_title": it.get("original_name") or it.get("original_title") or "",
            "media_type": mt,
            "year": (it.get("first_air_date") or it.get("release_date") or "")[:4],
            "vote_average": it.get("vote_average"),
            "overview": it.get("overview") or "",
            "poster": _poster_url(it.get("poster_path")),
            "backdrop": ("https://image.tmdb.org/t/p/w1280" + it["backdrop_path"]) if it.get("backdrop_path") else "",
        })
    result = {"results": out, "page": int(data.get("page") or page),
              "total_pages": int(data.get("total_pages") or 0)}
    _DISCOVER[ck] = (result, now)
    return result


# ── 分类自动判断（供手动 123 分享 / 搜索转存默认分类）──────────────────────────
def guess_category(name, media_type="", tmdb_id=0):
    """根据标题用 TMDB 推断应转入的分类（国漫/日番/国产剧/日韩剧/欧美剧/华语电影/外语电影/动画电影）。

    日本动画 → 日番；国产动画 → 国漫；日本/韩国真人剧 → 日韩剧；
    国产真人剧 → 国产剧；其它真人剧 → 欧美剧；电影 → 电影。无法判断返回 ''。
    """
    name = (name or "").strip()
    if not name or not _key():
        return ""
    cand = None
    mt = str(media_type or "").lower()
    if mt in ("tv", "movie"):
        try:
            tid = int(tmdb_id or 0)
        except Exception:
            tid = 0
        cand = {"media_type": mt, "id": tid, "title": name}
    else:
        try:
            rows = search_candidates(name, 6)
        except Exception:
            rows = []
        nk = _norm(name)
        for r in rows:
            if _norm(r.get("title")) == nk or _norm(r.get("original_title")) == nk:
                cand = r
                break
        if not cand and rows:
            cand = rows[0]
    if not cand:
        return ""
    try:
        d = details(name, cand.get("media_type") or "tv", int(cand.get("id") or 0))
    except Exception:
        d = {}
    if not d:
        return ""
    genres = [str(g) for g in (d.get("genres") or [])]
    anim = any(("动画" in g) or ("anim" in g.lower()) for g in genres)
    lang = str(d.get("original_language") or "").lower()
    oc = [str(x).upper() for x in (d.get("origin_country") or [])]
    cmt = cand.get("media_type") or "tv"
    cn = ("CN", "HK", "TW") 
    if cmt == "movie":
        if anim:
            return "动画电影"
        if lang in ("zh", "cn") or any(c in cn for c in oc):
            return "华语电影"
        return "外语电影"
    if anim:
        if lang == "ja" or "JP" in oc or "日本" in oc:
            return "日番"
        if lang in ("zh", "cn") or any(c in cn for c in oc):
            return "国漫"
        return "欧美剧"
    if lang in ("ja", "ko") or any(c in ("JP", "KR") for c in oc):
        return "日韩剧"
    if lang in ("zh", "cn") or any(c in cn for c in oc):
        return "国产剧"
    return "欧美剧"

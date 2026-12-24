"""MoviePilot 订阅同步（v2.57.0）。

架构约定：
- MoviePilot 是订阅的唯一来源：本模块定时/手动拉取 MoviePilot 的订阅列表，
  镜像到本地 pan_sub（保留本地 ID 以兼容 job.sid / transferred_item.sid）；
- MoviePilot 负责 PT 磁力补全；SubHub 只负责 123 网盘转存补全；
- SubHub 侧不再创建/导入/删除订阅，season_renew 也不再自动生成下一季订阅；
- 同步失败绝不改库：先完整拉取并校验列表，再在内存中计算差异，最后写入。
"""
import json
import re
import threading
import time
from urllib.parse import quote, urlsplit

import requests

from core import config, db, log, categories
from services import tmdb

META_KEY = "mp_sync"
_SYNC_LOCK = threading.Lock()
_STATE_LK = threading.Lock()
_LAST_ATTEMPT = 0.0
_HINT_LK = threading.Lock()
_HINTS = {}          # (source, media_id, name, year) -> (ts, tmdb_id)
_HINT_OK_TTL = 7 * 24 * 3600
_HINT_MISS_TTL = 3600
_REQUEST_TIMEOUT = 15


class MpSyncError(Exception):
    """MoviePilot 同步可预期错误（文案已脱敏，可安全展示/落日志）。"""


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def _url():
    return str(config.g("MOVIEPILOT_URL", "") or "").strip().rstrip("/")


def _token():
    return str(config.g("MOVIEPILOT_API_TOKEN", "") or "").strip()


def configured():
    u = _url()
    return bool(u and _token() and (u.lower().startswith("http://") or u.lower().startswith("https://")))


def _interval():
    """自动同步间隔（秒）；0 表示仅手动同步。"""
    try:
        return max(0, min(86400, int(float(config.g("MOVIEPILOT_SYNC_INTERVAL", "300") or 300))))
    except Exception:
        return 300


def _api_base():
    u = _url()
    low = u.lower()
    if low.endswith("/api/v1"):
        return u
    return u + "/api/v1"


def _public_url():
    """展示用地址：去掉任何 userinfo/query/fragment，避免凭据随状态接口泄漏。"""
    try:
        u = urlsplit(_url())
        host = u.hostname or ""
        if ":" in host and not host.startswith("["):
            host = "[" + host + "]"
        netloc = host + (":%d" % u.port if u.port else "")
        path = (u.path or "").rstrip("/")
        return "%s://%s%s" % (u.scheme, netloc, path)
    except Exception:
        return ""


def _sanitize(text):
    """清理错误文本：绝不带 token、apikey 查询串或含凭据的完整 URL。"""
    s = str(text or "")
    tok = _token()
    if tok:
        s = s.replace(tok, "***")
    s = re.sub(r"(?i)apikey=[^&\s'\"]+", "apikey=***", s)
    s = re.sub(r"https?://[^\s'\"<>]+", "<url>", s)
    return s[:300]


def _check_success(data):
    """MoviePilot 业务响应 success=false 时抛错；成功返回 data。"""
    if isinstance(data, dict) and data.get("success") is False:
        msg = _sanitize(data.get("message") or data.get("error") or "MoviePilot 请求失败")
        raise MpSyncError(msg)
    return data


def _request(method, path, params=None, timeout=_REQUEST_TIMEOUT):
    """调用 MoviePilot API。认证只走 query apikey（同名请求头会 401）。

    异常信息不包含原始异常字符串，防止 requests 把带 apikey 的 URL 带进日志/响应。
    """
    if not configured():
        raise MpSyncError("尚未配置 MoviePilot 地址或 API 令牌")
    token = _token()
    url = _api_base() + path
    p = dict(params or {})
    p["apikey"] = token
    try:
        if str(method or "GET").upper() == "GET":
            r = requests.get(url, params=p, timeout=timeout)
        else:
            r = requests.request(method, url, params=p, timeout=timeout)
    except requests.RequestException as e:
        raise MpSyncError("MoviePilot 连接失败（%s）" % type(e).__name__)
    except Exception as e:
        raise MpSyncError("MoviePilot 请求失败（%s）" % type(e).__name__)
    if r.status_code < 200 or r.status_code >= 300:
        raise MpSyncError("MoviePilot 返回 HTTP %d" % int(r.status_code))
    try:
        data = r.json()
    except Exception:
        raise MpSyncError("MoviePilot 返回非 JSON 响应")
    return _check_success(data)


def _extract_items(data):
    """兼容 MoviePilot 不同版本的响应包装：直接数组或 {data: [...]}。"""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        body = data.get("data", data)
        if isinstance(body, list):
            return body
        if isinstance(body, dict):
            for k in ("items", "list", "results", "subscriptions", "data"):
                v = body.get(k)
                if isinstance(v, list):
                    return v
    raise MpSyncError("MoviePilot 订阅列表响应格式无法识别")


def fetch_subscriptions():
    """只读拉取 MoviePilot 当前订阅列表（失败抛 MpSyncError）。"""
    data = _request("GET", "/subscribe/")
    raw = _extract_items(data)
    out, seen = [], set()
    for x in raw:
        if not isinstance(x, dict):
            raise MpSyncError("MoviePilot 订阅列表含非法条目")
        mp_id = _int(x.get("id"), 0)
        name = str(x.get("name") or "").strip()
        if mp_id <= 0 or not name:
            raise MpSyncError("MoviePilot 订阅条目缺少 id/name")
        if mp_id in seen:
            continue
        seen.add(mp_id)
        out.append(_normalize_item(x, mp_id, name))
    return out


def _normalize_item(x, mp_id, name):
    raw_type = str(x.get("type") or "").strip()
    tl = raw_type.lower()
    if raw_type == "电影" or tl in ("movie", "film") or "电影" in raw_type:
        media_type = "movie"
    else:
        media_type = "tv"
    season = 0 if media_type == "movie" else max(0, _int(x.get("season"), 0))
    source = str(x.get("media_source") or "").strip().lower()
    media_id = str(x.get("media_id") if x.get("media_id") is not None else "").strip()
    keyword = str(x.get("keyword") or "").strip()
    return {
        "mp_id": mp_id,
        "name": name,
        "year": str(x.get("year") or "").strip(),
        "raw_type": raw_type,
        "media_type": media_type,
        "season": season,
        "media_source": source,
        "media_id": media_id,
        "keyword": keyword,
        "state": str(x.get("state") or "R").strip().upper() or "R",
    }


# ── TMDB 身份解析 ────────────────────────────────────────────────────────────
def _find_tmdb_id(obj, depth=0):
    """从 MoviePilot media 详情里递归找 tmdb_id（只认明确字段，不猜其他数字 id）。"""
    if depth > 6:
        return 0
    if isinstance(obj, dict):
        for k in ("tmdb_id", "tmdbid"):
            if k in obj:
                tid = _int(obj.get(k), 0)
                if tid > 0:
                    return tid
        for v in obj.values():
            tid = _find_tmdb_id(v, depth + 1)
            if tid > 0:
                return tid
    elif isinstance(obj, list):
        for v in obj[:50]:
            tid = _find_tmdb_id(v, depth + 1)
            if tid > 0:
                return tid
    return 0


def _norm_name(s):
    """标题归一化：去括号/标点/空白/年份，便于不同来源对齐。"""
    t = str(s or "").strip().lower()
    t = re.sub(r"[（(]\s*(?:19|20)\d{2}\s*[)）]", "", t)
    t = re.sub(r"[\s:：·・\-_—–/\\,.，。!！?？'\"“”‘’\[\]【】()（）]+", "", t)
    return t


def _norm_stem(s):
    """去标题尾部的季标记，供同名匹配：'某剧 第2季' / '某剧 S02' → '某剧'。"""
    t = _norm_name(s)
    t = re.sub(r"(?:第[一二三四五六七八九十百零两\d]+季|season\d+|s\d+)$", "", t)
    return t


def _norm_tv_title(s):
    """去掉展示标题尾部的年份 ' (2025)'，保留基础片名。"""
    return re.sub(r"\s*[（(]\s*(?:19|20)\d{2}\s*[)）]\s*$", "", str(s or "").strip()).strip()


def _clean_search_title(s):
    """供 TMDB 搜索用的片名：去掉尾部年份与季标记，保留原始词序/空格。"""
    t = _norm_tv_title(s)
    t = re.sub(r"\s*(?:第[一二三四五六七八九十百零两\d]+季|Season\s*\d+|S\d+)\s*$",
               "", t, flags=re.I).strip()
    return t


def _cache_hint_get(key):
    with _HINT_LK:
        ent = _HINTS.get(key)
    if not ent:
        return None
    ts, tid, ttl = ent
    if time.time() - ts > ttl:
        with _HINT_LK:
            if _HINTS.get(key) == ent:
                _HINTS.pop(key, None)
        return None
    return tid


def _cache_hint_put(key, tid):
    with _HINT_LK:
        if len(_HINTS) > 2000:
            # 简单裁剪最旧一半，避免无界增长
            for k in sorted(_HINTS, key=lambda k: _HINTS[k][0])[:1000]:
                _HINTS.pop(k, None)
        _HINTS[key] = (time.time(), int(tid or 0), _HINT_OK_TTL if tid else _HINT_MISS_TTL)


def _tmdb_search_resolve(item):
    """按片名/年份/类型在 TMDB 搜索候选，仅接受可靠的同名匹配。"""
    title = _clean_search_title(item["name"])
    if not title:
        return 0
    try:
        rows = tmdb.search_candidates(title, limit=8) or []
    except Exception:
        return 0
    if not rows:
        return 0
    want_norm = _norm_name(title)
    want_year = str(item.get("year") or "").strip()
    mt = item["media_type"]
    best, best_score = 0, 0
    for r in rows:
        rid = _int(r.get("id"), 0)
        if rid <= 0:
            continue
        rmt = str(r.get("media_type") or "").strip().lower()
        if rmt and rmt != mt:
            continue
        names = {_norm_name(r.get("title")), _norm_name(r.get("original_title"))}
        names.discard("")
        if want_norm not in names:
            continue
        score = 2
        ry = str(r.get("year") or "").strip()
        if want_year and ry and want_year == ry:
            score += 2
        if score > best_score:
            best, best_score = rid, score
    return best


def _resolve_tmdb(item):
    """把 MoviePilot 订阅的媒体身份转成 TMDB ID；无法解析返回 0。"""
    source = item.get("media_source") or ""
    media_id = item.get("media_id") or ""
    if source in ("themoviedb", "tmdb"):
        tid = max(0, _int(media_id, 0))
        if tid > 0:
            return tid
    if not media_id and not item.get("name"):
        return 0
    key = (source, media_id, _clean_search_title(item.get("name")), item.get("year") or "",
           item.get("media_type") or "tv")
    hit = _cache_hint_get(key)
    if hit is not None:
        return hit
    tid = 0
    # 1) MoviePilot media 详情（部分来源会回填 tmdb_id）
    if media_id:
        try:
            detail = _request(
                "GET", "/media/" + quote(str(media_id), safe=""),
                params={"media_source": source, "type_name": item.get("raw_type") or ""})
            tid = _find_tmdb_id(detail)
        except Exception:
            tid = 0
    # 2) TMDB 按片名搜索回退
    if not tid:
        tid = _tmdb_search_resolve(item)
    _cache_hint_put(key, tid)
    return tid


def _guess_category(name, media_type, tmdb_id):
    try:
        cat = tmdb.guess_category(name, media_type, tmdb_id)
    except Exception:
        cat = ""
    cat = categories._key(cat) if cat else ""
    return cat if (cat in categories.CATEGORIES or cat == "未分类") else "未分类"


def _default_interval():
    try:
        return max(1, min(168, int(config.g("SUB_CYCLE_HOURS", "3") or 3)))
    except Exception:
        return 3


# ── 同步主体 ────────────────────────────────────────────────────────────────
def _pick_row(rows, used, rank=None):
    """从候选本地行里挑一个未被本次同步占用的；优先活跃行，其次 ID 较小者。"""
    cand = [r for r in (rows or []) if _int(r.get("id"), 0) not in used]
    if not cand:
        return None
    if rank:
        cand.sort(key=rank)
    else:
        cand.sort(key=lambda r: (int(r.get("archived") or 0), int(r.get("enabled") or 0) == 0,
                                 _int(r.get("id"), 0)))
    return cand[0]


def _match_season(media_type, season):
    """匹配用季号：电影固定 0；电视剧把 0/1 视作同一季（历史数据 season 可能为 0）。"""
    if str(media_type or "tv").strip().lower() == "movie":
        return 0
    return max(1, _int(season, 0))


def _name_key(r):
    mt = str(r.get("media_type") or "tv").strip().lower()
    return (mt, _norm_stem(r.get("name") or r.get("keyword") or ""),
            _match_season(mt, r.get("season")))


def _tmdb_key(r):
    mt = str(r.get("media_type") or "tv").strip().lower()
    return (mt, max(0, _int(r.get("tmdb_id"), 0)),
            _match_season(mt, r.get("season")))


def _sync_once():
    """拉取并写入本地镜像；调用方须持有 _SYNC_LOCK。"""
    items = fetch_subscriptions()
    now_s = db.now()
    rows = db.list_pan_subs()
    used = set()
    by_mp, by_tmdb, by_name = {}, {}, {}
    for r in rows:
        mid = _int(r.get("mp_id"), 0)
        if mid > 0:
            by_mp.setdefault(mid, []).append(r)
        tid = _int(r.get("tmdb_id"), 0)
        if tid > 0:
            by_tmdb.setdefault(_tmdb_key(r), []).append(r)
        by_name.setdefault(_name_key(r), []).append(r)

    counts = {"fetched": len(items), "created": 0, "updated": 0,
              "archived": 0, "skipped": 0}
    active_ids = set()

    for item in items:
        mp_id = item["mp_id"]
        active_ids.add(mp_id)
        mt = item["media_type"]
        season = item["season"]
        name = item["name"]
        tid = _int(item["media_id"], 0) if item["media_source"] in ("themoviedb", "tmdb") else 0

        mseason = _match_season(mt, season)
        row = _pick_row(by_mp.get(mp_id), used)
        if row is None and tid > 0:
            row = _pick_row(by_tmdb.get((mt, tid, mseason)), used)
        if row is None:
            # 按归一化片名匹配旧行：非 TMDB 来源沿用其已有 TMDB 绑定；
            # TMDB 来源遇到尚未绑定的旧行则直接采纳；TMDB ID 冲突则不匹配。
            cand = _pick_row(by_name.get((mt, _norm_stem(name), mseason)), used)
            if cand is not None:
                ltid = _int(cand.get("tmdb_id"), 0)
                if tid <= 0:
                    row = cand
                    tid = ltid
                elif ltid <= 0 or ltid == tid:
                    row = cand
        if row is None and tid <= 0:
            tid = _resolve_tmdb(item)
            if tid > 0:
                row = _pick_row(by_tmdb.get((mt, tid, mseason)), used)

        if row is None:
            cat = _guess_category(name, mt, tid)
            kw = item.get("keyword") or _clean_search_title(name) or name
            sid = db.add_pan_sub(
                name, kw, cat, mt, _default_interval(),
                quality="2160p", season=season, archived=0, tmdb_id=tid,
                mp_id=mp_id, mp_source=item["media_source"],
                mp_media_id=item["media_id"], mp_state=item["state"],
                mp_synced_at=now_s)
            if item["state"] == "S":
                db.update_pan_sub(sid, enabled=0)
            used.add(int(sid))
            counts["created"] += 1
            continue

        rid = _int(row.get("id"), 0)
        used.add(rid)
        upd = {
            "name": name,
            "media_type": mt,
            "season": season,
            "tmdb_id": tid if tid > 0 else _int(row.get("tmdb_id"), 0),
            "mp_id": mp_id,
            "mp_source": item["media_source"],
            "mp_media_id": item["media_id"],
            "mp_state": item["state"],
            "mp_synced_at": now_s,
        }
        if not str(row.get("keyword") or "").strip():
            upd["keyword"] = item.get("keyword") or _clean_search_title(name) or name
        cur_arch = _int(row.get("archived"), 0)
        was_removed = _int(row.get("mp_id"), 0) > 0 and str(row.get("mp_state") or "") == "removed"
        if was_removed and cur_arch:
            # MoviePilot 曾移除该订阅，现在又出现了：恢复本地补全
            upd["archived"] = 0
            upd["enabled"] = 0 if item["state"] == "S" else 1
        elif item["state"] == "S":
            upd["enabled"] = 0
            if cur_arch:
                upd["archived"] = 1
        else:
            upd["enabled"] = 0 if cur_arch else 1
        try:
            db.update_pan_sub(rid, **upd)
        except Exception as e:
            log.err("mp_sync.update", e, "sid=%s mp_id=%s" % (rid, mp_id))
            raise MpSyncError("写入本地订阅失败（#%s）" % rid)
        counts["updated"] += 1

    # 本地有、MoviePilot 当前列表没有：停用归档（记录保留，历史 job/台账 sid 不断链）
    for row in rows:
        rid = _int(row.get("id"), 0)
        if rid in used:
            continue
        cur_arch = _int(row.get("archived"), 0)
        cur_en = _int(row.get("enabled"), 0)
        old_mid = _int(row.get("mp_id"), 0)
        old_state = str(row.get("mp_state") or "")
        if old_mid > 0:
            if cur_arch and not cur_en and old_state == "removed":
                continue
            db.update_pan_sub(rid, enabled=0, archived=1,
                              mp_state="removed", mp_synced_at=now_s)
            if not cur_arch:
                counts["archived"] += 1
            counts["updated"] += 1
        elif not cur_arch or cur_en:
            # 迁移前遗留、尚未绑定 MP 的订阅：MP 列表没有 → 归档；
            # 之前已归档的遗留行保持原状，不反复写库。
            db.update_pan_sub(rid, enabled=0, archived=1,
                              mp_state="removed", mp_synced_at=now_s)
            if not cur_arch:
                counts["archived"] += 1
            counts["updated"] += 1

    return counts


# ── 状态持久化 ──────────────────────────────────────────────────────────────
def _load_state():
    raw = db.get_meta(META_KEY, "")
    if raw:
        try:
            d = json.loads(raw)
            if isinstance(d, dict):
                return d
        except Exception:
            pass
    return {"last_sync": "", "last_ok": None, "last_error": "",
            "last_count": 0, "last_summary": {}}


def _save_state(st):
    try:
        db.set_meta(META_KEY, json.dumps(st, ensure_ascii=False, sort_keys=True))
    except Exception as e:
        log.warn("mp_sync.save_state", e)


def get_status():
    st = _load_state()
    st.update({
        "configured": configured(),
        "url": _public_url() if configured() else "",
        "syncing": _SYNC_LOCK.locked(),
        "interval": _interval(),
    })
    return st


def _run_locked(trigger="manual", now_ts=None):
    global _LAST_ATTEMPT
    started = time.time() if now_ts is None else float(now_ts)
    try:
        counts = _sync_once()
    except Exception as e:
        msg = _sanitize(str(e)) or type(e).__name__
        st = _load_state()
        st.update({"last_sync": db.now(), "last_ok": False, "last_error": msg,
                   "last_summary": {}})
        _save_state(st)
        try:
            log.warn("mp_sync", msg, "trigger=%s" % trigger)
        except Exception:
            pass
        return {"ok": False, "error": msg}
    st = _load_state()
    st.update({"last_sync": db.now(), "last_ok": True, "last_error": "",
               "last_count": int(counts.get("fetched") or 0),
               "last_summary": counts})
    _save_state(st)
    try:
        log.info("mp_sync", "ok trigger=%s %s" % (trigger, json.dumps(counts, ensure_ascii=False)))
    except Exception:
        pass
    with _STATE_LK:
        _LAST_ATTEMPT = started
    return dict(ok=True, **counts)


def sync_now(trigger="manual", wait=60):
    """立即同步（手动/启动调用）；返回结果字典，不抛异常。"""
    if not configured():
        return {"ok": False, "error": "尚未配置 MoviePilot 地址或 API 令牌"}
    acquired = _SYNC_LOCK.acquire(timeout=max(0.0, float(wait or 0)))
    if not acquired:
        return {"ok": False, "busy": True, "error": "MoviePilot 同步进行中，请稍后再试"}
    try:
        return _run_locked(trigger=trigger)
    finally:
        _SYNC_LOCK.release()


def maybe_run_scheduled(now=None):
    """调度循环每 tick 调用：按 MOVIEPILOT_SYNC_INTERVAL 节流同步，不阻塞式重入。"""
    global _LAST_ATTEMPT
    if not configured():
        return False
    iv = _interval()
    if iv <= 0:
        return False
    cur = time.time() if now is None else float(now)
    with _STATE_LK:
        if _LAST_ATTEMPT and 0 <= cur - _LAST_ATTEMPT < iv:
            return False
    if not _SYNC_LOCK.acquire(blocking=False):
        return False
    try:
        with _STATE_LK:
            if _LAST_ATTEMPT and 0 <= cur - _LAST_ATTEMPT < iv:
                return False
            _LAST_ATTEMPT = cur
        res = _run_locked(trigger="scheduler", now_ts=cur)
        return bool(res.get("ok"))
    finally:
        _SYNC_LOCK.release()


def reset_runtime_state():
    """测试辅助：清空进程内节流/解析缓存（不触碰 DB 中已持久化状态）。"""
    global _LAST_ATTEMPT
    with _STATE_LK:
        _LAST_ATTEMPT = 0.0
    with _HINT_LK:
        _HINTS.clear()

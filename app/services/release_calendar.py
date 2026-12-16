"""追更日历与开播感知调度（v2.47.0）。

读取 TMDB 每集播出日期（/tv/{id}/season/{n}），结合 123 库内/本地 strm 已有集数：

- 生成「追更日历」报告：今日与未来 N 日播出、已播未入库、逾期缺集；
- 为调度器提供开播窗口：播出日延迟（air_delay_hours）后进入可检索窗口，
  窗口内按 air_poll_minutes 加密轮询；无待补缺集且距下次开播尚远时休眠，
  最长休眠 max_hibernate_hours（未知下一集时仅短暂休眠等待后台刷新）；
- 为 no_source / no_episode 退避给出下一次重试时刻，避免 12h 退避跨过开播窗口。

全程只读 TMDB 与库内状态，不修改 123 文件。报告与设置分别原子写入
release_calendar.json / release_calendar_settings.json。
"""
import datetime
import json
import os
import tempfile
import threading
import time

from core import db, log
from core.state import DATA_DIR
from services import substat, tmdb

SETTINGS_FILE = os.path.join(DATA_DIR, "release_calendar_settings.json")
REPORT_FILE = os.path.join(DATA_DIR, "release_calendar.json")
# v2.50.0：电影上映窗口守卫（手动日期覆盖 / 窗口开始通知去重）
MOVIE_OVERRIDES_FILE = os.path.join(DATA_DIR, "movie_release_overrides.json")
MOVIE_NOTIFY_FILE = os.path.join(DATA_DIR, "movie_release_notify.json")
MOVIE_WAKES_FILE = os.path.join(DATA_DIR, "movie_release_wakes.json")
_OVR_LOCK = threading.RLock()
_NOTIFY_LOCK = threading.RLock()
_WAKE_LOCK = threading.RLock()

DEFAULT_SETTINGS = {
    "enabled": True,
    "movie_enabled": True,
    "air_delay_hours": 12,
    "air_window_hours": 24,
    "air_poll_minutes": 60,
    "overdue_hours": 24,
    "calendar_days": 14,
    "hibernate": True,
    "refresh_hours": 6,
    "max_hibernate_hours": 168,
}
# key: (lo, hi, default)
_BOUNDS = {
    "air_delay_hours": (0, 72, 12),
    "air_window_hours": (1, 72, 24),
    "air_poll_minutes": (10, 720, 60),
    "overdue_hours": (1, 720, 24),
    "calendar_days": (1, 60, 14),
    "refresh_hours": (1, 168, 6),
    "max_hibernate_hours": (1, 720, 168),
}
_BOOL_KEYS = ("enabled", "movie_enabled", "hibernate")
_WEEKDAYS = ("周一", "周二", "周三", "周四", "周五", "周六", "周日")
_MOVIE_REGIONS = ("CN", "HK", "TW", "US")
_RELEASE_KIND_LABEL = {
    "digital": "数字版", "physical": "实体版", "tv": "电视",
    "theatrical": "院线", "premiere": "首映", "manual": "手动覆盖",
}
_MOVIE_STATE_LABEL = {
    "pending": "待上映", "window": "窗口期", "released": "已发行", "unknown": "未知",
}

_SET_MEM = {"path": None, "mtime": None, "data": None}
_REP_MEM = {"path": None, "mtime": None, "data": None}
_OVR_MEM = {"path": None, "mtime": None, "data": None}
_NOTIFY_MEM = {"path": None, "mtime": None, "data": None}
_WAKE_MEM = {"path": None, "mtime": None, "data": None}
_JOB = {"jid": 0, "started": 0.0, "running": False}
_JOB_LK = threading.Lock()
_LAST_FAIL = {"ts": 0.0}
_MAX_MISSING_LIST = 200
_MAX_SCHED = 400


def _sub_fp(sub):
    """订阅身份指纹：用于校验报告条目仍属于当前订阅（改名/换季/TMDB 变更即失效）。"""
    return "|".join((
        str((sub or {}).get("media_type") or "tv").lower(),
        str(_int((sub or {}).get("tmdb_id"), 0)),
        str((sub or {}).get("name") or ""),
        str((sub or {}).get("keyword") or ""),
        str((sub or {}).get("category") or ""),
        str(_int((sub or {}).get("season"), 0)),
        str((sub or {}).get("season_map") or ""),
    ))


# ── 基础工具 ────────────────────────────────────────────────────────────────
def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def _flag(v):
    if isinstance(v, bool):
        return v
    if isinstance(v, (int, float)):
        return v != 0
    return str(v or "").strip().lower() in ("1", "true", "yes", "on")


def _now_str(ts=None):
    return time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(time.time() if ts is None else ts))


def _parse_ts(s):
    try:
        return time.mktime(time.strptime(str(s), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


def _parse_date(s):
    """'YYYY-MM-DD' → 本地零点时间戳；非法或空返回 None。"""
    s = str(s or "").strip()[:10]
    if len(s) != 10:
        return None
    try:
        return time.mktime(time.strptime(s, "%Y-%m-%d"))
    except Exception:
        return None


def _date_diff(air_date, base_date):
    """air_date 相对 base_date 的天数差（整数）；无法解析返回 None。"""
    try:
        a = datetime.date.fromisoformat(str(air_date or "").strip()[:10])
        b = datetime.date.fromisoformat(str(base_date or "").strip()[:10])
        return (a - b).days
    except Exception:
        return None


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _atomic_write(path, obj):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                                   prefix=".calendar.", suffix=".tmp")
        try:
            with os.fdopen(fd, "w", encoding="utf-8") as f:
                json.dump(obj, f, ensure_ascii=False, indent=2, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.replace(tmp, path)
            return True
        except Exception:
            try:
                os.unlink(tmp)
            except Exception:
                pass
            raise
    except Exception as e:
        log.err("release_calendar.write", e, path)
        return False


# ── 设置 ────────────────────────────────────────────────────────────────────
def _normalize_settings(raw):
    out = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return out
    for k in _BOOL_KEYS:
        if k in raw:
            out[k] = _flag(raw.get(k))
    for k, (lo, hi, df) in _BOUNDS.items():
        if k in raw:
            v = _int(raw.get(k), df)
            out[k] = max(lo, min(hi, v))
    return out


def get_settings():
    try:
        mt = os.path.getmtime(SETTINGS_FILE)
    except Exception:
        mt = None
    if _SET_MEM["path"] == SETTINGS_FILE and _SET_MEM["mtime"] == mt and _SET_MEM["data"] is not None:
        return dict(_SET_MEM["data"])
    raw = _read_json(SETTINGS_FILE)
    out = _normalize_settings(raw)
    _SET_MEM.update({"path": SETTINGS_FILE, "mtime": mt, "data": dict(out)})
    return out


def save_settings(patch):
    """校验并保存设置；返回 (settings, error)。"""
    cur = get_settings()
    if not isinstance(patch, dict):
        return cur, "参数必须是对象"
    out = dict(cur)
    for key, val in patch.items():
        if key in _BOOL_KEYS:
            out[key] = _flag(val)
        elif key in _BOUNDS:
            if isinstance(val, bool):
                return cur, "%s 需为整数" % key
            try:
                iv = int(val)
            except Exception:
                return cur, "%s 需为整数" % key
            lo, hi, _df = _BOUNDS[key]
            if iv < lo or iv > hi:
                return cur, "%s 需在 %d-%d 之间" % (key, lo, hi)
            out[key] = iv
        else:
            return cur, "不支持的设置项：%s" % key
    if not _atomic_write(SETTINGS_FILE, out):
        return cur, "写入设置失败"
    _SET_MEM.update({"path": None, "mtime": None, "data": None})
    if any(cur.get(k) != out.get(k) for k in
           ("movie_enabled", "enabled", "air_delay_hours", "air_window_hours")):
        _resync_pending_movie_wakes(cur)
    return out, ""


# ── 电影上映手动覆盖与窗口通知去重（v2.50.0）────────────────────────────────
def validate_movie_date(value):
    """校验手动上映覆盖日期；空值表示清除。返回 (YYYY-MM-DD, error)。"""
    s = str(value or "").strip()
    if not s:
        return "", ""
    if (len(s) != 10 or s[4] != "-" or s[7] != "-"
            or not (s[:4].isdigit() and s[5:7].isdigit() and s[8:].isdigit())):
        return "", "日期格式应为 YYYY-MM-DD"
    try:
        datetime.date.fromisoformat(s)
    except Exception:
        return "", "日期格式应为 YYYY-MM-DD"
    return s, ""


def get_movie_overrides():
    """读取按订阅的上映日期覆盖表：{sid字符串: YYYY-MM-DD}。"""
    try:
        mt = os.path.getmtime(MOVIE_OVERRIDES_FILE)
    except Exception:
        mt = None
    if (_OVR_MEM["path"] == MOVIE_OVERRIDES_FILE and _OVR_MEM["mtime"] == mt
            and _OVR_MEM["data"] is not None):
        return dict(_OVR_MEM["data"])
    raw = _read_json(MOVIE_OVERRIDES_FILE)
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k or "").strip()
            if not ks.isdigit() or int(ks) <= 0:
                continue
            if isinstance(v, dict):
                v = v.get("date")
            d, _err = validate_movie_date(v)
            if d:
                out[str(int(ks))] = d
    _OVR_MEM.update({"path": MOVIE_OVERRIDES_FILE, "mtime": mt, "data": dict(out)})
    return out


def get_movie_override(sid):
    try:
        key = str(int(sid or 0))
    except Exception:
        return ""
    if key == "0":
        return ""
    return get_movie_overrides().get(key, "")


def set_movie_override(sid, date):
    """设置/清除单订阅上映日期覆盖；返回 (date, error)。"""
    try:
        sid = int(sid or 0)
    except Exception:
        sid = 0
    if sid <= 0:
        return "", "订阅 ID 无效"
    d, err = validate_movie_date(date)
    if err:
        return "", err
    with _OVR_LOCK:
        try:
            clear_pending_movie_wake(sid)
        except Exception:
            pass
        cur = dict(get_movie_overrides())
        if cur.get(str(sid), "") == d:
            return d, ""
        if d:
            cur[str(sid)] = d
        else:
            cur.pop(str(sid), None)
        if not _atomic_write(MOVIE_OVERRIDES_FILE, cur):
            return "", "写入上映日期覆盖失败"
        _OVR_MEM.update({"path": None, "mtime": None, "data": None})
    return d, ""


def _get_movie_notify_state():
    try:
        mt = os.path.getmtime(MOVIE_NOTIFY_FILE)
    except Exception:
        mt = None
    if (_NOTIFY_MEM["path"] == MOVIE_NOTIFY_FILE and _NOTIFY_MEM["mtime"] == mt
            and _NOTIFY_MEM["data"] is not None):
        return dict(_NOTIFY_MEM["data"])
    raw = _read_json(MOVIE_NOTIFY_FILE)
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k or "").strip()
            if not ks.isdigit() or int(ks) <= 0:
                continue
            if isinstance(v, dict):
                v = v.get("release_date")
            d, _err = validate_movie_date(v)
            if d:
                out[str(int(ks))] = d
    _NOTIFY_MEM.update({"path": MOVIE_NOTIFY_FILE, "mtime": mt, "data": dict(out)})
    return out


def _mark_movie_notified(sid, release_date):
    """记录某订阅已就某个发行日发送窗口开始通知；已记录返回 False。"""
    try:
        key = str(int(sid or 0))
    except Exception:
        return False
    if key == "0" or not release_date:
        return False
    with _NOTIFY_LOCK:
        cur = dict(_get_movie_notify_state())
        if cur.get(key) == str(release_date):
            return False
        cur[key] = str(release_date)
        if not _atomic_write(MOVIE_NOTIFY_FILE, cur):
            return True
        _NOTIFY_MEM.update({"path": None, "mtime": None, "data": None})
    return True


# ── 报告读写 ────────────────────────────────────────────────────────────────
def load_report():
    try:
        mt = os.path.getmtime(REPORT_FILE)
    except Exception:
        mt = None
    if _REP_MEM["path"] == REPORT_FILE and _REP_MEM["mtime"] == mt and _REP_MEM["data"] is not None:
        return _REP_MEM["data"]
    raw = _read_json(REPORT_FILE)
    if not isinstance(raw, dict):
        raw = {}
    _REP_MEM.update({"path": REPORT_FILE, "mtime": mt, "data": raw})
    return raw


def save_report(rep):
    if not isinstance(rep, dict) or not isinstance(rep.get("days"), list):
        return False
    rep = dict(rep)
    rep["ok"] = True
    rep["version"] = 1
    if not rep.get("generated_at"):
        rep["generated_at"] = _now_str()
    if not rep.get("generated_ts"):
        rep["generated_ts"] = _parse_ts(rep["generated_at"])
    ok = _atomic_write(REPORT_FILE, rep)
    if ok:
        _REP_MEM.update({"path": None, "mtime": None, "data": None})
    return ok


# ── 报告生成 ────────────────────────────────────────────────────────────────
def _pick_seasons(detail, want_season, today, lookahead_days):
    """选出需要拉取分集日期的季：锁定季；否则最新季、近期播出季与最近已开播季。"""
    seasons = []
    for s in (detail or {}).get("seasons") or []:
        if not isinstance(s, dict):
            continue
        sn = _int(s.get("season_number"), 0)
        if sn <= 0:
            continue
        seasons.append((sn, s))
    if not seasons:
        return []
    if want_season > 0:
        return [(sn, s) for sn, s in seasons if sn == want_season]
    seasons.sort(key=lambda x: x[0])
    latest_sn = seasons[-1][0]
    pick = {}
    started_sn = 0
    for sn, s in seasons:
        ad = str(s.get("air_date") or "").strip()[:10]
        diff = _date_diff(ad, today) if ad else None
        if ad and diff is not None and diff <= 0:
            started_sn = sn
        if sn == latest_sn:
            pick[sn] = s
            continue
        if diff is not None and -180 <= diff <= max(lookahead_days, 60):
            pick[sn] = s
    if started_sn and started_sn not in pick:
        for sn, s in seasons:
            if sn == started_sn:
                pick[sn] = s
                break
    return sorted(pick.items(), key=lambda x: x[0])


def _effective_seasons(sub, detail):
    """把订阅的 season_map 叠加到 TMDB 季结构，返回 (有效季列表, {季号: 集数})。

    与 substat._describe 的季覆盖规则保持一致：season_map 中出现的季改写集数，
    TMDB 缺失的季补一行；其余季沿用 TMDB 的（已裁未播占位的）集数。
    """
    raw = []
    for s in (detail or {}).get("seasons") or []:
        if not isinstance(s, dict):
            continue
        sn = _int(s.get("season_number"), 0)
        if sn > 0:
            raw.append(dict(s))
    sm = {}
    try:
        from services import episode_numbering as _numbering
        sm = _numbering.parse_season_counts((sub or {}).get("season_map"))
    except Exception:
        sm = {}
    if not sm:
        raw.sort(key=lambda x: _int(x.get("season_number"), 0))
        return raw, sm
    out = []
    seen = set()
    for s in raw:
        sn = _int(s.get("season_number"), 0)
        seen.add(sn)
        if sn in sm:
            s["episode_count"] = sm[sn]
            s["_season_total"] = sm[sn]
            s["_unaired"] = 0
        out.append(s)
    for sn, cnt in sorted(sm.items()):
        if sn not in seen:
            out.append({
                "season_number": sn,
                "name": "第 %d 季" % sn,
                "episode_count": cnt,
                "air_date": "",
                "overview": "",
                "poster": "",
                "vote_average": 0.0,
                "_season_total": cnt,
            })
    out.sort(key=lambda x: _int(x.get("season_number"), 0))
    return out, sm


def effective_seasons(sub, detail):
    """公开给上下季自动续订等模块复用：返回 (有效季列表, {季号: 集数})。"""
    return _effective_seasons(sub, detail)


class _CalendarEpisodes:
    """把有效季（含 season_map/季结构覆盖）的集映射回 TMDB 原始分集流。

    - 原始流与有效季同号且集数足够时按原集号直取（保留集号空洞/特番）；
    - season_map 拆分或覆盖表新增/缩短的季，按相邻原始季剩余集顺序补足并重新编号；
    - 覆盖表把多季合并到同一原始季时，后续有效季从该原始流游标之后续取。
    只对需要展开的季按需拉取 /tv/{id}/season/{n}（provider 自带 6h 缓存）。
    """

    def __init__(self, tv_id, raw_detail, eff_seasons):
        self.tv_id = int(tv_id or 0)
        self.raw_meta = {}
        for s in (raw_detail or {}).get("seasons") or []:
            if not isinstance(s, dict):
                continue
            sn = _int(s.get("season_number"), 0)
            if sn > 0:
                self.raw_meta[sn] = s
        self.raw_sns = sorted(self.raw_meta)
        self.eff = []
        self.eff_by_sn = {}
        for s in eff_seasons or []:
            if not isinstance(s, dict):
                continue
            sn = _int(s.get("season_number"), 0)
            if sn > 0:
                self.eff.append((sn, s))
                self.eff_by_sn[sn] = s
        self.eff.sort(key=lambda x: x[0])
        self._raw_cache = {}
        self._map_cache = {}
        self._cursor = {}
        self._est = {}
        self.failed_sns = set()

    def meta_total(self, sn):
        s = self.raw_meta.get(sn)
        if not s:
            return 0
        return max(_int(s.get("_season_total"), 0), _int(s.get("episode_count"), 0))

    def _raw(self, sn):
        if sn in self._raw_cache:
            return self._raw_cache[sn]
        try:
            eps = tmdb.season_episodes(self.tv_id, sn)
        except Exception:
            eps = None
        if eps is not None:
            eps = [e for e in eps
                   if isinstance(e, dict) and _int(e.get("episode_number"), 0) > 0]
            eps.sort(key=lambda e: _int(e.get("episode_number"), 0))
        self._raw_cache[sn] = eps
        return eps

    def _spill_candidates(self, sn):
        prior = sorted([r for r in self.raw_sns if r < sn], reverse=True)
        later = sorted([r for r in self.raw_sns if r > sn])
        return prior + later

    def _process(self, sn):
        if sn in self._map_cache:
            return self._map_cache[sn]
        # 先为更早的有效季估算原始流消费位置（正常同号季无需拉取分集）
        for e_sn, e_s in self.eff:
            if e_sn >= sn:
                break
            if e_sn in self._map_cache:
                continue
            cnt = max(0, _int(e_s.get("episode_count"), 0))
            if e_sn in self.raw_meta and cnt <= self.meta_total(e_sn):
                self._est[e_sn] = self._est.get(e_sn, 0) + cnt
            else:
                self._process(e_sn)

        eff_s = self.eff_by_sn.get(sn) or {}
        count = max(0, _int(eff_s.get("episode_count"), 0))
        out = []
        if count <= 0:
            self._map_cache[sn] = out
            return out

        own_fetched = sn in self.raw_meta
        own = self._raw(sn) if own_fetched else None
        own_none = own_fetched and own is None
        start = self._cursor.get(sn, 0)
        mapped_unique = set()
        if own:
            if start == 0:
                seen_eps = set()
                for e in own:
                    ep = _int(e.get("episode_number"), 0)
                    if ep <= 0 or ep in seen_eps:
                        continue
                    seen_eps.add(ep)
                    out.append((ep, e))
                    if ep <= count:
                        mapped_unique.add(ep)
                self._cursor[sn] = max(self._cursor.get(sn, 0),
                                       min(len(own), count))
            else:
                take = own[start:start + count]
                for i, e in enumerate(take):
                    ep = i + 1
                    out.append((ep, e))
                    mapped_unique.add(ep)
                self._cursor[sn] = start + len(take)
        need = max(0, count - len(mapped_unique))
        if need > 0:
            filled_any = own is not None
            saw_none = own_none
            for cand in self._spill_candidates(sn):
                if cand not in self.raw_meta:
                    continue
                stream = self._raw(cand)
                if stream is None:
                    saw_none = True
                    continue
                cstart = max(self._cursor.get(cand, 0), self._est.get(cand, 0))
                avail = stream[cstart:]
                if not avail:
                    continue
                take = avail[:need]
                next_ep = 1
                for e in take:
                    while next_ep in mapped_unique:
                        next_ep += 1
                    ep = next_ep
                    out.append((ep, e))
                    mapped_unique.add(ep)
                    next_ep += 1
                self._cursor[cand] = cstart + len(take)
                filled_any = True
                need -= len(take)
                if need <= 0:
                    break
            if need > 0 and (saw_none or not filled_any):
                self.failed_sns.add(sn)

        out.sort(key=lambda x: x[0])
        self._map_cache[sn] = out
        return out

    def episodes_for(self, sn):
        return list(self._process(sn))

    def failed(self, sn):
        return sn in self.failed_sns


def _item_base(sid, row, sn, ep, label, ep_name):
    return {
        "sid": sid,
        "name": row.get("name") or "",
        "category": row.get("category") or "",
        "poster": row.get("poster") or "",
        "season": sn,
        "episode": ep,
        "label": label,
        "ep_name": ep_name or "",
    }


# ── 电影上映窗口守卫（v2.50.0）─────────────────────────────────────────────
def _movie_synthetic_row(sub):
    """无报告条目时构造电影基础行；库内状态只读已有缓存，避免请求线程触发全盘扫描。"""
    sub = sub or {}
    sid = _int(sub.get("id"), 0)
    comp = sub.get("completion") if isinstance(sub.get("completion"), dict) else {}
    if not comp:
        try:
            comp = substat.get_cached_completion(substat.completion_key(sub)) or {}
        except Exception:
            comp = {}
    return {
        "sid": sid, "fp": _sub_fp(sub), "name": sub.get("name") or "",
        "category": sub.get("category") or "", "media_type": "movie",
        "poster": "", "tmdb_title": "", "tmdb_id": _int(sub.get("tmdb_id"), 0),
        "year": "", "in_library": bool(comp.get("complete") or _int(comp.get("existing"), 0) > 0),
        "scan_error": bool(comp.get("scan_error")),
        "tmdb_date": "", "tmdb_kind": "", "tmdb_region": "",
        "tmdb_error": "", "digital_date": "", "physical_date": "",
        "theatrical_date": "",
    }


def _movie_effective(row, override, st, now):
    """按当前覆盖/设置/时间把电影报告行换算为生效发行信息与窗口状态。"""
    out = dict(row or {})
    override = str(override or "").strip()
    out["override"] = override
    if override:
        date, kind, region, source, error = override, "manual", "", "override", ""
    elif out.get("tmdb_date"):
        date = str(out.get("tmdb_date") or "")
        kind = str(out.get("tmdb_kind") or "")
        region = str(out.get("tmdb_region") or "")
        source, error = "tmdb", ""
    else:
        date, kind, region, source = "", "", "", ""
        error = str(out.get("tmdb_error") or "")
    out["release_date"] = date
    out["release_kind"] = kind
    out["release_region"] = region
    out["release_source"] = source
    out["source"] = source
    out["error"] = error
    out["release_label"] = _RELEASE_KIND_LABEL.get(kind, kind or "")
    mid = _parse_date(date) if date else None
    old_date = False
    if date and mid is None:
        try:
            datetime.date.fromisoformat(date)
            old_date = True  # 合法日期但本地 mktime 不支持（Python/平台差异下的 1970 前老片）
        except Exception:
            old_date = False
    delay_sec = int(_int(st.get("air_delay_hours"), 12) or 0) * 3600
    win_h = max(1, _int(st.get("air_window_hours"), 24) or 24)
    rel_ts = int(mid) + delay_sec if mid is not None else 0
    win_end = rel_ts + win_h * 3600 if rel_ts else 0
    out["release_ts"] = rel_ts
    out["window_hours"] = win_h
    out["window_end_ts"] = win_end
    out["release_at"] = _now_str(rel_ts) if rel_ts else (date + " 00:00:00" if old_date else "")
    out["window_end_at"] = _now_str(win_end) if win_end else (date + " 00:00:00" if old_date else "")
    if not rel_ts:
        state = "released" if old_date else "unknown"
    elif now < rel_ts:
        state = "pending"
    elif now < win_end:
        state = "window"
    else:
        state = "released"
    out["state"] = state
    out["state_label"] = _MOVIE_STATE_LABEL.get(state, state)
    return out


def _movie_row(sub, now, st, overrides):
    """只读采集单个电影订阅：库内是否已存在 + TMDB 发行日期 + 手动覆盖。"""
    sid = _int((sub or {}).get("id"), 0)
    name = str((sub or {}).get("name") or (sub or {}).get("keyword") or "")
    base = {
        "sid": sid, "fp": _sub_fp(sub), "name": name,
        "category": str((sub or {}).get("category") or ""),
        "media_type": "movie", "poster": "", "tmdb_title": "",
        "tmdb_id": _int((sub or {}).get("tmdb_id"), 0), "year": "",
        "in_library": False, "scan_error": False,
        "tmdb_date": "", "tmdb_kind": "", "tmdb_region": "", "tmdb_error": "",
        "digital_date": "", "physical_date": "", "theatrical_date": "",
    }
    detail = {}
    try:
        desc = substat.describe(sub)
        comp = (desc or {}).get("completion") or {}
        detail = (desc or {}).get("tmdb") or {}
        base["in_library"] = bool(comp.get("complete") or _int(comp.get("existing"), 0) > 0)
        base["scan_error"] = bool(comp.get("scan_error"))
    except Exception:
        base["scan_error"] = True
    if not isinstance(detail, dict):
        detail = {}
    base["poster"] = str(detail.get("poster") or "")
    base["tmdb_title"] = str(detail.get("title") or "")
    base["year"] = str(detail.get("year") or "")
    if _int(detail.get("id"), 0) > 0:
        base["tmdb_id"] = _int(detail.get("id"), 0)
    try:
        rel = tmdb.movie_release(name, base["tmdb_id"], regions=_MOVIE_REGIONS, now=now)
        if not isinstance(rel, dict):
            rel = {}
    except Exception as e:
        rel = {"ok": False, "error": str(e)}
    base["tmdb_date"] = str(rel.get("date") or "")
    base["tmdb_kind"] = str(rel.get("kind") or "")
    base["tmdb_region"] = str(rel.get("region") or "")
    base["digital_date"] = str(rel.get("digital_date") or "")
    base["physical_date"] = str(rel.get("physical_date") or "")
    base["theatrical_date"] = str(rel.get("theatrical_date") or "")
    if rel.get("ok") and base["tmdb_date"]:
        base["tmdb_error"] = ""
    elif rel.get("ok"):
        base["tmdb_error"] = "未收录发行日期"
    else:
        base["tmdb_error"] = str(rel.get("error") or "TMDB 发行日期获取失败")
    override = (overrides or {}).get(str(sid), "")
    return _movie_effective(base, override, st, now)


def movie_entry_for(sub, now=None):
    """订阅列表/详情展示用：按当前覆盖与时间实时重算电影发行信息。"""
    sub = sub or {}
    if str(sub.get("media_type") or "tv").strip().lower() != "movie":
        return None
    sid = _int(sub.get("id"), 0)
    if sid <= 0:
        return None
    st = get_settings()
    now = time.time() if now is None else float(now)
    override = get_movie_override(sid)
    row = None
    try:
        rep = load_report()
        entry = (rep.get("movies") or {}).get(str(sid)) if isinstance(rep, dict) else None
    except Exception:
        entry = None
    if isinstance(entry, dict):
        fp = str(entry.get("fp") or "")
        if not fp or fp == _sub_fp(sub):
            row = dict(entry)
    if row is None:
        if not override:
            return None
        row = _movie_synthetic_row(sub)
    return _movie_effective(row, override, st, now)


def _movie_state_at(entry, now):
    """按报告条目里的窗口时间戳与当前时间判定电影窗口状态。"""
    rel_ts = _int((entry or {}).get("release_ts"), 0)
    if rel_ts <= 0:
        return "unknown"
    win_end = _int((entry or {}).get("window_end_ts"), 0)
    if win_end <= 0:
        win_h = max(1, _int((entry or {}).get("window_hours"), 24) or 24)
        win_end = rel_ts + win_h * 3600
    if now < rel_ts:
        return "pending"
    if now < win_end:
        return "window"
    return "released"


def _fresh_movie_entry(sub, now, st):
    """取该电影订阅的新鲜报告条目；过期/错误/未知/指纹不符返回 None。

    无新鲜报告条目但订阅设有手动上映日期覆盖时，以覆盖实时合成条目，
    使新建/改名后的覆盖无需等待下一次日历刷新即可参与守卫与窗口轮询。
    """
    sid = _int((sub or {}).get("id"), 0)
    override = get_movie_override(sid)
    try:
        rep = load_report()
    except Exception:
        rep = None
    if isinstance(rep, dict) and rep:
        gen = float(rep.get("generated_ts") or 0) or _parse_ts(rep.get("generated_at"))
        max_age = max(1.0, float(st.get("refresh_hours") or 6) * 2.0) * 3600.0
        if gen and now - gen <= max_age:
            entry = (rep.get("movies") or {}).get(str(sid))
            if isinstance(entry, dict):
                fp = str(entry.get("fp") or "")
                if not fp or fp == _sub_fp(sub):
                    eff = _movie_effective(entry, override, st, now)
                    if eff.get("scan_error") or eff.get("error"):
                        return None
                    if _int(eff.get("release_ts"), 0) <= 0:
                        return None
                    return eff
    if not override:
        return None
    row = _movie_synthetic_row(sub)
    if row.get("scan_error"):
        return None
    eff = _movie_effective(row, override, st, now)
    if eff.get("scan_error") or eff.get("error"):
        return None
    if _int(eff.get("release_ts"), 0) <= 0:
        return None
    return eff


def report_view(rep=None, now=None):
    """返回按当前覆盖/设置/时间实时重算电影行的报告视图（不修改落盘文件）。"""
    try:
        if rep is None:
            rep = load_report()
        if not isinstance(rep, dict):
            return rep or {}
        movies = rep.get("movies")
        if not isinstance(movies, dict) or not movies:
            return rep
        st = get_settings()
        ovr = get_movie_overrides()
        now = time.time() if now is None else float(now)
        out = dict(rep)
        new_movies = {}
        counts = {"pending": 0, "window": 0, "released": 0, "unknown": 0}
        in_library = 0
        for sid, row in movies.items():
            if not isinstance(row, dict):
                continue
            eff = _movie_effective(row, ovr.get(str(sid), ""), st, now)
            new_movies[str(sid)] = eff
            state = str(eff.get("state") or "")
            counts[state if state in counts else "unknown"] += 1
            if eff.get("in_library"):
                in_library += 1
        out["movies"] = new_movies
        errors = []
        for e in rep.get("errors") or []:
            if isinstance(e, dict):
                try:
                    if str(int(e.get("sid") or 0)) in new_movies and e.get("sid"):
                        continue
                except Exception:
                    pass
            errors.append(e)
        for sid, eff in new_movies.items():
            try:
                sid_i = int(sid)
            except Exception:
                sid_i = sid
            if eff.get("error"):
                errors.append({"sid": sid_i, "name": eff.get("name") or "", "error": eff["error"]})
            if eff.get("scan_error"):
                errors.append({"sid": sid_i, "name": eff.get("name") or "", "error": "库内扫描失败"})
        out["errors"] = errors
        summary = dict(rep.get("summary") or {})
        summary.update({
            "errors": len(errors),
            "movies": len(new_movies),
            "movies_pending": counts["pending"],
            "movies_window": counts["window"],
            "movies_released": counts["released"],
            "movies_unknown": counts["unknown"],
            "movies_in_library": in_library,
        })
        out["summary"] = summary
        return out
    except Exception:
        return rep if isinstance(rep, dict) else {}


def _get_movie_wakes():
    """读取电影守卫预约的待上映唤醒：{sid字符串: 'YYYY-MM-DD HH:MM:SS'}。"""
    try:
        mt = os.path.getmtime(MOVIE_WAKES_FILE)
    except Exception:
        mt = None
    if (_WAKE_MEM["path"] == MOVIE_WAKES_FILE and _WAKE_MEM["mtime"] == mt
            and _WAKE_MEM["data"] is not None):
        return dict(_WAKE_MEM["data"])
    raw = _read_json(MOVIE_WAKES_FILE)
    out = {}
    if isinstance(raw, dict):
        for k, v in raw.items():
            ks = str(k or "").strip()
            if not ks.isdigit() or int(ks) <= 0:
                continue
            vs = str(v or "").strip()
            if vs:
                out[str(int(ks))] = vs
    _WAKE_MEM.update({"path": MOVIE_WAKES_FILE, "mtime": mt, "data": dict(out)})
    return out


def _remember_movie_wake(sid, wake):
    try:
        key = str(int(sid or 0))
    except Exception:
        return
    wake = str(wake or "").strip()
    if key == "0" or not wake:
        return
    with _WAKE_LOCK:
        cur = dict(_get_movie_wakes())
        if cur.get(key) == wake:
            return
        cur[key] = wake
        if _atomic_write(MOVIE_WAKES_FILE, cur):
            _WAKE_MEM.update({"path": None, "mtime": None, "data": None})


def _forget_movie_wake(sid):
    try:
        key = str(int(sid or 0))
    except Exception:
        return
    with _WAKE_LOCK:
        cur = dict(_get_movie_wakes())
        if key not in cur:
            return
        cur.pop(key, None)
        if _atomic_write(MOVIE_WAKES_FILE, cur):
            _WAKE_MEM.update({"path": None, "mtime": None, "data": None})


def is_movie_pending_wake(sub_or_sid, nr=None):
    """next_retry 是否正是电影守卫此前预约的待上映唤醒时刻。"""
    try:
        if isinstance(sub_or_sid, dict):
            sub = sub_or_sid
        else:
            sub = db.get_pan_sub(int(sub_or_sid or 0)) or {}
        sid = _int(sub.get("id"), 0)
        if sid <= 0:
            return False
        if nr is None:
            nr = str(sub.get("next_retry") or "")
        nr = str(nr or "")
        if not nr:
            return False
        return _get_movie_wakes().get(str(sid)) == nr
    except Exception:
        return False


def _pending_movie_wake(sub, now=None, st=None):
    """按当前报告/覆盖/设置计算待上映电影应预约的 next_retry；不适用返回 ""。"""
    try:
        st = st or get_settings()
        now = time.time() if now is None else float(now)
        sid = _int((sub or {}).get("id"), 0)
        if sid <= 0:
            return ""
        override = get_movie_override(sid)
        entry = None
        try:
            rep = load_report()
            entry = (rep.get("movies") or {}).get(str(sid)) if isinstance(rep, dict) else None
        except Exception:
            entry = None
        eff = None
        if isinstance(entry, dict):
            fp = str(entry.get("fp") or "")
            if not fp or fp == _sub_fp(sub):
                eff = _movie_effective(entry, override, st, now)
        if eff is None and override:
            row = _movie_synthetic_row(sub)
            if not row.get("scan_error"):
                eff = _movie_effective(row, override, st, now)
        if not eff or eff.get("scan_error") or eff.get("error"):
            return ""
        if _movie_state_at(eff, now) != "pending":
            return ""
        rel_ts = _int(eff.get("release_ts"), 0)
        return _now_str(rel_ts) if rel_ts else ""
    except Exception:
        return ""


def clear_pending_movie_wake(sub_or_sid, now=None, st=None, nr=None):
    """若电影订阅的 next_retry 是守卫预约的待上映唤醒时刻，则清空以便重新排程。"""
    try:
        if isinstance(sub_or_sid, dict):
            sub = sub_or_sid
        else:
            sub = db.get_pan_sub(int(sub_or_sid or 0)) or {}
        sid = _int(sub.get("id"), 0)
        if sid <= 0:
            return False
        if str(sub.get("media_type") or "").strip().lower() != "movie":
            return False
        nr = str(nr if nr is not None else (sub.get("next_retry") or ""))
        if not nr:
            return False
        by_marker = _get_movie_wakes().get(str(sid)) == nr
        by_calc = False
        if not by_marker:
            wake = _pending_movie_wake(sub, now, st)
            by_calc = bool(wake and wake == nr)
        if not (by_marker or by_calc):
            return False
        db.set_pan_sched(sid, next_retry="")
        _forget_movie_wake(sid)
        return True
    except Exception:
        return False


def _resync_pending_movie_wakes(old_st, now=None):
    try:
        subs = db.list_pan_subs()
    except Exception:
        return
    for s in subs or []:
        try:
            clear_pending_movie_wake(s, now=now, st=old_st)
        except Exception:
            pass


def _notify_movie_window(sub, entry, now=None):
    """上映窗口开始通知（同一订阅同一发行日只发一次）。"""
    sid = _int((sub or {}).get("id"), 0)
    rdate = str((entry or {}).get("release_date") or "")
    if sid <= 0 or not rdate:
        return False
    try:
        if not _mark_movie_notified(sid, rdate):
            return False
    except Exception:
        pass
    name = str((sub or {}).get("name") or (sub or {}).get("keyword") or "")
    label = str((entry or {}).get("release_label") or "发行")
    region = str((entry or {}).get("release_region") or "")
    detail = "《%s》已进入上映窗口：%s %s%s，开始自动加密轮询补全。" % (
        name, label, rdate, ("（地区 %s）" % region) if region else "")
    try:
        from services import notify as _notify
        _notify.send_task(
            "movie", name, detail,
            title_suffix="（上映窗口开始）",
            stats=[("发行日期", rdate), ("类型", label),
                   ("窗口至", str((entry or {}).get("window_end_at") or "—"))],
            poster=str((entry or {}).get("poster") or ""))
    except Exception:
        pass
    try:
        db.add_notif("info", "电影进入上映窗口 · %s（%s %s）" % (name, label, rdate),
                     kind="pan_movie", target=name)
    except Exception:
        pass
    return True


def movie_sched_override(sub, now=None):
    """电影上映窗口调度门控：返回 (due, reason) 或 None（交回常规调度）。

    - 待上映：休眠并把 next_retry 预约到窗口起点（发行日 + air_delay_hours）；
    - 窗口期：窗口开始立即运行一次（并发通知），其后按 air_poll_minutes 加密轮询；
    - 已发行 / 未知 / 已入库 / 报告过期或失败 / 关闭 / 合法 cron：返回 None 沿用旧逻辑。
    """
    st = get_settings()
    if not st.get("enabled") or not st.get("movie_enabled"):
        return None
    sub = sub or {}
    if str(sub.get("media_type") or "tv").strip().lower() != "movie":
        return None
    cron = str(sub.get("cron") or "").strip()
    if cron:
        try:
            from services import schedule as _schedule
            if _schedule.cron_valid(cron):
                return None
        except Exception:
            pass
    now = time.time() if now is None else float(now)
    entry = _fresh_movie_entry(sub, now, st)
    if entry is None:
        return None
    if entry.get("in_library"):
        return None
    sid = _int(sub.get("id"), 0)
    if not sid:
        return None
    state = _movie_state_at(entry, now)
    rel_ts = _int(entry.get("release_ts"), 0)
    if state == "pending":
        wake_str = _now_str(rel_ts)
        if str(sub.get("next_retry") or "") != wake_str:
            try:
                db.set_pan_sched(sid, next_retry=wake_str)
            except Exception:
                pass
        _remember_movie_wake(sid, wake_str)
        return False, "待上映休眠"
    if state == "window":
        base_h = _int(sub.get("interval_hours"), 3) or 3
        base_s = max(1, base_h) * 3600.0
        poll = max(60, _int(st.get("air_poll_minutes"), 60) * 60)
        poll = min(float(poll), base_s)
        last = _last_run_ts(sub)
        if not last:
            _notify_movie_window(sub, entry, now)
            return True, "上映窗口开始"
        _notified = _notify_movie_window(sub, entry, now)
        if now - last >= poll:
            return True, "上映窗口轮询"
        if _notified:
            return True, "上映窗口开始"
        return False, "上映窗口未到期"
    return None


def movie_retry_ts(sub, now=None, default_hours=12):
    """电影 no_source 等退避的重试时间：待上映预约窗口起点，窗口内缩短为轮询。"""
    now = time.time() if now is None else float(now)
    try:
        hrs = max(1, int(default_hours or 12))
    except Exception:
        hrs = 12
    base = now + hrs * 3600.0
    try:
        st = get_settings()
    except Exception:
        return base
    if not st.get("enabled") or not st.get("movie_enabled"):
        return base
    if str((sub or {}).get("media_type") or "tv").strip().lower() != "movie":
        return base
    entry = _fresh_movie_entry(sub, now, st)
    if entry is None or entry.get("in_library"):
        return base
    state = _movie_state_at(entry, now)
    rel_ts = _int(entry.get("release_ts"), 0)
    if state == "pending" and rel_ts > now:
        return float(rel_ts)
    if state == "window":
        base_s = max(1, _int((sub or {}).get("interval_hours"), 3) or 3) * 3600.0
        poll = max(60, _int(st.get("air_poll_minutes"), 60) * 60)
        poll = min(float(poll), base_s)
        cand = min(base, now + poll)
        win_end = _int(entry.get("window_end_ts"), 0)
        if win_end <= 0:
            win_h = max(1, _int(entry.get("window_hours"), 24) or 24)
            win_end = rel_ts + win_h * 3600
        if win_end > now:
            cand = min(cand, float(win_end))
        return max(cand, now + 60.0)
    return base


def build_report(subs=None, now=None, progress=None):
    """只读扫描订阅，生成追更日历报告（不落盘，调用方决定保存）。"""
    now = time.time() if now is None else float(now)
    st = get_settings()
    today = time.strftime("%Y-%m-%d", time.localtime(now))
    delay_sec = int(st.get("air_delay_hours") or 0) * 3600
    overdue_sec = int(st.get("overdue_hours") or 24) * 3600
    cal_days = max(1, int(st.get("calendar_days") or 14))
    lookahead_days = max(cal_days, 60)

    if subs is None:
        try:
            subs = db.list_pan_subs()
        except Exception:
            subs = []
    subs = list(subs or [])

    subs_map = {}
    day_items = {}
    all_missing = []
    all_overdue = []
    errors = []
    total_sched_items = 0
    week_pending = 0
    next_air = None

    try:
        base_day = datetime.date.fromisoformat(today)
    except Exception:
        base_day = datetime.date.today()

    for idx, sub in enumerate(subs):
        if not sub.get("enabled") or _int(sub.get("archived"), 0):
            continue
        if str(sub.get("media_type") or "tv").lower() == "movie":
            continue
        sid = _int(sub.get("id"), 0)
        name = str(sub.get("name") or sub.get("keyword") or "")
        if progress:
            try:
                progress("追更日历：%s（%d/%d）" % (name, idx + 1, len(subs)))
            except Exception:
                pass
        row = {
            "sid": sid,
            "fp": _sub_fp(sub),
            "name": name,
            "category": str(sub.get("category") or ""),
            "poster": "",
            "tmdb_title": "",
            "season": _int(sub.get("season"), 0),
            "error": "",
            "scan_error": False,
            "strm_ok": True,
            "missing_now": 0,
            "overdue_now": 0,
            "missing_total": 0,
            "episode_count": 0,
            "next_air_ts": 0,
            "sched": [],
            "sched_truncated": False,
        }
        subs_map[str(sid)] = row
        try:
            detail = tmdb.details(name, "tv", _int(sub.get("tmdb_id"), 0))
        except Exception:
            detail = {}
        if not detail or str(detail.get("media_type") or "tv").lower() != "tv":
            row["error"] = "TMDB 未匹配"
            errors.append({"sid": sid, "name": name, "error": row["error"]})
            continue
        row["poster"] = str(detail.get("poster") or "")
        row["tmdb_title"] = str(detail.get("title") or "")
        tv_id = _int(detail.get("id"), 0) or _int(sub.get("tmdb_id"), 0)
        if tv_id <= 0:
            row["error"] = "TMDB 条目缺少 id"
            errors.append({"sid": sid, "name": name, "error": row["error"]})
            continue

        # 库内已有集：复用 substat 的 strm / 123 扫描与缓存；失败时只展示排期不做缺集判定
        existing = set()
        desc_seasons = []
        try:
            desc = substat.describe(sub)
            comp = (desc or {}).get("completion") or {}
            row["scan_error"] = bool(comp.get("scan_error"))
            if "strm_ok" in comp:
                row["strm_ok"] = bool(comp.get("strm_ok"))
            desc_seasons = (desc or {}).get("seasons") or []
            for sr in desc_seasons:
                sn = _int(sr.get("season_number"), 0)
                for ep in sr.get("episodes") or []:
                    if ep.get("existing"):
                        existing.add((sn, _int(ep.get("episode_number"), 0)))
        except Exception as e:
            row["scan_error"] = True
            log.warn("release_calendar.describe", "%s: %s" % (name, e))
        if row["scan_error"]:
            errors.append({"sid": sid, "name": name, "error": "库内扫描失败"})

        desc_by_sn = {}
        for sr in desc_seasons:
            sn = _int(sr.get("season_number"), 0)
            if sn > 0:
                desc_by_sn[sn] = sr

        eff_seasons, sm_counts = _effective_seasons(sub, detail)
        eff_detail = dict(detail)
        eff_detail["seasons"] = eff_seasons
        picked = _pick_seasons(eff_detail, row["season"], today, lookahead_days)
        if sm_counts and row["season"] <= 0:
            have = {sn for sn, _ in picked}
            for s in eff_seasons:
                sn = _int(s.get("season_number"), 0)
                if sn in sm_counts and sn not in have:
                    picked.append((sn, s))
                    have.add(sn)
        picked.sort(key=lambda x: _int(x[0], 0))
        epsrc = _CalendarEpisodes(tv_id, detail, eff_seasons)

        tmdb_fail = False
        seen_pairs = set()
        for sn, _sd in picked:
            mapped = epsrc.episodes_for(sn)
            if epsrc.failed(sn):
                tmdb_fail = True
            drow = desc_by_sn.get(sn)
            expected_nums = set()
            expected_max = 0
            if drow is not None:
                for e in drow.get("episodes") or []:
                    n = _int(e.get("episode_number"), 0)
                    if n > 0:
                        expected_nums.add(n)
                expected_max = max(expected_nums) if expected_nums else 0
            meta_total = epsrc.meta_total(sn)
            # 最新季被 _cap_unaired 裁短（或整季未开播）时，允许紧接已播集之后的未来集；
            # season_map / 季结构覆盖显式指定的集数边界不向后延伸。
            allow_extra = (sn not in sm_counts and drow is not None
                           and meta_total > expected_max)
            future_slots = set()
            if allow_extra:
                next_need = expected_max + 1
                for ep, e in sorted(mapped, key=lambda x: x[0]):
                    if ep < next_need:
                        continue
                    if ep != next_need:
                        break
                    ad0 = str(e.get("air_date") or "").strip()[:10]
                    mid0 = _parse_date(ad0)
                    if mid0 is None or int(mid0) + delay_sec <= now:
                        break
                    future_slots.add(ep)
                    next_need += 1
            for ep, e in sorted(mapped, key=lambda x: x[0]):
                if ep <= 0:
                    continue
                ad = str(e.get("air_date") or "").strip()[:10]
                mid = _parse_date(ad)
                if mid is None:
                    # 未定档/占位集（无 air_date）：不计入日历与开播调度；
                    # 不加入 seen_pairs，若库内确实缺该集由下方旧季/缺期分支补记。
                    continue
                air_ts = int(mid) + delay_sec
                if row["scan_error"]:
                    allowed = True
                elif drow is not None:
                    allowed = (ep in expected_nums) or (ep in future_slots)
                else:
                    # describe 未纳入的季（如尚未开播）：只展示未来集，不计缺集
                    allowed = air_ts > now
                if not allowed:
                    continue
                seen_pairs.add((sn, ep))
                exists = (sn, ep) in existing
                if exists:
                    state = "acquired"
                elif row["scan_error"]:
                    state = "unknown"
                elif air_ts <= now:
                    state = "missing"
                else:
                    state = "upcoming"
                label = "S%02dE%02d" % (sn, ep)
                item = _item_base(sid, row, sn, ep, label, str(e.get("name") or ""))
                item.update({"air_date": ad, "air_ts": air_ts, "existing": exists,
                             "state": state, "overdue": False, "late_hours": 0})
                row["episode_count"] += 1
                if state == "missing":
                    late = max(0, int(now - air_ts))
                    item["late_hours"] = late // 3600
                    item["overdue"] = late > overdue_sec
                    row["missing_now"] += 1
                    all_missing.append(item)
                    if item["overdue"]:
                        row["overdue_now"] += 1
                        all_overdue.append(item)
                if not exists and not row["scan_error"]:
                    row["sched"].append({"sn": sn, "ep": ep, "air_ts": air_ts})
                    total_sched_items += 1
                    if air_ts > now:
                        if row["next_air_ts"] <= 0 or air_ts < row["next_air_ts"]:
                            row["next_air_ts"] = air_ts
                        if next_air is None or air_ts < next_air["ts"]:
                            next_air = {"ts": air_ts, "name": name, "label": label,
                                        "sid": sid, "air_date": ad}
                d_off = _date_diff(ad, today)
                if d_off is not None and 0 <= d_off < 7 and state != "acquired":
                    week_pending += 1
                if d_off is not None and 0 <= d_off < cal_days:
                    day_items.setdefault(ad, []).append(item)
        # 全季订阅中未纳入本轮排期的旧季缺集（例如多季老剧的 S01 缺集）：
        # 不拉取它们的播出日期，也不允许休眠时忽略它们。
        if not row["scan_error"]:
            for sr in desc_seasons:
                sn = _int(sr.get("season_number"), 0)
                for ep in sr.get("episodes") or []:
                    if ep.get("existing"):
                        continue
                    key = (sn, _int(ep.get("episode_number"), 0))
                    if key in seen_pairs:
                        continue
                    seen_pairs.add(key)
                    label = "S%02dE%02d" % (sn, key[1])
                    item = _item_base(sid, row, sn, key[1], label, "")
                    item.update({"air_date": "", "air_ts": 0, "existing": False,
                                 "state": "missing", "overdue": False, "late_hours": 0,
                                 "undated": True})
                    row["missing_now"] += 1
                    all_missing.append(item)
        if tmdb_fail:
            # 任一入选季拉取失败即视为排期不完整：错误记到行上，调度器回退常规间隔
            row["error"] = "TMDB 分集获取失败"
            errors.append({"sid": sid, "name": name, "error": row["error"]})
        row["missing_total"] = row["missing_now"]

        row["sched"].sort(key=lambda x: (x["air_ts"], x["sn"], x["ep"]))
        if len(row["sched"]) > _MAX_SCHED:
            row["sched"] = row["sched"][:_MAX_SCHED]
            row["sched_truncated"] = True

    movie_rows = {}
    movie_pending = 0
    movie_window = 0
    movie_released = 0
    movie_unknown = 0
    movie_in_library = 0
    overrides = get_movie_overrides()
    for idx, sub in enumerate(subs):
        if not sub.get("enabled") or _int(sub.get("archived"), 0):
            continue
        if str(sub.get("media_type") or "tv").lower() != "movie":
            continue
        sid = _int(sub.get("id"), 0)
        name = str(sub.get("name") or sub.get("keyword") or "")
        if progress:
            try:
                progress("待上映电影：%s（%d/%d）" % (name, idx + 1, len(subs)))
            except Exception:
                pass
        row = _movie_row(sub, now, st, overrides)
        movie_rows[str(sid)] = row
        if row.get("error"):
            errors.append({"sid": sid, "name": name, "error": row["error"]})
        if row.get("scan_error"):
            errors.append({"sid": sid, "name": name, "error": "库内扫描失败"})
        state = str(row.get("state") or "")
        if state == "pending":
            movie_pending += 1
        elif state == "window":
            movie_window += 1
        elif state == "released":
            movie_released += 1
        else:
            movie_unknown += 1
        if row.get("in_library"):
            movie_in_library += 1

    days = []
    for i in range(cal_days):
        d = base_day + datetime.timedelta(days=i)
        ds = d.isoformat()
        its = day_items.get(ds, [])
        its.sort(key=lambda x: (x.get("air_ts") or 0, x.get("name") or "", x.get("episode") or 0))
        days.append({
            "date": ds,
            "weekday": _WEEKDAYS[d.weekday()],
            "is_today": i == 0,
            "items": its,
        })

    all_missing.sort(key=lambda x: (-(x.get("air_ts") or 0), x.get("name") or ""))
    all_overdue.sort(key=lambda x: (-(x.get("air_ts") or 0), x.get("name") or ""))

    matched = sum(1 for r in subs_map.values() if not r.get("error"))
    considered = len(subs_map)
    today_row = days[0] if days else {"items": []}
    summary = {
        "subs": considered,
        "matched": matched,
        "errors": len(errors),
        "today": len(today_row.get("items") or []),
        "today_pending": sum(1 for x in (today_row.get("items") or []) if x.get("state") != "acquired"),
        "week": week_pending,
        "missing": len(all_missing),
        "overdue": len(all_overdue),
        "next_air": next_air,
        "movies": len(movie_rows),
        "movies_pending": movie_pending,
        "movies_window": movie_window,
        "movies_released": movie_released,
        "movies_unknown": movie_unknown,
        "movies_in_library": movie_in_library,
    }
    return {
        "ok": True,
        "version": 1,
        "generated_at": _now_str(now),
        "generated_ts": int(now),
        "today": today,
        "days": days,
        "missing": all_missing[:_MAX_MISSING_LIST],
        "overdue": all_overdue[:_MAX_MISSING_LIST],
        "missing_truncated": len(all_missing) > _MAX_MISSING_LIST,
        "overdue_truncated": len(all_overdue) > _MAX_MISSING_LIST,
        "subs": subs_map,
        "movies": movie_rows,
        "errors": errors,
        "summary": summary,
    }


# ── 后台刷新任务 ────────────────────────────────────────────────────────────
def _job_running_locked():
    if not _JOB.get("running"):
        return False, 0
    jid = _int(_JOB.get("jid"), 0)
    t0 = float(_JOB.get("started") or 0)
    if time.time() - t0 > 4 * 3600:
        return False, 0
    if not jid:
        return True, 0
    try:
        j = db.get_job(jid)
    except Exception:
        return True, jid
    if j and str(j.get("status") or "") == "running":
        return True, jid
    return False, 0


def refresh_running():
    with _JOB_LK:
        return _job_running_locked()


def _job_finish(jid, status, msg, detail=None):
    """写终态任务状态；短暂重试一次，避免偶发 SQLite 锁让任务行悬挂在 running。"""
    if not jid:
        return
    for attempt in range(2):
        try:
            db.update_job(jid, status, msg, detail)
            return
        except Exception:
            if attempt == 0:
                time.sleep(0.2)


def start_refresh_job(source="manual"):
    """启动后台日历刷新；已在运行则返回现有 job id。"""
    with _JOB_LK:
        running, jid = _job_running_locked()
        if running:
            return jid
        try:
            jid = db.add_job("calendar", "追更日历", "running",
                             "正在生成追更日历…" if source != "scheduled" else "定时刷新追更日历…")
        except Exception:
            jid = 0
        _JOB["jid"] = int(jid or 0)
        _JOB["started"] = time.time()
        _JOB["running"] = True

    def _run():
        try:
            def _prog(msg):
                if jid:
                    try:
                        db.update_job(jid, "running", msg)
                    except Exception:
                        pass
            rep = build_report(progress=_prog)
            if not save_report(rep):
                raise RuntimeError("写入追更日历报告失败")
            _LAST_FAIL["ts"] = 0.0
            sm = rep.get("summary") or {}
            msg = "追更日历已更新：%d 条订阅，今日播出 %d，未来 7 日 %d，缺集 %d（逾期 %d），异常 %d" % (
                sm.get("matched", 0), sm.get("today", 0), sm.get("week", 0),
                sm.get("missing", 0), sm.get("overdue", 0), sm.get("errors", 0))
            _job_finish(jid, "done", msg, {"summary": sm})
        except Exception as e:
            log.err("release_calendar.job", e)
            _LAST_FAIL["ts"] = time.time()
            _job_finish(jid, "fail", "追更日历生成失败：%s" % e)
        finally:
            with _JOB_LK:
                if _int(_JOB.get("jid"), 0) == _int(jid, 0):
                    _JOB["jid"] = 0
                    _JOB["started"] = 0.0
                    _JOB["running"] = False

    try:
        threading.Thread(target=_run, name="release-calendar", daemon=True).start()
    except Exception as e:
        log.err("release_calendar.thread", e)
        _LAST_FAIL["ts"] = time.time()
        _job_finish(jid, "fail", "追更日历任务启动失败：%s" % e)
        with _JOB_LK:
            if _int(_JOB.get("jid"), 0) == _int(jid, 0):
                _JOB["jid"] = 0
                _JOB["started"] = 0.0
                _JOB["running"] = False
    return jid


def maybe_refresh(now=None):
    """调度器每 tick 调用：启用且报告过期时触发后台刷新。"""
    st = get_settings()
    if not st.get("enabled"):
        return {"ran": False, "reason": "disabled"}
    now = time.time() if now is None else float(now)
    if now - float(_LAST_FAIL.get("ts") or 0) < 300:
        return {"ran": False, "reason": "failed_backoff"}
    rep = load_report()
    gen = float(rep.get("generated_ts") or 0) or _parse_ts(rep.get("generated_at"))
    interval = max(1, _int(st.get("refresh_hours"), 6)) * 3600
    if gen and now - gen < interval:
        return {"ran": False, "reason": "not_due"}
    running, jid = refresh_running()
    if running:
        return {"ran": False, "reason": "running", "job": jid}
    jid = start_refresh_job(source="scheduled")
    return {"ran": True, "job": jid}


# ── 调度器 / 转存退避接口 ───────────────────────────────────────────────────
def _last_run_ts(sub):
    lr = (sub or {}).get("last_run")
    if not lr:
        return 0.0
    try:
        return time.mktime(time.strptime(str(lr), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


def _fresh_entry(sub, now, st):
    """取该订阅的新鲜调度条目；过期、扫描失败、截断或未知返回 (None, None)。"""
    rep = load_report()
    if not rep:
        return None, None
    gen = float(rep.get("generated_ts") or 0) or _parse_ts(rep.get("generated_at"))
    if not gen:
        return None, None
    max_age = max(1.0, float(st.get("refresh_hours") or 6) * 2.0) * 3600.0
    if now - gen > max_age:
        return None, None
    sid = _int((sub or {}).get("id"), 0)
    entry = (rep.get("subs") or {}).get(str(sid))
    if not isinstance(entry, dict):
        return None, None
    # 报告条目必须仍属于当前订阅（改名/换 TMDB/换季/改季映射后旧条目失效）
    fp = str(entry.get("fp") or "")
    if fp and fp != _sub_fp(sub):
        return None, None
    if entry.get("scan_error") or entry.get("error") or entry.get("sched_truncated"):
        return None, None
    if _int(entry.get("episode_count"), 0) <= 0:
        return None, None
    return entry, rep


def _sched_list(entry):
    out = []
    for x in (entry or {}).get("sched") or []:
        if not isinstance(x, dict):
            continue
        try:
            out.append((int(x.get("air_ts") or 0), int(x.get("sn") or 0), int(x.get("ep") or 0)))
        except Exception:
            continue
    return out


def sched_override(sub, now=None):
    """调度器覆盖判定：返回 (due, reason)，或 None 表示沿用既有 is_due / 间隔逻辑。

    规则（仅对启用的剧集订阅、未配置合法 cron、且日历报告新鲜有效时生效）：
    - 开播窗口内（air_ts <= now < air_ts + air_window_hours）：窗口开始时若上次运行
      早于窗口起点则立即到期，其后按 min(air_poll_minutes, 基础间隔) 加密轮询；
    - 窗口外仍有已播缺集：返回 None，交回常规间隔与失败退避；
    - 无已播缺集且开启休眠：距下次开播尚远时不按间隔空转；到开播时刻运行一次；
      距下次开播超过 max_hibernate_hours 时按该上限巡检；无下一集时短暂休眠
      （不超过 2×refresh_hours，最少 6h）等待后台刷新。
    """
    st = get_settings()
    if not st.get("enabled"):
        return None
    sub = sub or {}
    if str(sub.get("media_type") or "tv").lower() == "movie":
        return movie_sched_override(sub, now)
    cron = str(sub.get("cron") or "").strip()
    if cron:
        try:
            from services import schedule as _schedule
            if _schedule.cron_valid(cron):
                return None
        except Exception:
            pass
    now = time.time() if now is None else float(now)
    entry, _rep = _fresh_entry(sub, now, st)
    if entry is None:
        return None
    sid = _int(sub.get("id"), 0)
    if not sid:
        return None
    base_h = _int(sub.get("interval_hours"), 3) or 3
    base_s = max(1, base_h) * 3600.0
    last = _last_run_ts(sub)
    if not last:
        return True, "首次运行"
    win = max(1, _int(st.get("air_window_hours"), 24)) * 3600
    poll = max(60, _int(st.get("air_poll_minutes"), 60) * 60)
    poll = min(float(poll), base_s)
    sched = _sched_list(entry)
    missing = [x for x in sched if x[0] <= now]
    active = [x for x in missing if x[0] + win > now]
    if active:
        ws = min(x[0] for x in active)
        if last < ws:
            return True, "开播窗口开始"
        if now - last >= poll:
            return True, "开播窗口轮询"
        return False, "开播窗口未到期"
    if missing or _int(entry.get("missing_total"), 0) > 0:
        return None
    # 库内齐全但本地 strm 未生成（strm_ok=false）：交回常规调度，让 A-08 补 strm 路径运行
    if entry.get("strm_ok") is False:
        return None
    if not st.get("hibernate"):
        return None
    # 订阅处于失败/待处理状态时不禁用：交回常规调度与失败退避
    last_status = str(sub.get("last_status") or "").strip().lower()
    if _int(sub.get("fail_count"), 0) > 0 or last_status in (
            "fail", "error", "timeout", "sourceerror", "infra", "pending"):
        return None
    upcoming = [x[0] for x in sched if x[0] > now]
    nxt = min(upcoming) if upcoming else 0
    max_hib_s = max(1, _int(st.get("max_hibernate_hours"), 168)) * 3600.0
    if nxt:
        if now < nxt:
            if now - last >= max(base_s, max_hib_s):
                return True, "休眠巡检"
            return False, "停更休眠"
        if last < nxt:
            return True, "开播到期"
        return None
    idle_h = max(1.0, min(float(_int(st.get("max_hibernate_hours"), 168)),
                          max(6.0, float(_int(st.get("refresh_hours"), 6) * 2))))
    if now - last >= max(base_s, idle_h * 3600.0):
        return True, "休眠巡检"
    return False, "停更休眠"


def retry_ts(sub, now=None, default_hours=12):
    """no_source / no_episode 退避的重试时间戳。

    默认 now + default_hours 小时；若开播窗口正在进行则缩短为下一次窗口轮询，
    若即将开播（早于默认退避）则提前到开播可检索时刻，避免 12h 退避跨过开播窗口。
    """
    now = time.time() if now is None else float(now)
    try:
        hrs = max(1, int(default_hours or 12))
    except Exception:
        hrs = 12
    base = now + hrs * 3600.0
    try:
        st = get_settings()
    except Exception:
        return base
    if not st.get("enabled"):
        return base
    if str((sub or {}).get("media_type") or "tv").strip().lower() == "movie":
        return movie_retry_ts(sub, now, default_hours)
    entry, _rep = _fresh_entry(sub, now, st)
    if entry is None:
        return base
    win = max(1, _int(st.get("air_window_hours"), 24)) * 3600
    poll = max(60, _int(st.get("air_poll_minutes"), 60) * 60)
    base_s = max(1, _int((sub or {}).get("interval_hours"), 3) or 3) * 3600.0
    poll = min(float(poll), base_s)
    sched = _sched_list(entry)
    missing = [x for x in sched if x[0] <= now]
    active = [x for x in missing if x[0] + win > now]
    cand = base
    if active:
        cand = min(cand, now + poll)
    else:
        upcoming = [x[0] for x in sched if x[0] > now]
        if upcoming:
            cand = min(cand, float(min(upcoming)))
    return max(cand, now + 60.0)

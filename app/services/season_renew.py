"""上下季自动续订（v2.48.0）。

防止提前归档 + 自动创建下一季订阅：

- 锁定季订阅（season > 0）补齐后，结合完整 TMDB 季表判断后续季：
  * 存在有效下一季且尚未覆盖时，复制原订阅配置自动创建下一季订阅；
  * 下一季订阅已存在（同剧同季，任意状态）或已有启用的全部季订阅覆盖时，
    不重复创建，允许归档当前季；
  * 无后续季但剧集仍在连载（Returning Series / In Production / Planned /
    Pilot 等非 Ended/Canceled 状态）时暂缓归档，等待下一季公布；
  * 剧集已完结/取消且无后续季时正常归档。
- 全部季订阅（season == 0）不创建下一季订阅；只要仍有未播集、未开播季或
  剧集仍在连载就暂缓归档，直到真正完结再归档。
- 设置原子写入 DATA_DIR/season_renew_settings.json，可在设置页开关。

任务完成后的归档入口在 transfer._auto_archive；本模块只做评估、按需创建
订阅与通知，不改动 123 云盘文件。
"""
import json
import os
import tempfile
import threading
import time

from core import config, db, log
from core.state import DATA_DIR
from services import notify, tmdb

SETTINGS_FILE = os.path.join(DATA_DIR, "season_renew_settings.json")

DEFAULT_SETTINGS = {
    "enabled": True,
    "auto_create_next": True,
    "prevent_early_archive": True,
}
_BOOL_KEYS = ("enabled", "auto_create_next", "prevent_early_archive")
_SET_MEM = {"path": None, "mtime": None, "data": None}
_CREATE_LOCK = threading.Lock()
_ENDED_STATUSES = ("ended", "canceled", "cancelled")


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
                                   prefix=".season_renew.", suffix=".tmp")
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
        try:
            log.err("season_renew.write", e, path)
        except Exception:
            pass
        return False


# ── 设置 ────────────────────────────────────────────────────────────────────
def _normalize_settings(raw):
    out = dict(DEFAULT_SETTINGS)
    if not isinstance(raw, dict):
        return out
    for k in _BOOL_KEYS:
        if k in raw:
            out[k] = _flag(raw.get(k))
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
        else:
            return cur, "不支持的设置项：%s" % key
    if not _atomic_write(SETTINGS_FILE, out):
        return cur, "写入设置失败"
    _SET_MEM.update({"path": None, "mtime": None, "data": None})
    return out, ""


# ── 剧集 / 季结构判定 ───────────────────────────────────────────────────────
def _is_tv(sub):
    return str((sub or {}).get("media_type") or "tv").strip().lower() != "movie"


def _show_tokens(row, detail=None):
    """剧集归一化名称集合：订阅的 name/keyword + TMDB 的 title/original_title。"""
    try:
        from services import episode_numbering as _numbering
    except Exception:
        return set()
    names = [(row or {}).get("name"), (row or {}).get("keyword")]
    if detail:
        names += [detail.get("title"), detail.get("original_title")]
    out = set()
    for n in names:
        try:
            k = _numbering.show_norm(n)
        except Exception:
            k = ""
        if k:
            out.add(k)
    return out


def _show_matches(sub, other, detail=None):
    """判断两条订阅是否同一剧集。

    优先 tmdb_id：双方都有 id 时按 id 精确比较（避免同名翻拍被误认）；
    任一方缺 id 时回退归一化片名/关键词交集。
    """
    ta = _int((sub or {}).get("tmdb_id"), 0)
    tb = _int((other or {}).get("tmdb_id"), 0)
    tid = ta or _int((detail or {}).get("id"), 0)
    if tid > 0 and tb > 0:
        return tid == tb
    # 双方/任一方缺 tmdb_id 时，回退当前剧名（含 TMDB 标题）与候选订阅名/关键词的归一化交集。
    return bool(_show_tokens(sub, detail) & _show_tokens(other))


def _effective_seasons(sub, detail):
    """订阅有效季列表：叠加 season_map（与 substat / 追更日历同一套规则）。"""
    try:
        from services import release_calendar as _cal
        eff, _sm = _cal.effective_seasons(sub, detail)
        return eff
    except Exception:
        out = []
        for s in (detail or {}).get("seasons") or []:
            if isinstance(s, dict) and _int(s.get("season_number"), 0) > 0:
                out.append(dict(s))
        out.sort(key=lambda x: _int(x.get("season_number"), 0))
        return out


def _season_air_date(s):
    return str((s or {}).get("air_date") or "").strip()[:10]


def _season_pending(s, today):
    """该季是否仍有未播内容：未来开播日，或 TMDB 标记的未播集数。"""
    ad = _season_air_date(s)
    if ad and ad > today:
        return True
    if _int((s or {}).get("_unaired"), 0) > 0:
        return True
    return False


def _season_meaningful(s):
    """是否是已公布的有效季。

    排除 TMDB 空占位季（无日期、0 集，或被 _cap_unaired 裁到 0 集且仅 1 个
    占位集）；保留无开播日但已公布多集（_season_total/_unaired > 1）的下一季。
    """
    if _season_air_date(s):
        return True
    if _int((s or {}).get("episode_count"), 0) > 0:
        return True
    if _int((s or {}).get("_season_total"), 0) > 1:
        return True
    return _int((s or {}).get("_unaired"), 0) > 1


def _season_not_started(s, today):
    ad = _season_air_date(s)
    if ad and ad > today:
        return True
    return _int((s or {}).get("episode_count"), 0) <= 0


def _assess(sub, detail, today):
    """根据完整季表（不是 substat 裁剪后的已开播季）评估当前订阅的续订状态。"""
    want = _int((sub or {}).get("season"), 0)
    eff = _effective_seasons(sub, detail)
    status = str((detail or {}).get("status") or "").strip().lower()
    ended = status in _ENDED_STATUSES
    ongoing = bool(status) and not ended
    pending = []
    for s in eff:
        sn = _int(s.get("season_number"), 0)
        if sn > 0 and _season_pending(s, today):
            pending.append(sn)
    pending = sorted(set(pending))
    info = {
        "want_season": want,
        "status": status,
        "ongoing": ongoing,
        "ended": ended,
        "pending_seasons": pending,
        "current_pending": False,
        "next_season": 0,
        "next_obj": None,
    }
    if want <= 0:
        return info
    cur = next((s for s in eff if _int(s.get("season_number"), 0) == want), None)
    info["current_pending"] = bool(cur and _season_pending(cur, today))
    candidates = []
    for s in eff:
        sn = _int(s.get("season_number"), 0)
        if sn > want and _season_meaningful(s):
            candidates.append((sn, s))
    candidates.sort(key=lambda x: x[0])
    if candidates:
        info["next_season"] = candidates[0][0]
        info["next_obj"] = candidates[0][1]
    return info


# ── 下一季订阅 ──────────────────────────────────────────────────────────────
def _find_covering(subs, sub, detail, next_sn):
    """查找已存在的下一季订阅与启用的全部季订阅；返回 (next_row, all_season_row)。"""
    cur_id = _int((sub or {}).get("id"), 0)
    existing = None
    all_active = None
    for r in subs or []:
        if _int(r.get("id"), 0) == cur_id:
            continue
        if not _is_tv(r):
            continue
        if not _show_matches(sub, r, detail):
            continue
        rs = _int(r.get("season"), 0)
        if rs == int(next_sn) and existing is None:
            existing = r
        elif (rs == 0 and _int(r.get("enabled"), 0)
              and not _int(r.get("archived"), 0)):
            if all_active is None:
                all_active = r
    return existing, all_active


def _next_payload(sub, detail, next_sn):
    """复制当前订阅配置，生成下一季订阅的插入参数。"""
    name = str((sub or {}).get("name") or (sub or {}).get("keyword") or "").strip()
    keyword = str((sub or {}).get("keyword") or name).strip()
    if not name or not keyword:
        return None
    tid = _int((sub or {}).get("tmdb_id"), 0) or _int((detail or {}).get("id"), 0)
    try:
        interval = max(1, min(8760, _int((sub or {}).get("interval_hours"), 3) or 3))
    except Exception:
        interval = 3
    sm_raw = str((sub or {}).get("season_map") or "").strip()
    sm_out = ""
    if sm_raw:
        try:
            from services import episode_numbering as _numbering
            sm_counts = _numbering.parse_season_counts(sm_raw)
        except Exception:
            sm_counts = {}
        # 只复制明确包含下一季的季覆盖；仅修正旧季的 map 套到新季会丢掉新季集数。
        if int(next_sn) in sm_counts:
            sm_out = sm_raw
    return {
        "name": name,
        "keyword": keyword,
        "category": str((sub or {}).get("category") or ""),
        "media_type": "tv",
        "interval_hours": interval,
        "rename_regex": (sub or {}).get("rename_regex"),
        "rename_repl": (sub or {}).get("rename_repl"),
        "ep_template": (sub or {}).get("ep_template"),
        "cron": (str((sub or {}).get("cron") or "").strip() or None),
        "quality": str((sub or {}).get("quality") or "2160p"),
        "max_episodes_per_run": max(0, _int((sub or {}).get("max_episodes_per_run"), 0)),
        "season": int(next_sn),
        "archived": 0,
        "tmdb_id": tid,
        "filter_expr": str((sub or {}).get("filter_expr") or ""),
        # episode_offset 是季内集号修正，通常只对原季有效，不盲目复制到下一季。
        "episode_offset": 0,
        "season_map": sm_out,
    }


def _notify_created(sub, sid, from_sn, to_sn, detail):
    """发送自动续订任务通知与应用内通知；失败不影响订阅创建。"""
    name = str((sub or {}).get("name") or (sub or {}).get("keyword") or "")
    tid = _int((sub or {}).get("tmdb_id"), 0) or _int((detail or {}).get("id"), 0)
    poster = ""
    try:
        poster = tmdb.poster_url(name, "tv", tid)
    except Exception:
        poster = ""
    try:
        notify.send_task(
            "renew", name,
            "第 %d 季已补齐，已自动创建第 %d 季订阅。" % (int(from_sn), int(to_sn)),
            title_suffix="（第 %d 季 → 第 %d 季）" % (int(from_sn), int(to_sn)),
            stats=[("下一季", "第 %d 季" % int(to_sn)),
                   ("新订阅", "#%d" % int(sid))],
            poster=poster)
    except Exception:
        pass
    try:
        db.add_notif(
            "ok",
            "已自动续订 · %s（第 %d 季 → 第 %d 季，#%d）" % (
                name, int(from_sn), int(to_sn), int(sid)),
            kind="pan_renew", target=name)
    except Exception:
        pass


def _ensure_next(sub, detail, next_sn, next_obj, today, now_ts=None):
    """确保下一季订阅存在；返回 (next_sid, created, status, error)。"""
    created = False
    sid = 0
    status = ""
    err = ""
    with _CREATE_LOCK:
        payload = _next_payload(sub, detail, next_sn)
        if payload is None:
            return 0, False, "error", "缺少名称或关键词，无法创建下一季订阅"

        def _check(rows):
            existing, all_active = _find_covering(rows, sub, detail, next_sn)
            if existing is not None:
                return (_int(existing.get("id"), 0), "existing")
            if all_active is not None:
                return (_int(all_active.get("id"), 0), "all_seasons")
            return None

        try:
            sid, created, status = db.add_pan_sub_once(_check, **payload)
        except Exception as e:
            return 0, False, "error", str(e)
        sid = _int(sid, 0)
        if not created:
            return sid, False, (status or "existing"), ""
        if sid <= 0:
            return 0, False, "error", "创建下一季订阅失败"
        status = "created"
        # 下一季尚未开播时记为刚运行过，并尽量排到开播日再跑，避免立即空跑；
        # 已开播/已有集则保留首次运行优先调度。
        if next_obj is not None and _season_not_started(next_obj, today):
            try:
                ad = _season_air_date(next_obj)
                nr = ""
                if ad and ad > today:
                    try:
                        time.strptime(ad, "%Y-%m-%d")
                        nr = ad + " 00:00:00"
                    except Exception:
                        nr = ""
                if not nr:
                    base_ts = time.time() if now_ts is None else float(now_ts)
                    nr = time.strftime("%Y-%m-%d %H:%M:%S",
                                       time.localtime(base_ts + 12 * 3600))
                db.set_pan_sched(sid, last_run=db.now(), next_retry=nr)
            except Exception:
                try:
                    db.set_pan_sched(sid, last_run=db.now())
                except Exception:
                    pass
    if created:
        try:
            log.info("season_renew", "created sid=%d for %s season=%d from sid=%s"
                     % (sid, str((sub or {}).get("name") or ""), int(next_sn),
                        str((sub or {}).get("id") or "")))
        except Exception:
            pass
        _notify_created(sub, sid, _int((sub or {}).get("season"), 0), next_sn, detail)
    return sid, created, status, err


# ── 归档前判定入口 ──────────────────────────────────────────────────────────
def _base_result(sub):
    return {
        "allow_archive": True,
        "reason": "",
        "want_season": _int((sub or {}).get("season"), 0),
        "status": "",
        "ongoing": False,
        "pending_seasons": [],
        "next_season": 0,
        "next_sid": 0,
        "next_status": "",
        "created": False,
        "error": "",
    }


def _tmdb_configured():
    """TMDB 是否已配置；未配置时无法判断后续季，保持既有归档行为。"""
    try:
        return bool(str(config.g("TMDB_API_KEY", "") or "").strip())
    except Exception:
        return False


def before_archive(sub, completion=None, detail=None, now=None):
    """归档前评估：返回 allow_archive 及续订/暂缓原因。

    调用方（transfer._auto_archive）已确认当前订阅完成且无未播/多余集；
    completion 传入时再做一次防御性校验。detail 为空时按订阅信息查询 TMDB
    完整详情（与 substat 的已开播季裁剪不同，保留未开播季用于续订判断）。
    """
    info = _base_result(sub)
    if not sub:
        info["reason"] = "missing"
        return info
    if not _is_tv(sub):
        info["reason"] = "movie"
        return info
    st = get_settings()
    if not st.get("enabled"):
        info["reason"] = "disabled"
        return info
    if isinstance(completion, dict) and completion:
        if (not completion.get("complete")
                or _int(completion.get("future"), 0) != 0
                or _int(completion.get("extra"), 0) != 0):
            info["allow_archive"] = False
            info["reason"] = "not_complete"
            return info
    if not isinstance(detail, dict) or not detail:
        title = str(sub.get("name") or sub.get("keyword") or "").strip()
        try:
            detail = tmdb.details(title, "tv", _int(sub.get("tmdb_id"), 0))
        except Exception as e:
            try:
                log.warn("season_renew.details", e, title)
            except Exception:
                pass
            detail = {}
    if not isinstance(detail, dict) or not detail:
        # TMDB 已配置但取不到详情（网络/限流/条目缺失）：开启防提前归档时暂缓；
        # 未配置 TMDB 无法判断后续季，保持既有归档行为避免订阅永久卡住。
        if bool(st.get("prevent_early_archive")) and _tmdb_configured():
            info["allow_archive"] = False
            info["reason"] = "no_detail"
            return info
        info["reason"] = "no_detail"
        return info
    if str(detail.get("media_type") or "tv").strip().lower() == "movie":
        info["reason"] = "movie"
        return info

    try:
        now_ts = time.time() if now is None else float(now)
    except Exception:
        now_ts = time.time()
    today = time.strftime("%Y-%m-%d", time.localtime(now_ts))
    a = _assess(sub, detail, today)
    info.update({
        "status": a["status"],
        "ongoing": bool(a["ongoing"]),
        "pending_seasons": list(a["pending_seasons"]),
        "next_season": int(a["next_season"]),
    })
    prevent = bool(st.get("prevent_early_archive"))
    auto = bool(st.get("auto_create_next"))
    want = int(a["want_season"])
    next_sn = int(a["next_season"])

    if want <= 0:
        # 全部季订阅无需再建下一季订阅；未真正完结前不归档。
        if prevent and a["pending_seasons"]:
            info["allow_archive"] = False
            info["reason"] = "future_season"
            return info
        if prevent and a["ongoing"]:
            info["allow_archive"] = False
            info["reason"] = "ongoing"
            return info
        if prevent and not a["ended"]:
            info["allow_archive"] = False
            info["reason"] = "unknown_status"
            return info
        info["reason"] = "ended" if a["ended"] else "all_seasons_complete"
        return info

    if prevent and a["current_pending"]:
        info["allow_archive"] = False
        info["reason"] = "current_season_future"
        return info

    if next_sn > 0:
        if auto:
            sid, created, nstatus, err = _ensure_next(
                sub, detail, next_sn, a["next_obj"], today, now_ts=now_ts)
            info.update({
                "next_sid": int(sid or 0),
                "created": bool(created),
                "next_status": nstatus,
                "error": err,
            })
            if err:
                info["allow_archive"] = not prevent
                info["reason"] = "renew_failed"
                try:
                    log.warn("season_renew.create", err,
                             "%s -> S%d" % (str(sub.get("name") or ""), next_sn))
                except Exception:
                    pass
                return info
            info["allow_archive"] = True
            if created:
                info["reason"] = "next_created"
            elif nstatus == "all_seasons":
                info["reason"] = "all_seasons_covers"
            else:
                info["reason"] = "next_exists"
            return info
        # 关闭自动创建：已有覆盖时仍可正常交接归档；未覆盖则按防提前归档开关决定。
        try:
            existing, all_active = _find_covering(db.list_pan_subs(), sub, detail, next_sn)
        except Exception as e:
            info["allow_archive"] = not prevent
            info["reason"] = "renew_failed"
            info["next_status"] = "error"
            info["error"] = str(e)
            try:
                log.warn("season_renew.lookup", e,
                         "%s -> S%d" % (str(sub.get("name") or ""), next_sn))
            except Exception:
                pass
            return info
        if existing is not None:
            info["next_sid"] = _int(existing.get("id"), 0)
            info["next_status"] = "existing"
            info["allow_archive"] = True
            info["reason"] = "next_exists"
            return info
        if all_active is not None:
            info["next_sid"] = _int(all_active.get("id"), 0)
            info["next_status"] = "all_seasons"
            info["allow_archive"] = True
            info["reason"] = "all_seasons_covers"
            return info
        info["allow_archive"] = not prevent
        info["next_status"] = "uncovered"
        info["reason"] = "next_season_uncovered"
        return info

    # 无后续季：仍在连载则暂缓归档等待下一季公布。
    if prevent and a["ongoing"]:
        info["allow_archive"] = False
        info["reason"] = "ongoing"
        return info
    if prevent and not a["ended"]:
        # 状态缺失时无法确认已完结，防提前归档开启则保守暂缓。
        info["allow_archive"] = False
        info["reason"] = "unknown_status"
        return info
    info["allow_archive"] = True
    info["reason"] = "ended" if a["ended"] else "no_next_season"
    return info

"""智能巡检与报告（v2.49.0）。

定时汇总现有只读数据源（订阅状态与集数缓存、追更日历报告、订阅自愈报告与季结构、
纠偏记录、近期失败任务、片源渠道健康、本地磁盘余量），生成分级异常清单与安全
处理入口，并可按设置推送巡检摘要。

设计约束：
- 不触网、不写 123 云盘、不修改订阅或媒体库；只读取各模块已持久化/已缓存的状态；
- 每个数据源独立 try/except 降级，单个数据源异常写入 sources/errors 并生成系统异常项；
- 报告与设置原子写入 inspection.json / inspection_settings.json（DATA_DIR）。
"""
import json
import os
import re
import shutil
import tempfile
import threading
import time

from core import db, log
from core.state import DATA_DIR
from core.version import VERSION
from services import notify, release_calendar, source_pick, sub_heal, substat

SETTINGS_FILE = os.path.join(DATA_DIR, "inspection_settings.json")
REPORT_FILE = os.path.join(DATA_DIR, "inspection.json")

DEFAULT_SETTINGS = {
    "enabled": True,
    "interval_hours": 12,
    "notify": True,
    "notify_min_level": "warn",
    "notify_clean": False,
}
# key: (lo, hi, default)
_BOUNDS = {"interval_hours": (1, 720, 12)}
_BOOL_KEYS = ("enabled", "notify", "notify_clean")
_NOTIFY_LEVELS = ("warn", "error")

_SET_MEM = {"path": None, "mtime": None, "data": None}
_REP_MEM = {"path": None, "mtime": None, "data": None}
_JOB = {"jid": 0, "started": 0.0, "running": False}
_JOB_LK = threading.Lock()
_LAST_FAIL = {"ts": 0.0}

_MAX_ITEMS = 200
_MAX_JOBS = 10
_MAX_LOW_CHANNELS = 5
_MAX_DETAIL = 600

_SEV_RANK = {"error": 0, "warn": 1, "info": 2}
_CATEGORY_LABELS = {
    "subscription": "订阅",
    "calendar": "追更日历",
    "heal": "订阅自愈",
    "season": "季结构",
    "correction": "纠偏记忆",
    "task": "任务",
    "source": "片源",
    "disk": "磁盘",
    "system": "系统",
}
_CAT_ORDER = {k: i for i, k in enumerate(_CATEGORY_LABELS)}

_ACTIVE_JOB_EXCLUDE = ("inspection",)
_FAIL_JOB_STATUSES = ("fail", "error", "timeout", "interrupted")
_SUB_ERR_STATUS = {
    "fail": "运行失败",
    "error": "运行异常",
    "timeout": "运行超时",
    "interrupted": "运行中断",
    "infra": "环境异常",
}
_SUB_WARN_STATUS = {
    "noreuse": "无 123 哈希",
    "noepisode": "未识别集号",
    "nosource": "无可用源",
    "skip": "已跳过",
    "sourceerror": "源站异常",
    "partial": "部分完成",
}
_HEAL_HARD_COUNTS = (
    ("wrong_episode", "错集"),
    ("duplicate_episode", "重复副本"),
    ("out_of_range", "越界集号"),
    ("missing_episode", "缺集"),
    ("unparsed_file", "未识别文件"),
)

_DISK_GIB = 1024 ** 3
_DISK_ERR_BYTES = 1 * _DISK_GIB
_DISK_WARN_BYTES = 2 * _DISK_GIB
_DISK_ERR_PCT = 5.0
_DISK_WARN_PCT = 10.0

_BEARER_RE = re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]+")
_URL_CRED_RE = re.compile(r"(https?://)([^/\s:@]+):([^/\s@]+)@")
_SECRET_ASSIGN_RE = re.compile(
    r"(?i)\b(password|passwd|pwd|token|secret|cookie|authorization|"
    r"api[_-]?key|access[_-]?token)\b(\s*[:=]\s*)['\"]?([^\s'\",;]+)")


# ── 基础工具 ────────────────────────────────────────────────────────────────
def _int(v, default=0):
    try:
        if isinstance(v, bool):
            return int(v)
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
    return time.strftime("%Y-%m-%d %H:%M:%S",
                         time.localtime(time.time() if ts is None else ts))


def _parse_ts(s):
    try:
        return time.mktime(time.strptime(str(s), "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0.0


def _clean_text(v, limit=_MAX_DETAIL):
    """脱敏并压成单行；所有进入报告/通知的外部文本都经此处理。"""
    s = str(v if v is not None else "")
    try:
        s = notify._redact(s)
    except Exception:
        pass
    s = _BEARER_RE.sub("Bearer ***", s)
    s = _URL_CRED_RE.sub(r"\1***:***@", s)
    s = _SECRET_ASSIGN_RE.sub(lambda m: m.group(1) + m.group(2) + "***", s)
    s = re.sub(r"\s+", " ", s).strip()
    if limit and len(s) > limit:
        s = s[:max(1, limit - 1)].rstrip() + "…"
    return s


def _safe_error(e):
    msg = _clean_text(e, 300)
    return msg or e.__class__.__name__


def _item(code, severity, category, title, detail="", *, sid=0, name="",
          job_id=0, count=0, actions=None):
    return {
        "id": "%s:%d:%d" % (code, _int(sid), _int(job_id)),
        "code": code,
        "severity": severity if severity in _SEV_RANK else "info",
        "category": category if category in _CATEGORY_LABELS else "system",
        "category_label": _CATEGORY_LABELS.get(category, "系统"),
        "title": _clean_text(title, 160),
        "detail": _clean_text(detail, _MAX_DETAIL),
        "sid": _int(sid),
        "name": _clean_text(name, 120),
        "job_id": _int(job_id),
        "count": max(0, _int(count)),
        "actions": list(actions or []),
    }


def _open_sub(sid):
    sid = _int(sid)
    if sid <= 0:
        return []
    return [{"type": "open_sub", "label": "查看订阅", "sid": sid}]


def _open_page(page, label):
    return {"type": "open_page", "label": label, "page": page}


def _atomic_write(path, obj):
    try:
        os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
        fd, tmp = tempfile.mkstemp(dir=os.path.dirname(path) or ".",
                                   prefix=".inspection.", suffix=".tmp")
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
        log.err("inspection.write", e, path)
        return False


def _read_json(path):
    try:
        with open(path, "r", encoding="utf-8") as f:
            d = json.load(f)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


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
            out[k] = max(lo, min(hi, _int(raw.get(k), df)))
    lvl = str(raw.get("notify_min_level") or DEFAULT_SETTINGS["notify_min_level"])
    lvl = lvl.strip().lower()
    out["notify_min_level"] = lvl if lvl in _NOTIFY_LEVELS else DEFAULT_SETTINGS["notify_min_level"]
    return out


def get_settings():
    try:
        mt = os.path.getmtime(SETTINGS_FILE)
    except Exception:
        mt = None
    if _SET_MEM["path"] == SETTINGS_FILE and _SET_MEM["mtime"] == mt \
            and _SET_MEM["data"] is not None:
        return dict(_SET_MEM["data"])
    out = _normalize_settings(_read_json(SETTINGS_FILE))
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
        elif key == "notify_min_level":
            s = str(val or "").strip().lower() if isinstance(val, str) else ""
            if s not in _NOTIFY_LEVELS:
                return cur, "notify_min_level 需为 warn 或 error"
            out[key] = s
        else:
            return cur, "不支持的设置项：%s" % key
    if not _atomic_write(SETTINGS_FILE, out):
        return cur, "写入设置失败"
    _SET_MEM.update({"path": None, "mtime": None, "data": None})
    return out, ""


# ── 报告读写 ────────────────────────────────────────────────────────────────
def load_report():
    try:
        mt = os.path.getmtime(REPORT_FILE)
    except Exception:
        mt = None
    if _REP_MEM["path"] == REPORT_FILE and _REP_MEM["mtime"] == mt \
            and _REP_MEM["data"] is not None:
        return _REP_MEM["data"]
    raw = _read_json(REPORT_FILE)
    if not isinstance(raw, dict) or not isinstance(raw.get("items"), list):
        raw = {}
    _REP_MEM.update({"path": REPORT_FILE, "mtime": mt, "data": raw})
    return raw


def save_report(rep):
    if not isinstance(rep, dict) or not isinstance(rep.get("items"), list):
        return False
    rep = dict(rep)
    rep["ok"] = True
    rep["version"] = 1
    rep.setdefault("app_version", VERSION)
    if not rep.get("generated_at"):
        rep["generated_at"] = _now_str()
    if not rep.get("generated_ts"):
        rep["generated_ts"] = int(_parse_ts(rep["generated_at"]))
    if not isinstance(rep.get("summary"), dict):
        rep["summary"] = {}
    if not isinstance(rep.get("categories"), dict):
        rep["categories"] = {}
    if not isinstance(rep.get("sources"), list):
        rep["sources"] = []
    if not isinstance(rep.get("errors"), list):
        rep["errors"] = []
    if not isinstance(rep.get("items_total"), int):
        rep["items_total"] = len(rep["items"])
    if "truncated" not in rep:
        rep["truncated"] = False
    ok = _atomic_write(REPORT_FILE, rep)
    if ok:
        _REP_MEM.update({"path": None, "mtime": None, "data": None})
    return ok


# ── 数据源采集 ──────────────────────────────────────────────────────────────
def _collect_subscriptions(_now):
    subs = db.list_pan_subs() or []
    active = [s for s in subs if isinstance(s, dict)
              and _flag(s.get("enabled")) and not _int(s.get("archived"), 0)]
    items = []
    for sub in active:
        sid = _int(sub.get("id"), 0)
        name = str(sub.get("name") or sub.get("keyword") or ("#%d" % sid))
        raw = str(sub.get("last_status") or "").strip().lower()
        try:
            comp = substat.get_cached_completion(substat.completion_key(sub)) or {}
        except Exception:
            comp = {}
        if not isinstance(comp, dict):
            comp = {}
        expected = _int(comp.get("expected"), 0)
        existing = _int(comp.get("existing"), 0)
        missing = _int(comp.get("missing"), 0)
        extra = _int(comp.get("extra"), 0)
        pending_air = _clean_text(comp.get("pending_air") or "", 20)
        scan_error = bool(comp.get("scan_error"))

        comp_bits = []
        if expected > 0:
            comp_bits.append("已有 %d / %d 集" % (existing, expected))
        if missing > 0:
            comp_bits.append("缺 %d 集" % missing)
        if extra > 0:
            comp_bits.append("多 %d 集" % extra)
        if pending_air:
            comp_bits.append("未开播 %s" % pending_air)
        if scan_error:
            comp_bits.append("缺集检查失败")

        base_detail = []
        if raw:
            base_detail.append("状态 %s（%s）" % (_SUB_ERR_STATUS.get(raw)
                              or _SUB_WARN_STATUS.get(raw) or raw, raw))
        fail_count = _int(sub.get("fail_count"), 0)
        if fail_count > 0:
            base_detail.append("连续失败 %d 次" % fail_count)
        if sub.get("last_run"):
            base_detail.append("最近运行 %s" % _clean_text(sub.get("last_run"), 40))
        if sub.get("next_retry"):
            base_detail.append("下次重试 %s" % _clean_text(sub.get("next_retry"), 40))
        if comp_bits:
            base_detail.append("；".join(comp_bits))
        detail = "；".join(base_detail)

        actions = _open_sub(sid)
        if raw in _SUB_ERR_STATUS:
            items.append(_item("sub_" + raw, "error", "subscription",
                               "订阅%s：%s" % (_SUB_ERR_STATUS[raw], name),
                               detail, sid=sid, name=name, count=1, actions=actions))
        elif raw in _SUB_WARN_STATUS:
            items.append(_item("sub_" + raw, "warn", "subscription",
                               "订阅%s：%s" % (_SUB_WARN_STATUS[raw], name),
                               detail, sid=sid, name=name, count=1, actions=actions))
        elif scan_error:
            items.append(_item("sub_scan_error", "warn", "subscription",
                               "缺集检查失败：%s" % name, detail,
                               sid=sid, name=name, count=1, actions=actions))
        elif expected > 0 and missing > 0:
            items.append(_item("sub_missing", "warn", "subscription",
                               "订阅缺 %d 集：%s" % (missing, name), detail,
                               sid=sid, name=name, count=missing, actions=actions))
        elif extra > 0:
            items.append(_item("sub_extra", "warn", "subscription",
                               "订阅库内多 %d 集：%s" % (extra, name), detail,
                               sid=sid, name=name, count=extra, actions=actions))
    return {
        "items": items,
        "detail": "活跃订阅 %d 个，需关注 %d 个" % (len(active), len(items)),
        "meta": {"subs_total": len(active), "subs_attention": len(items)},
    }


def _collect_calendar(now):
    rep = release_calendar.load_report() or {}
    st = release_calendar.get_settings() or {}
    items = []
    enabled = bool(st.get("enabled"))
    if not rep:
        if enabled:
            items.append(_item(
                "calendar_missing", "warn", "calendar", "追更日历尚未生成",
                "已开启开播感知调度，但尚无日历报告；请重算日历或等待后台刷新。",
                actions=[
                    {"type": "run_calendar", "label": "重算日历"},
                    _open_page("calendar", "打开追更日历"),
                ]))
        return {
            "items": items,
            "detail": "已启用" if enabled else "未启用",
            "meta": {"calendar_generated_ts": 0},
        }

    gen_ts = _int(rep.get("generated_ts"), 0) or int(_parse_ts(rep.get("generated_at")))
    gen_at = _clean_text(rep.get("generated_at") or _now_str(gen_ts), 40)
    if enabled:
        refresh_h = max(1, _int(st.get("refresh_hours"), 6))
        stale_h = max(2, refresh_h * 2)
        if not gen_ts or now - gen_ts > stale_h * 3600:
            items.append(_item(
                "calendar_stale", "warn", "calendar", "追更日历报告过期",
                "最近生成于 %s，已超过 %d 小时未刷新。" % (gen_at or "未知时间", stale_h),
                count=1,
                actions=[
                    {"type": "run_calendar", "label": "重算日历"},
                    _open_page("calendar", "打开追更日历"),
                ]))

    errors = [e for e in (rep.get("errors") or []) if isinstance(e, dict)]
    if errors:
        parts = []
        for e in errors[:3]:
            nm = _clean_text(e.get("name") or ("#%s" % _int(e.get("sid"), 0)), 80)
            msg = _clean_text(e.get("error") or "未知错误", 120)
            parts.append("%s：%s" % (nm, msg))
        more = "；等共 %d 条" % len(errors) if len(errors) > 3 else ""
        items.append(_item(
            "calendar_errors", "warn", "calendar",
            "追更日历存在 %d 条排期异常" % len(errors),
            "；".join(parts) + more + "。", count=len(errors),
            actions=[
                _open_page("calendar", "打开追更日历"),
                {"type": "run_calendar", "label": "重算日历"},
            ]))

    sm = rep.get("summary") or {}
    today_n = _int(sm.get("today"), 0)
    week_n = _int(sm.get("week"), 0)
    missing_n = _int(sm.get("missing"), 0)
    overdue_n = _int(sm.get("overdue"), 0)
    if overdue_n > 0:
        items.append(_item(
            "calendar_overdue", "warn", "calendar",
            "追更日历有 %d 集逾期未入库" % overdue_n,
            "缺集 %d 集，其中逾期 %d 集；今日播出 %d，7 日内待补 %d。" % (
                missing_n, overdue_n, today_n, week_n),
            count=overdue_n, actions=[_open_page("calendar", "打开追更日历")]))
    elif missing_n > 0:
        items.append(_item(
            "calendar_missing", "info", "calendar",
            "追更日历有 %d 集已播未入库" % missing_n,
            "尚未超过逾期阈值；今日播出 %d，7 日内待补 %d。" % (today_n, week_n),
            count=missing_n, actions=[_open_page("calendar", "打开追更日历")]))

    return {
        "items": items,
        "detail": "今日 %d，7 日内 %d，缺集 %d，逾期 %d，异常 %d" % (
            today_n, week_n, missing_n, overdue_n, _int(sm.get("errors"), len(errors))),
        "meta": {"calendar_generated_ts": gen_ts},
    }


def _issue_texts(issues, limit=3):
    out = []
    for i in issues or []:
        if not isinstance(i, dict):
            continue
        t = _clean_text(i.get("title") or i.get("code") or "", 80)
        d = _clean_text(i.get("detail") or "", 160)
        if t and d:
            out.append("%s：%s" % (t, d))
        elif t or d:
            out.append(t or d)
        if len(out) >= limit:
            break
    return "；".join(out)


def _collect_heal(now):
    rep = sub_heal.load_report() or {}
    st = sub_heal.load_state() or {}
    enabled = bool(st.get("enabled"))
    items = []
    if not rep:
        if enabled:
            items.append(_item(
                "heal_missing", "warn", "heal", "订阅自愈尚未生成报告",
                "已启用定期自愈检查，但尚无检查报告；请运行自愈检查或等待定时任务。",
                count=1,
                actions=[
                    {"type": "run_heal", "label": "运行自愈检查"},
                    _open_page("heal", "打开订阅自愈"),
                ]))
        return {
            "items": items,
            "detail": "已启用，尚无报告" if enabled else "未启用",
            "meta": {"heal_generated_ts": 0},
        }

    gen_ts = _int(rep.get("generated_ts"), 0) or int(_parse_ts(rep.get("generated_at")))
    gen_at = _clean_text(rep.get("generated_at") or _now_str(gen_ts), 40)
    if enabled:
        interval_h = max(1, _int(st.get("interval_hours"), 12))
        stale_h = max(48, interval_h * 2)
        if not gen_ts or now - gen_ts > stale_h * 3600:
            items.append(_item(
                "heal_stale", "warn", "heal", "订阅自愈报告过期",
                "最近检查于 %s，已超过 %d 小时未更新。" % (gen_at or "未知时间", stale_h),
                count=1,
                actions=[
                    {"type": "run_heal", "label": "运行自愈检查"},
                    _open_page("heal", "打开订阅自愈"),
                ]))

    raw_items = [x for x in (rep.get("items") or []) if isinstance(x, dict)]
    for it in raw_items:
        sid = _int(it.get("subscription_id"), 0)
        name = str(it.get("name") or ("#%d" % sid))
        scan_error = bool(it.get("scan_error"))
        diag = it.get("season_diagnosis") if isinstance(it.get("season_diagnosis"), dict) else {}
        sug = it.get("season_suggestion")
        if scan_error:
            issues = [i for i in (it.get("issues") or []) if isinstance(i, dict)]
            text = _issue_texts(issues, 2) or "自愈扫描未能完成，请稍后重试。"
            items.append(_item(
                "heal_scan_error", "error", "heal",
                "自愈扫描失败：%s" % name, text, sid=sid, name=name, count=1,
                actions=[_open_page("heal", "打开订阅自愈")] + _open_sub(sid)))
            continue

        counts = it.get("counts") if isinstance(it.get("counts"), dict) else {}
        bits = []
        hard_total = 0
        for key, label in _HEAL_HARD_COUNTS:
            n = _int(counts.get(key), 0)
            if n > 0:
                hard_total += n
                bits.append("%s %d" % (label, n))
        diag_issues = [i for i in (diag.get("issues") or [])
                       if isinstance(i, dict) and i.get("level") in ("warn", "error")
                       and i.get("code") not in ("empty", "no_tmdb", "movie")]
        fallback_issue = (
            bool(it.get("needs_attention")) and not sug and not diag_issues)
        if hard_total > 0 or fallback_issue:
            issues = [i for i in (it.get("issues") or []) if isinstance(i, dict)]
            text = ""
            if bits:
                text = "，".join(bits)
            issue_txt = _issue_texts(issues, 2)
            if issue_txt:
                text = (text + "；" + issue_txt) if text else issue_txt
            if not text:
                text = "自愈检查标记为需人工处理。"
            items.append(_item(
                "heal_attention", "warn", "heal",
                "自愈待处理：%s" % name, text, sid=sid, name=name,
                count=hard_total or 1,
                actions=[_open_page("heal", "打开订阅自愈")] + _open_sub(sid)))

    sm = rep.get("summary") if isinstance(rep.get("summary"), dict) else {}
    return {
        "items": items,
        "detail": "检查 %d 条订阅，需关注 %d，扫描失败 %d" % (
            _int(sm.get("total"), len(raw_items)),
            _int(sm.get("needs_attention"), 0),
            _int(sm.get("scan_error"), 0)),
        "meta": {"heal_generated_ts": gen_ts},
    }


def _collect_season(_now):
    rep = sub_heal.load_report() or {}
    if not rep:
        return {"items": [], "detail": "暂无自愈报告", "meta": {}}
    items = []
    n_sug = 0
    n_issue = 0
    for it in (rep.get("items") or []):
        if not isinstance(it, dict):
            continue
        sid = _int(it.get("subscription_id"), 0)
        name = str(it.get("name") or ("#%d" % sid))
        sug = it.get("season_suggestion")
        if isinstance(sug, dict) and str(sug.get("season_map") or "").strip():
            n_sug += 1
            sm = _clean_text(sug.get("season_map"), 120)
            reason = _clean_text(sug.get("reason") or "", 200)
            conf = _clean_text(sug.get("confidence") or "", 40)
            detail = "建议 season_map %s" % sm
            if reason:
                detail += "；原因：%s" % reason
            if conf:
                detail += "；置信度：%s" % conf
            items.append(_item(
                "season_suggestion", "warn", "season",
                "季结构建议：%s" % name, detail, sid=sid, name=name, count=1,
                actions=[_open_page("diagnosis", "打开季结构诊断")] + _open_sub(sid)))
            continue
        diag = it.get("season_diagnosis") if isinstance(it.get("season_diagnosis"), dict) else {}
        issues = [i for i in (diag.get("issues") or [])
                  if isinstance(i, dict) and i.get("level") in ("warn", "error")
                  and i.get("code") not in ("empty", "no_tmdb", "movie")]
        if issues:
            n_issue += 1
            sev = "error" if any(i.get("level") == "error" for i in issues) else "warn"
            text = _issue_texts(issues, 3) or "季结构检查发现异常。"
            items.append(_item(
                "season_issue", sev, "season",
                "季结构异常：%s" % name, text, sid=sid, name=name,
                count=len(issues),
                actions=[_open_page("diagnosis", "打开季结构诊断")] + _open_sub(sid)))
    return {
        "items": items,
        "detail": "季图建议 %d 条，结构异常 %d 条" % (n_sug, n_issue),
        "meta": {},
    }


def _collect_corrections(_now):
    fac = db.episode_correction_facets() or {}
    if not isinstance(fac, dict):
        fac = {}
    total = _int(fac.get("total"), 0)
    enabled = _int(fac.get("enabled"), 0)
    disabled = _int(fac.get("disabled"), 0)
    hits = _int(fac.get("hits"), 0)
    shows = _int(fac.get("shows"), 0)
    items = []
    if disabled > 0:
        items.append(_item(
            "corrections_disabled", "info", "correction",
            "有 %d 条纠偏记录已停用" % disabled,
            "停用的纠偏不参与集号换算；如非有意停用，可前往纠偏记忆页重新启用。",
            count=disabled,
            actions=[_open_page("corrections", "打开纠偏记忆")]))
    detail = "纠偏 %d 条（启用 %d / 停用 %d），命中 %d 次，涉及 %d 部" % (
        total, enabled, disabled, hits, shows) if total else "尚未积累纠偏记录"
    return {"items": items, "detail": detail, "meta": {}}


def _collect_tasks(now):
    since = now - 86400
    rows = db.list_jobs_light(limit=2000, since=since,
                              statuses=_FAIL_JOB_STATUSES) or []
    if not isinstance(rows, list):
        rows = []
    rows = [r for r in rows if isinstance(r, dict)
            and str(r.get("kind") or "") not in _ACTIVE_JOB_EXCLUDE]
    rows.sort(key=lambda r: -_int(r.get("id"), 0))
    items = []
    for row in rows[:_MAX_JOBS]:
        jid = _int(row.get("id"), 0)
        kind = _clean_text(row.get("kind") or "", 40)
        target = _clean_text(row.get("target") or "", 120)
        status = _clean_text(row.get("status") or "", 40)
        msg = _clean_text(row.get("message") or "", 240)
        sid = _int(row.get("sid"), 0)
        title = "任务失败：%s" % (target or kind or ("#%d" % jid))
        detail = "#%d · %s · %s" % (jid, kind or "任务", status or "失败")
        if msg:
            detail += "：%s" % msg
        actions = []
        if sid > 0:
            actions.extend(_open_sub(sid))
        actions.append(_open_page("tasks", "打开任务中心"))
        items.append(_item(
            "job_failed", "error", "task", title, detail,
            sid=sid, name=target, job_id=jid, count=1, actions=actions))
    extra = len(rows) - len(items)
    if extra > 0:
        items.append(_item(
            "job_failed_more", "info", "task",
            "另有 %d 个失败任务未逐条列出" % extra,
            "近 24 小时共 %d 个失败任务，可在任务中心查看全部。" % len(rows),
            count=extra, actions=[_open_page("tasks", "打开任务中心")]))
    return {
        "items": items,
        "detail": "近 24 小时失败任务 %d 个" % len(rows),
        "meta": {"jobs_failed": len(rows)},
    }


def _collect_sources(_now):
    state = source_pick.public_state() or {}
    if not isinstance(state, dict):
        state = {}
    sm = state.get("summary") if isinstance(state.get("summary"), dict) else {}
    channels = [c for c in (state.get("channels") or []) if isinstance(c, dict)]
    low = []
    for ch in channels:
        total = _int(ch.get("total"), 0)
        rate = ch.get("success_rate")
        if total < 3 or rate is None:
            continue
        try:
            rf = float(rate)
        except Exception:
            continue
        if rf < 0.5:
            low.append((rf, total, ch))
    low.sort(key=lambda x: (x[0], -x[1], str(x[2].get("channel") or "")))
    items = []
    for rf, _total, ch in low[:_MAX_LOW_CHANNELS]:
        name = _clean_text(ch.get("channel") or "未知", 80)
        ok_n = _int(ch.get("ok"), 0)
        fail_n = _int(ch.get("fail"), 0)
        pct = int(round(rf * 100))
        err = _clean_text(ch.get("last_error") or "", 160)
        detail = "成功 %d / 失败 %d，成功率 %d%%" % (ok_n, fail_n, pct)
        if err:
            detail += "；最近错误：%s" % err
        items.append(_item(
            "source_channel_low", "warn", "source",
            "片源渠道成功率偏低：%s" % name, detail, count=1,
            actions=[_open_page("sources", "打开片源优选")]))
    if len(low) > _MAX_LOW_CHANNELS:
        items.append(_item(
            "source_channel_more", "info", "source",
            "另有 %d 个低成功率渠道未逐条列出" % (len(low) - _MAX_LOW_CHANNELS),
            "共 %d 个渠道成功率低于 50%%，可在片源优选页查看全部。" % len(low),
            count=len(low) - _MAX_LOW_CHANNELS,
            actions=[_open_page("sources", "打开片源优选")]))
    ok_t = _int(sm.get("ok"), 0)
    fail_t = _int(sm.get("fail"), 0)
    ch_n = _int(sm.get("channels"), len(channels))
    blocked = _int(sm.get("blocked"), 0)
    detail = "渠道 %d 个，成功 %d / 失败 %d，冷却中候选 %d" % (
        ch_n, ok_t, fail_t, blocked)
    return {"items": items, "detail": detail, "meta": {}}


def _disk_usage(path=None):
    return shutil.disk_usage(path or DATA_DIR)


def _collect_disk(_now):
    du = _disk_usage(DATA_DIR)
    total = _int(getattr(du, "total", 0), 0)
    free = _int(getattr(du, "free", 0), 0)
    if total <= 0:
        return {"items": [], "detail": "无法读取磁盘容量", "meta": {}}
    pct = free * 100.0 / float(total)
    free_gb = free / float(_DISK_GIB)
    meta = {"disk_free_gb": round(free_gb, 1),
            "disk_free_percent": round(pct, 1)}
    items = []
    if free < _DISK_ERR_BYTES or pct < _DISK_ERR_PCT:
        sev = "error"
    elif free < _DISK_WARN_BYTES or pct < _DISK_WARN_PCT:
        sev = "warn"
    else:
        sev = ""
    if sev:
        items.append(_item(
            "disk_low", sev, "disk", "本地磁盘空间不足",
            "数据盘剩余 %.1f GB / 共 %.1f GB（%.1f%%）。" % (
                free_gb, total / float(_DISK_GIB), pct),
            count=1))
    return {
        "items": items,
        "detail": "数据盘剩余 %.1f GB（%.1f%%）" % (free_gb, pct),
        "meta": meta,
    }


_COLLECTORS = (
    ("subscriptions", "订阅状态", _collect_subscriptions),
    ("calendar", "追更日历", _collect_calendar),
    ("heal", "订阅自愈", _collect_heal),
    ("season", "季结构", _collect_season),
    ("corrections", "纠偏记忆", _collect_corrections),
    ("tasks", "任务失败", _collect_tasks),
    ("source", "片源渠道", _collect_sources),
    ("disk", "本地磁盘", _collect_disk),
)


# ── 报告生成 ────────────────────────────────────────────────────────────────
def build_report(now=None, progress=None):
    t0 = time.time()
    now = t0 if now is None else float(now)
    items = []
    sources = []
    errors = []
    meta = {"subs_total": 0, "subs_attention": 0, "jobs_failed": 0,
            "disk_free_gb": 0.0, "disk_free_percent": 0.0}
    for key, label, fn in _COLLECTORS:
        if progress:
            try:
                progress("正在巡检：%s…" % label)
            except Exception:
                pass
        try:
            res = fn(now) or {}
            if not isinstance(res, dict):
                res = {}
            its = [x for x in (res.get("items") or []) if isinstance(x, dict)]
            items.extend(its)
            if isinstance(res.get("meta"), dict):
                meta.update(res["meta"])
            sources.append({
                "key": key,
                "label": label,
                "ok": True,
                "error": "",
                "count": len(its),
                "detail": _clean_text(res.get("detail") or "", 400),
            })
        except Exception as e:
            msg = _safe_error(e)
            try:
                log.warn("inspection.collect", e, key)
            except Exception:
                pass
            errors.append({"source": key, "label": label, "error": msg})
            sources.append({
                "key": key,
                "label": label,
                "ok": False,
                "error": msg,
                "count": 1,
                "detail": "采集失败",
            })
            items.append(_item(
                "collector_failed", "error", "system",
                "巡检数据源异常：%s" % label,
                "该数据源本次采集失败，其余数据源不受影响：%s" % msg))

    items.sort(key=lambda it: (
        _SEV_RANK.get(it.get("severity"), 9),
        _CAT_ORDER.get(it.get("category"), 99),
        it.get("title") or "",
    ))
    total = len(items)
    n_err = sum(1 for x in items if x.get("severity") == "error")
    n_warn = sum(1 for x in items if x.get("severity") == "warn")
    n_info = sum(1 for x in items if x.get("severity") == "info")
    categories = {}
    for it in items:
        cat = it.get("category") or "system"
        categories[cat] = categories.get(cat, 0) + 1
    categories = {k: categories[k] for k in _CAT_ORDER if k in categories}
    sources_ok = sum(1 for s in sources if s.get("ok"))
    sources_error = len(sources) - sources_ok
    summary = {
        "total": total,
        "error": n_err,
        "warn": n_warn,
        "info": n_info,
        "level": "error" if n_err else ("warn" if n_warn else "ok"),
        "healthy": n_err == 0 and n_warn == 0,
        "subs_total": _int(meta.get("subs_total"), 0),
        "subs_attention": _int(meta.get("subs_attention"), 0),
        "sources_ok": sources_ok,
        "sources_error": sources_error,
        "jobs_failed": _int(meta.get("jobs_failed"), 0),
        "disk_free_gb": round(float(meta.get("disk_free_gb") or 0.0), 1),
        "disk_free_percent": round(float(meta.get("disk_free_percent") or 0.0), 1),
    }
    outcome = {
        "ok": True,
        "version": 1,
        "app_version": VERSION,
        "schema": 1,
        "generated_at": _now_str(now),
        "generated_ts": int(now),
        "duration_ms": max(0, int(round((time.time() - t0) * 1000))),
        "summary": summary,
        "categories": categories,
        "items_total": total,
        "truncated": total > _MAX_ITEMS,
        "items": items[:_MAX_ITEMS],
        "sources": sources,
        "errors": errors,
    }
    return outcome


# ── 通知摘要 ────────────────────────────────────────────────────────────────
def _should_notify(rep, settings):
    if not isinstance(rep, dict) or not _flag(settings.get("notify", True)):
        return False
    sm = rep.get("summary") if isinstance(rep.get("summary"), dict) else {}
    err = _int(sm.get("error"), 0)
    warn = _int(sm.get("warn"), 0)
    if err > 0:
        return True
    lvl = str(settings.get("notify_min_level") or "warn").strip().lower()
    if lvl not in _NOTIFY_LEVELS:
        lvl = "warn"
    if lvl == "warn" and warn > 0:
        return True
    if err == 0 and warn == 0:
        return _flag(settings.get("notify_clean"))
    return False


def maybe_notify(rep, settings=None):
    """按设置推送巡检摘要（应用内通知 + 任务推送）；失败不影响巡检结果。"""
    if not isinstance(rep, dict):
        return False
    st = settings if isinstance(settings, dict) else get_settings()
    if not _should_notify(rep, st):
        return False
    sm = rep.get("summary") if isinstance(rep.get("summary"), dict) else {}
    err = _int(sm.get("error"), 0)
    warn = _int(sm.get("warn"), 0)
    info = _int(sm.get("info"), 0)
    total = _int(sm.get("total"), 0)
    items = [x for x in (rep.get("items") or []) if isinstance(x, dict)]
    top_titles = []
    for it in items[:3]:
        t = _clean_text(it.get("title") or "", 120)
        if t:
            top_titles.append(t)
    if err == 0 and warn == 0:
        if info > 0:
            head = "智能巡检完成：无错误或警告（提示 %d 项）" % info
            suffix = "（提示 %d 项）" % info
            level = "info"
        else:
            head = "智能巡检完成：未发现异常"
            suffix = "（未发现异常）"
            level = "ok"
    else:
        head = "智能巡检发现 %d 项异常（错误 %d / 警告 %d / 提示 %d）" % (
            total, err, warn, info)
        suffix = "（发现 %d 项异常）" % total
        level = "err" if err > 0 else "warn"
    inapp_text = head + (("；主要异常：" + "；".join(top_titles))
                         if top_titles else "")
    inapp_text = _clean_text(inapp_text, 500)
    detail = _clean_text(head + (("；主要异常：" + "；".join(top_titles))
                                 if top_titles else ""), _MAX_DETAIL)
    stats = [
        ("异常", _clean_text("%d（错误 %d / 警告 %d / 提示 %d）" % (
            total, err, warn, info), 120)),
        ("活跃订阅", "%d（需关注 %d）" % (
            _int(sm.get("subs_total"), 0), _int(sm.get("subs_attention"), 0))),
        ("数据源", "%d 正常 / %d 失败" % (
            _int(sm.get("sources_ok"), 0), _int(sm.get("sources_error"), 0))),
    ]
    try:
        db.add_notif(level, inapp_text, kind="pan_inspect", target="inspect")
    except Exception as e:
        try:
            log.warn("inspection.add_notif", e)
        except Exception:
            pass
    try:
        notify.send_task("inspection", "巡检报告", detail,
                         title_suffix=suffix, stats=stats)
    except Exception as e:
        try:
            log.warn("inspection.notify", e)
        except Exception:
            pass
    return True


# ── 后台任务 / 定时调度 ─────────────────────────────────────────────────────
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


def run_running():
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


def start_run_job(source="manual"):
    """启动后台巡检；已有巡检运行时返回现有 job id。"""
    with _JOB_LK:
        running, jid = _job_running_locked()
        if running:
            return jid
        try:
            jid = db.add_job(
                "inspection", "智能巡检", "running",
                "正在生成巡检报告…" if source != "scheduled" else "定时智能巡检中…")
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
                raise RuntimeError("写入巡检报告失败")
            _LAST_FAIL["ts"] = 0.0
            try:
                maybe_notify(rep)
            except Exception as e:
                try:
                    log.warn("inspection.notify", e)
                except Exception:
                    pass
            sm = rep.get("summary") if isinstance(rep.get("summary"), dict) else {}
            total = _int(sm.get("total"), 0)
            if total > 0:
                msg = "智能巡检完成：%d 项异常（错误 %d / 警告 %d / 提示 %d）" % (
                    total, _int(sm.get("error"), 0), _int(sm.get("warn"), 0),
                    _int(sm.get("info"), 0))
            else:
                msg = "智能巡检完成：未发现异常"
            _job_finish(jid, "done", msg, {
                "summary": sm,
                "items_total": _int(rep.get("items_total"), 0),
                "sources_error": _int(sm.get("sources_error"), 0),
            })
        except Exception as e:
            msg = _safe_error(e)
            try:
                log.err("inspection.job", e)
            except Exception:
                pass
            _LAST_FAIL["ts"] = time.time()
            _job_finish(jid, "fail", "智能巡检失败：%s" % msg)
        finally:
            with _JOB_LK:
                if _int(_JOB.get("jid"), 0) == _int(jid, 0):
                    _JOB["jid"] = 0
                    _JOB["started"] = 0.0
                    _JOB["running"] = False

    try:
        threading.Thread(target=_run, name="inspection", daemon=True).start()
    except Exception as e:
        msg = _safe_error(e)
        try:
            log.err("inspection.thread", e)
        except Exception:
            pass
        _LAST_FAIL["ts"] = time.time()
        _job_finish(jid, "fail", "智能巡检任务启动失败：%s" % msg)
        with _JOB_LK:
            if _int(_JOB.get("jid"), 0) == _int(jid, 0):
                _JOB["jid"] = 0
                _JOB["started"] = 0.0
                _JOB["running"] = False
    return jid


def maybe_run_scheduled(now=None):
    """调度器每 tick 调用：启用且报告过期时触发后台巡检。"""
    st = get_settings()
    if not st.get("enabled"):
        return {"ran": False, "reason": "disabled"}
    now = time.time() if now is None else float(now)
    if now - float(_LAST_FAIL.get("ts") or 0) < 300:
        return {"ran": False, "reason": "failed_backoff"}
    rep = load_report()
    gen = float(rep.get("generated_ts") or 0) or _parse_ts(rep.get("generated_at"))
    interval = max(1, _int(st.get("interval_hours"), 12)) * 3600
    if gen and now - gen < interval:
        return {"ran": False, "reason": "not_due"}
    running, jid = run_running()
    if running:
        return {"ran": False, "reason": "running", "job": jid}
    jid = start_run_job(source="scheduled")
    return {"ran": True, "job": jid}

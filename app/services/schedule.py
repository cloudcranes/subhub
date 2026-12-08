"""P1 调度辅助：每订阅独立「间隔小时」或 5 字段 cron 的到期判定 + 下次运行描述。

cron 支持：* , 数字 , a-b , */n , a-b/n , ? （作为 *）。字段顺序：分 时 日 月 周。
解析失败一律回退为「按 interval_hours 间隔」处理，绝不阻塞调度。
"""
import time


def _field_values(expr, lo, hi):
    """把一个 cron 字段解析成整数集合。"""
    vals = set()
    expr = (expr or "*").strip()
    if expr in ("?", ""):
        expr = "*"
    for part in expr.split(","):
        part = part.strip()
        if not part:
            continue
        step = 1
        if "/" in part:
            part, s = part.split("/", 1)
            try:
                step = max(1, int(s))
            except Exception:
                step = 1
            if part.strip() in ("", "*"):
                part = "%d-%d" % (lo, hi)
        if part == "*":
            rng = (lo, hi)
        elif "-" in part:
            a, b = part.split("-", 1)
            try:
                rng = (int(a), int(b))
            except Exception:
                continue
        else:
            try:
                v = int(part)
                rng = (v, v)
            except Exception:
                continue
        for v in range(rng[0], rng[1] + 1, step):
            if lo <= v <= hi:
                vals.add(v)
    return vals


def cron_valid(expr):
    if not expr or not str(expr).strip():
        return False
    fields = str(expr).split()
    if len(fields) != 5:
        return False
    bounds = [(0, 59), (0, 23), (1, 31), (1, 12), (0, 7)]
    for f, (lo, hi) in zip(fields, bounds):
        if not _field_values(f, lo, hi):
            return False
    return True


def _cron_match(expr, tm):
    fields = str(expr).split()
    if len(fields) != 5:
        return False
    minute, hour, dom, month, dow = fields
    # Python: weekday 周一=0；cron: 周日=0/7 → 转换
    cron_dow = (tm.tm_wday + 1) % 7
    dom_restricted = dom.strip() not in ("*", "?", "")
    dow_restricted = dow.strip() not in ("*", "?", "")
    dom_ok = tm.tm_mday in _field_values(dom, 1, 31)
    dow_vals = _field_values(dow, 0, 7)
    dow_ok = cron_dow in dow_vals or (cron_dow == 0 and 7 in dow_vals)
    # 标准 Vixie cron 语义：日 与 周 同时受限时取「或」，否则取「与」
    if dom_restricted and dow_restricted:
        day_ok = dom_ok or dow_ok
    else:
        day_ok = dom_ok and dow_ok
    return (
        tm.tm_min in _field_values(minute, 0, 59)
        and tm.tm_hour in _field_values(hour, 0, 23)
        and day_ok
        and tm.tm_mon in _field_values(month, 1, 12)
    )


def _last_run_ts(sub):
    lr = sub.get("last_run")
    if not lr:
        return 0
    try:
        return time.mktime(time.strptime(lr, "%Y-%m-%d %H:%M:%S"))
    except Exception:
        return 0


def is_due(sub, now_ts=None):
    """返回 (due:bool, reason:str)。优先 cron，其次 interval_hours。"""
    now_ts = time.time() if now_ts is None else now_ts
    cron = (sub.get("cron") or "").strip()
    if cron and cron_valid(cron):
        # 补跑窗口：调度 tick 默认 60s 且会漂移，若某一分钟恰好被跨过，
        # 旧的"只在命中那一分钟触发"会整点漏跑（下一次窗口可能是一天后）。
        # 这里取最近 _CRON_GRACE_MIN 分钟内的最后一次命中时刻 m：
        # last_run 早于 m 说明漏跑了，立刻补一次；last_run 等于 m 说明已跑过，不重复。
        m = _cron_last_match(cron, now_ts)
        if not m:
            return False, "cron 未到点"
        last = _last_run_ts(sub)
        if last and int(last) >= int(m):
            return False, "cron 已运行"
        return True, "cron 命中"
    try:
        interval = int(sub.get("interval_hours", 3) or 3)
    except Exception:
        interval = 3
    last = _last_run_ts(sub)
    if not last:
        return True, "首次运行"
    if (now_ts - last) >= interval * 3600:
        return True, "间隔到期"
    return False, "未到期"


_CRON_GRACE_MIN = 15


def _cron_last_match(cron, now_ts, window_min=_CRON_GRACE_MIN):
    """返回 window_min 分钟内最后一次命中 cron 的整分钟时间戳；无命中返回 0。"""
    try:
        w = max(0, int(window_min))
    except Exception:
        w = _CRON_GRACE_MIN
    base = int(now_ts) // 60 * 60  # 对齐到整分钟，避免秒数让"最近命中时刻"偏后
    for i in range(0, w + 1):
        ts = base - i * 60
        try:
            if _cron_match(cron, time.localtime(ts)):
                return int(ts)
        except Exception:
            return 0
    return 0


def _parse_cron(expr):
    """把 5 字段 cron 解析为整数集合 + 是否受限标记，供高效正向推算。"""
    fields = str(expr).split()
    if len(fields) != 5:
        return None
    minute, hour, dom, month, dow = fields
    return {
        "minute": sorted(_field_values(minute, 0, 59)),
        "hour": sorted(_field_values(hour, 0, 23)),
        "dom": _field_values(dom, 1, 31),
        "month": _field_values(month, 1, 12),
        "dow": _field_values(dow, 0, 7),
        "dom_restricted": dom.strip() not in ("*", "?", ""),
        "dow_restricted": dow.strip() not in ("*", "?", ""),
    }


def _day_ok(p, tm):
    if tm.tm_mon not in p["month"]:
        return False
    cron_dow = (tm.tm_wday + 1) % 7
    dom_ok = tm.tm_mday in p["dom"]
    dow_ok = cron_dow in p["dow"] or (cron_dow == 0 and 7 in p["dow"])
    if p["dom_restricted"] and p["dow_restricted"]:
        return dom_ok or dow_ok
    return dom_ok and dow_ok


def next_runs(expr, count=5, now_ts=None, max_days=1500):
    """返回未来 count 次命中的时间字符串。

    按「日→时→分」正向推算，窗口默认 ~4 年（覆盖闰年 2-29 等稀疏合法 cron），
    不再固定 8 天逐分钟扫描，避免稀疏 cron 预览为空/凑不满（U3-03）。
    """
    now_ts = time.time() if now_ts is None else now_ts
    p = _parse_cron(expr)
    if not p or not p["minute"] or not p["hour"]:
        return []
    out = []
    st = time.localtime(now_ts)
    base = time.mktime((st.tm_year, st.tm_mon, st.tm_mday, 0, 0, 0, 0, 0, -1))
    for di in range(max_days):
        tm_day = time.localtime(base + di * 86400)
        if not _day_ok(p, tm_day):
            continue
        for h in p["hour"]:
            for mi in p["minute"]:
                cand = time.mktime((tm_day.tm_year, tm_day.tm_mon, tm_day.tm_mday, h, mi, 0, 0, 0, -1))
                if cand <= now_ts:
                    continue
                out.append(time.strftime("%Y-%m-%d %H:%M", time.localtime(cand)))
                if len(out) >= count:
                    return out
    return out


def next_run_desc(sub, now_ts=None):
    """给 UI 显示的下次运行描述（近似，cron 走 next_runs 精确推算）。"""
    now_ts = time.time() if now_ts is None else now_ts
    cron = (sub.get("cron") or "").strip()
    if cron and cron_valid(cron):
        r = next_runs(cron, 1, now_ts)
        if r:
            return r[0][5:] + " (cron)"
        return "cron: " + cron
    try:
        interval = int(sub.get("interval_hours", 3) or 3)
    except Exception:
        interval = 3
    last = _last_run_ts(sub)
    base = last if last else now_ts
    return time.strftime("%m-%d %H:%M", time.localtime(base + interval * 3600)) + (" (首次)" if not last else "")

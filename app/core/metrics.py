"""轻量进程内指标注册表：计数器 + 计时器。线程安全，无第三方依赖。

用途：可观测性面板（扫描耗时 / 123 限流命中 / 取消命中率）。
进程内累积，重启清零（面板明确标注"本次启动以来"）。

可观测性增强：
- persist()/last_persisted()：把当前进程快照落到 service_meta（metrics.persist），
  重启后仍可查看上一次启动的累计值；scheduler 每 5 个 tick 调用一次。
- prometheus()：输出 Prometheus 文本格式（0.0.4），供外部采集（/api/metrics/prometheus）。
"""
import json
import threading
import time

_LK = threading.Lock()
_COUNTERS = {}
_TIMERS = {}
_START = time.time()
_PERSIST_KEY = "metrics.persist"


def inc(name, k=1):
    with _LK:
        _COUNTERS[name] = _COUNTERS.get(name, 0) + int(k)


def observe(name, ms):
    try:
        ms = float(ms)
    except Exception:
        return
    with _LK:
        t = _TIMERS.get(name)
        if t is None:
            t = {"count": 0, "total": 0.0, "max": ms, "min": ms, "last": ms}
            _TIMERS[name] = t
        t["count"] += 1
        t["total"] += ms
        t["last"] = ms
        if ms > t["max"]:
            t["max"] = ms
        if ms < t["min"]:
            t["min"] = ms


def get(name, default=0):
    with _LK:
        return _COUNTERS.get(name, default)


def timer_stats(name):
    with _LK:
        t = _TIMERS.get(name)
        if not t or t["count"] <= 0:
            return None
        return {
            "count": t["count"],
            "avg_ms": round(t["total"] / t["count"], 1),
            "max_ms": round(t["max"], 1),
            "min_ms": round(t["min"], 1),
            "last_ms": round(t["last"], 1),
        }


def snapshot():
    with _LK:
        counters = dict(_COUNTERS)
        timers = {k: dict(v) for k, v in _TIMERS.items()}
    return {"counters": counters, "timers": timers, "uptime": int(time.time() - _START)}


def persist():
    """把当前进程指标快照写入 service_meta（键 metrics.persist），返回是否成功。

    绝不抛异常：落库失败不影响业务；调用方（scheduler）会记录失败日志。
    """
    try:
        from core import db
        snap = snapshot()
        now = time.time()
        snap["persisted_at"] = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(now))
        snap["persisted_ts"] = int(now)
        db.set_meta(_PERSIST_KEY, json.dumps(snap, ensure_ascii=False, separators=(",", ":")))
        return True
    except Exception:
        return False


def last_persisted():
    """读取上次 persist() 写入的快照；无记录或损坏返回 None。"""
    try:
        from core import db
        raw = db.get_meta(_PERSIST_KEY, "")
        if not raw:
            return None
        d = json.loads(raw)
        return d if isinstance(d, dict) else None
    except Exception:
        return None


def _prom_label(v):
    """Prometheus 标签值转义：反斜杠、双引号、换行。"""
    return str(v).replace("\\", "\\\\").replace('"', '\\"').replace("\n", "\\n")


def prometheus():
    """导出 Prometheus 文本格式（0.0.4）：进程内计数/计时 + 上次落库快照 + 库内派生 gauge。

    全部只读且逐段容错：库不可用时仍返回进程内指标。
    """
    snap = snapshot()
    out = []

    def _head(name, help_text, typ="gauge"):
        out.append("# HELP %s %s" % (name, help_text))
        out.append("# TYPE %s %s" % (name, typ))

    _head("subhub_uptime_seconds", "本次进程启动以来秒数")
    out.append("subhub_uptime_seconds %d" % snap["uptime"])

    _head("subhub_counter", "进程内计数器（本次启动以来）")
    for k in sorted(snap["counters"]):
        out.append('subhub_counter{name="%s"} %s' % (_prom_label(k), snap["counters"][k]))

    _head("subhub_timer_count", "计时器调用次数（本次启动以来）")
    for k in sorted(snap["timers"]):
        out.append('subhub_timer_count{name="%s"} %s' % (_prom_label(k), snap["timers"][k].get("count", 0)))

    _head("subhub_timer_ms", "计时器耗时毫秒（stat=avg/max/min/last）")
    for k in sorted(snap["timers"]):
        t = snap["timers"][k]
        n = int(t.get("count") or 0)
        if n <= 0:
            continue
        vals = (("avg", t.get("total", 0.0) / n), ("max", t.get("max", 0.0)),
                ("min", t.get("min", 0.0)), ("last", t.get("last", 0.0)))
        for stat, val in vals:
            out.append('subhub_timer_ms{name="%s",stat="%s"} %.3f' % (_prom_label(k), stat, float(val)))

    lp = last_persisted()
    if lp and lp.get("persisted_ts"):
        _head("subhub_metrics_persisted_timestamp_seconds", "上次指标快照落库时间（unix 秒）")
        out.append("subhub_metrics_persisted_timestamp_seconds %d" % int(lp["persisted_ts"]))
        _head("subhub_persisted_counter", "上次落库时的进程内计数器（上次启动累计）")
        pc = lp.get("counters") if isinstance(lp.get("counters"), dict) else {}
        for k in sorted(pc):
            out.append('subhub_persisted_counter{name="%s"} %s' % (_prom_label(k), pc[k]))

    try:
        from core import db
        stages = db.job_stage_counts() or {}
        _head("subhub_jobs_stage", "job 表按 stage 计数")
        for st in sorted(stages):
            out.append('subhub_jobs_stage{stage="%s"} %d' % (_prom_label(st or "unknown"), int(stages[st] or 0)))
        _head("subhub_review_pending", "待人工复核任务数")
        out.append("subhub_review_pending %d" % int(db.review_count() or 0))
        subs = db.list_pan_subs() or []
        _head("subhub_subs_total", "订阅总数（含归档）")
        out.append("subhub_subs_total %d" % len(subs))
        _head("subhub_subs_enabled", "启用订阅数")
        out.append("subhub_subs_enabled %d" % sum(1 for s in subs if int(s.get("enabled") or 0) == 1))
    except Exception:
        pass

    return "\n".join(out) + "\n"

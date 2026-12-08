"""轻量进程内指标注册表：计数器 + 计时器。线程安全，无第三方依赖。

用途：可观测性面板（扫描耗时 / 123 限流命中 / 取消命中率）。
进程内累积，重启清零（面板明确标注"本次启动以来"）。
"""
import threading
import time

_LK = threading.Lock()
_COUNTERS = {}
_TIMERS = {}
_START = time.time()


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

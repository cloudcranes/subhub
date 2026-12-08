"""有界并发小工具：把逐文件 upload_request 探测/秒传并行化。

pmap(fn, items) 保持返回顺序与输入一致；单项 worker 抛异常时该位返回 None
（由调用方兜底），不会中断整批。并发上限由 env/config `PAN_FAST_WORKERS`
控制（默认 4）；真正的网络请求仍受 integrations.pan123 的全局闸门
（PAN123_MAX_CONC）二次限流，故实际在途请求 = min(两者)。
"""
import os
from concurrent.futures import ThreadPoolExecutor


def _workers(n=None):
    if n is not None:
        try:
            return max(1, int(n))
        except Exception:
            pass
    v = None
    try:
        from core import config as _cfg
        v = _cfg.g("PAN_FAST_WORKERS", "")
    except Exception:
        v = None
    if not v:
        v = os.environ.get("PAN_FAST_WORKERS", "")
    try:
        return max(1, int(v or 4))
    except Exception:
        return 4


def pmap(fn, items, workers=None):
    """并发映射，保序；失败位为 None。"""
    items = list(items or [])
    if not items:
        return []
    w = min(_workers(workers), len(items))
    if w <= 1:
        out = []
        for it in items:
            try:
                out.append(fn(it))
            except Exception:
                out.append(None)
        return out
    out = [None] * len(items)
    with ThreadPoolExecutor(max_workers=w, thread_name_prefix="panfast") as ex:
        pairs = [(i, ex.submit(fn, it)) for i, it in enumerate(items)]
        for i, fut in pairs:
            try:
                out[i] = fut.result()
            except Exception:
                out[i] = None
    return out

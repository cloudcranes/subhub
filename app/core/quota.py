"""进程级全局并发配额（M-06 / A-24）。

多入口（scheduler 自动执行 + api 手动触发 / 预演）共享同一份进程级信号量，
避免同一时刻跑太多转存任务把磁盘/网络/网盘接口打满。

上限：环境变量 `RUN_GLOBAL_LIMIT`（默认 5）；未设置时回落到 config 同名键。

A-24：信号量改为**惰性创建 + 可刷新**，不再在 import 时固化上限——
    - get_run_slots() 首次访问才按当前配置构造；
    - refresh(limit=None) 按当前配置（或显式 limit）重建，供测试/热调整；
    - 通过模块级 __getattr__ 继续暴露 `RUN_SLOTS` 属性，兼容
      `quota.RUN_SLOTS` / `from core.quota import RUN_SLOTS`（api/subs.py 依赖）。

接口固定：
    quota.RUN_SLOTS            # threading.BoundedSemaphore（惰性，等价 get_run_slots()）
    quota.get_run_slots()      # 当前信号量
    quota.refresh(limit=None)  # 重建信号量，返回可用槽数
    quota.acquire(timeout=None)->bool
    quota.release()            # 防御性：释放溢出时静默忽略，不抛 ValueError
    quota.available()->int     # 诊断用（尽量，非强一致）
"""
import os
import threading


def _limit():
    v = os.environ.get("RUN_GLOBAL_LIMIT")
    if v is None:
        try:
            from core import config
            v = config.g("RUN_GLOBAL_LIMIT", "5")
        except Exception:
            v = "5"
    try:
        return max(1, int(v))
    except Exception:
        return 5


_SLOTS = None
_SLOTS_LK = threading.Lock()


def get_run_slots():
    """惰性获取当前全局信号量（首次访问按 _limit() 构造，避免 import 时固化上限）。"""
    global _SLOTS
    if _SLOTS is None:
        with _SLOTS_LK:
            if _SLOTS is None:
                _SLOTS = threading.BoundedSemaphore(_limit())
    return _SLOTS


def refresh(limit=None):
    """按当前配置（或显式 limit）重建信号量（A-24）。返回新信号量的可用槽数。

    注意：热刷新会替换信号量对象，正在占用的旧槽不迁移；调用方应在无占用或
    允许短暂超额时使用（主要用于启动期/测试/配置热更）。
    """
    global _SLOTS
    try:
        n = max(1, int(limit)) if limit is not None else _limit()
    except Exception:
        n = _limit()
    with _SLOTS_LK:
        _SLOTS = threading.BoundedSemaphore(n)
        return int(_SLOTS._value)  # noqa: SLF001 - 仅诊断


def __getattr__(name):
    # PEP 562：仅在常规属性查找失败时触发；为兼容方保留 RUN_SLOTS 属性名。
    if name == "RUN_SLOTS":
        return get_run_slots()
    raise AttributeError(name)


def acquire(timeout=None):
    """尝试占用一个全局运行槽。

    timeout=None → 阻塞直到拿到（返回 True）；
    timeout 为数字 → 最多等待 timeout 秒，超时/失败返回 False。
    """
    s = get_run_slots()
    if timeout is None:
        try:
            return bool(s.acquire())
        except Exception:
            return False
    try:
        return bool(s.acquire(timeout=timeout))
    except Exception:
        return False


def release():
    """释放一个运行槽；多余释放（BoundedSemaphore 溢出）静默忽略，避免污染调用方。"""
    try:
        get_run_slots().release()
    except ValueError:
        pass
    except Exception:
        pass


def available():
    """当前可再用槽数的近似值（诊断/日志用，非强一致）。"""
    try:
        return int(get_run_slots()._value)  # noqa: SLF001 - 仅诊断
    except Exception:
        return -1

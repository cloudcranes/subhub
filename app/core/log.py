"""统一落盘日志：关键路径异常/审计/访问写入 app.log（带体积轮转 + stderr）。

设计目标（A-26 多写入者安全）：
- 绝不抛异常：日志本身失败不能影响业务主流程。
- 唯一写入口：业务模块禁止直接 ``open(app.log)``，一律经本模块
  ``err/warn/info/debug`` 或 ``append_raw`` 写入，避免多处各写各的导致轮转互相破坏。
- 跨进程安全：写入与轮转都在 ``fcntl.flock`` 文件锁内完成（无法 import fcntl 的
  平台自动降级为进程内锁），多个进程/线程追加不会互相覆盖或撕裂轮转。
- 轮转参数统一：``SUBHUB_LOG_MAX_BYTES``（默认 2MB）/``SUBHUB_LOG_KEEP``（默认 3）。
- 级别过滤：``SUBHUB_LOG_LEVEL`` 或 ``setup_logging(level=...)``（debug<info<warn<err）。

对外接口：
- ``setup_logging(logfile=None, level=None, max_bytes=None, keep=None)``：幂等，启动时调用。
- ``err(tag, exc=None, extra="")`` / ``warn(...)`` / ``info(tag, extra="")`` / ``debug(tag, extra="")``。
- ``append_raw(line)``：原样追加一行（供其它模块迁移使用，跑同样的锁/轮转）。
- ``log_path()``：当前日志文件路径。
"""
import os
import sys
import time
import threading

try:  # 跨进程文件锁（Linux/macOS 有；其它平台降级为进程内锁）
    import fcntl as _fcntl
except Exception:  # pragma: no cover
    _fcntl = None

_LK = threading.Lock()          # 进程内线程串行化
_LEVELS = {"debug": 10, "info": 20, "warn": 30, "warning": 30, "err": 40, "error": 40}
_CTX = threading.local()        # 线程级日志上下文（sid / job_id 等），由 bind()/clear() 维护


def current_context():
    """返回当前线程的日志上下文字典副本。"""
    try:
        return dict(getattr(_CTX, "fields", None) or {})
    except Exception:
        return {}


def bind(**fields):
    """为当前线程设置日志上下文字段（如 sid=1, job_id=2），后续日志 extra 自动附带。

    值为 None/""/0 时移除该字段；返回当前上下文字典副本。
    """
    try:
        cur = getattr(_CTX, "fields", None)
        if cur is None:
            cur = {}
            _CTX.fields = cur
        for k, v in fields.items():
            if v is None or v == "" or v == 0:
                cur.pop(k, None)
            else:
                cur[k] = v
        return dict(cur)
    except Exception:
        return {}


def clear():
    """清空当前线程日志上下文。"""
    try:
        _CTX.fields = {}
    except Exception:
        pass


def restore(fields):
    """恢复当前线程日志上下文为给定字典（供嵌套绑定场景还原）。"""
    try:
        _CTX.fields = dict(fields or {})
    except Exception:
        pass


def _env_int(key, default):
    try:
        v = os.environ.get(key)
        if v is None or str(v).strip() == "":
            return default
        return int(str(v).strip())
    except Exception:
        return default


# 运行期可被 setup_logging 覆盖的模块级配置
_MAX_BYTES = _env_int("SUBHUB_LOG_MAX_BYTES", 2 * 1024 * 1024)
_KEEP = _env_int("SUBHUB_LOG_KEEP", 3)
# 默认 info：debug 会记录大量噪声（含完整请求路径），只在显式 SUBHUB_LOG_LEVEL=debug 时开。
_LEVEL = str(os.environ.get("SUBHUB_LOG_LEVEL") or "info").strip().lower()
_PATH_OVERRIDE = None
_CONFIGURED = False


def _resolve_level(level):
    if isinstance(level, int):
        return level
    # A-14：未知级别名不得回退 debug(10)——SUBHUB_LOG_LEVEL=verbose 之类会打开全量 debug。
    # 仅明确写 "debug" 才用它；未知一律回退 info(20)。
    return _LEVELS.get(str(level or "").strip().lower(), 20)


def setup_logging(logfile=None, level=None, max_bytes=None, keep=None):
    """A-26：显式初始化日志（幂等）。返回当前日志文件路径。

    - logfile：日志文件路径（None 保留现有/默认 app.log）
    - level：级别名（debug/info/warn/err）或整数
    - max_bytes/keep：轮转阈值与保留份数
    """
    global _PATH_OVERRIDE, _LEVEL, _MAX_BYTES, _KEEP, _CONFIGURED
    try:
        if logfile:
            _PATH_OVERRIDE = str(logfile)
        if level is not None:
            _LEVEL = str(level).strip().lower() if not isinstance(level, int) else level
        if max_bytes:
            _MAX_BYTES = int(max_bytes)
        if keep is not None:
            # A-14：原先 `if keep:` 让 keep=0 被忽略；改用 is not None，允许显式关闭轮转留存。
            _KEEP = int(keep)
        _CONFIGURED = True
    except Exception:
        pass
    return _log_path()


def log_path():
    return _log_path()


def _persist_dir():
    """与 core.state.PERSIST_DIR 同口径：appcenter 升级会整体替换 APPDEST，
    日志必须落在 PKGVAR（SUBHUB_ENV / SUBHUB_DB 同级）。此处不 import core.state，
    避免 core 内部循环依赖。"""
    for key in ("SUBHUB_ENV", "SUBHUB_DB"):
        p = (os.environ.get(key) or "").strip()
        if p:
            d = os.path.dirname(os.path.abspath(p))
            if d and d != "/":
                return d
    # core/log.py -> core/ -> app/
    return os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _log_path():
    p = os.environ.get("SUBHUB_LOG")
    if p:
        return p
    if _PATH_OVERRIDE:
        return _PATH_OVERRIDE
    return os.path.join(_persist_dir(), "app.log")


# A-13：降级警告「只提示一次」必须是模块级——_write_locked 每写一行都新建 _FileLock，
# 实例属性守卫恒为真，导致每行都刷 degraded 警告。
_DEGRADED_WARNED = [False]


class _FileLock(object):
    """跨进程 + 跨线程排他锁（在 <log>.lock 上 flock）。失败静默降级。"""

    def __init__(self, path):
        self._lockpath = path + ".lock"
        self._fh = None

    def __enter__(self):
        try:
            self._fh = open(self._lockpath, "a+")
        except Exception as e:
            # D6-P2：降级无锁必须留痕（stderr，避免递归写日志），否则无从发现日志交错。
            self._fh = None
            if not _DEGRADED_WARNED[0]:
                _DEGRADED_WARNED[0] = True
                try:
                    import sys as _sys
                    _sys.stderr.write("[log] lock open failed, degraded to lock-free: %s: %s\n" % (
                        self._lockpath, e))
                except Exception:
                    pass
            return self
        try:
            if _fcntl is not None:
                _fcntl.flock(self._fh.fileno(), _fcntl.LOCK_EX)
        except Exception:
            pass
        return self

    def __exit__(self, *exc):
        try:
            if self._fh is not None and _fcntl is not None:
                try:
                    _fcntl.flock(self._fh.fileno(), _fcntl.LOCK_UN)
                except Exception:
                    pass
            if self._fh is not None:
                self._fh.close()
        except Exception:
            pass
        return False


def _rotate(path):
    """超过阈值时把 path 滚动为 path.1，旧的依次后移。失败静默。"""
    try:
        if not os.path.exists(path):
            return
        if os.path.getsize(path) < _MAX_BYTES:
            return
    except Exception:
        return
    try:
        oldest = path + "." + str(_KEEP)
        if os.path.exists(oldest):
            os.remove(oldest)
    except Exception:
        pass
    for i in range(_KEEP - 1, 0, -1):
        src = path + "." + str(i)
        dst = path + "." + str(i + 1)
        try:
            if os.path.exists(src):
                os.replace(src, dst)
        except Exception:
            pass
    try:
        os.replace(path, path + ".1")
    except Exception:
        pass


def _format(level, tag, exc=None, extra=""):
    try:
        ts = time.strftime("%Y-%m-%d %H:%M:%S")
        parts = ["[" + str(level) + "]", ts, str(tag or "")]
        if exc is not None:
            try:
                parts.append("%s: %s" % (type(exc).__name__, exc))
            except Exception:
                try:
                    parts.append(repr(exc))
                except Exception:
                    pass
        if extra:
            parts.append(str(extra))
        return " ".join([x for x in parts if x]) + "\n"
    except Exception:
        return "[" + str(level) + "] log-format-failed\n"


def _write_locked(line):
    """线程锁 + 跨进程 flock 下写一行（含轮转）。任何情况不抛。"""
    try:
        with _LK:
            path = _log_path()
            d = os.path.dirname(path)
            if d:
                try:
                    os.makedirs(d, exist_ok=True)
                except Exception:
                    pass
            with _FileLock(path):
                try:
                    _rotate(path)
                except Exception:
                    pass
                try:
                    _existed = os.path.exists(path)
                    with open(path, "a", encoding="utf-8") as f:
                        f.write(line)
                    # B-P2-4：日志含告警正文（可能含 str(e)/路径），收紧为仅属主可读写。
                    if not _existed:
                        try:
                            os.chmod(path, 0o600)
                        except Exception:
                            pass
                except Exception:
                    pass
    except Exception:
        pass


def _emit(level, tag, exc=None, extra=""):
    """通用落盘：写文件（带轮转）+ stderr。任何情况下都不抛异常。"""
    try:
        if _resolve_level(level) < _resolve_level(_LEVEL):
            return
    except Exception:
        pass
    try:
        ctx = getattr(_CTX, "fields", None)
        if ctx:
            # 上下文字段自动附加；extra 里已含同名字段（如手工写的 sid=3）则不重复追加。
            add = []
            for k in sorted(ctx):
                pair = "%s=%s" % (k, ctx[k])
                if pair not in str(extra or ""):
                    add.append(pair)
            if add:
                extra = (("%s %s" % (extra, " ".join(add))) if extra else " ".join(add))
    except Exception:
        pass
    line = _format(level, tag, exc, extra)
    _write_locked(line)
    # stderr 兜底（便于前台/supervisor 采集）
    try:
        sys.stderr.write(line)
        try:
            sys.stderr.flush()
        except Exception:
            pass
    except Exception:
        pass


def append_raw(line):
    """A-26：原样追加一行到统一日志（跑同样的锁/轮转）。供其它模块迁移到此入口。"""
    try:
        s = str(line)
        if not s.endswith("\n"):
            s += "\n"
    except Exception:
        s = "log-append-failed\n"
    _write_locked(s)


def err(tag, exc=None, extra=""):
    """记录一条错误日志（写文件 + stderr）。任何情况下都不抛异常。"""
    _emit("err", tag, exc, extra)


def warn(tag, exc=None, extra=""):
    """记录一条警告日志（写文件 + stderr）。任何情况下都不抛异常。"""
    _emit("warn", tag, exc, extra)


def info(tag, extra=""):
    """记录一条信息日志（写文件 + stderr）。任何情况下都不抛异常。"""
    _emit("info", tag, None, extra)


def debug(tag, extra=""):
    """记录一条调试日志（写文件 + stderr）。任何情况下都不抛异常。"""
    _emit("debug", tag, None, extra)

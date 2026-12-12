"""关键失败告警：去重 + 冷却 + 走 services.notify。

为什么单独一层：`notify.send` 每次调用都发，巡检/循环类故障（备份、CD2 列举、空间守卫）
会刷屏甚至把真正的新故障淹掉；这里按 key 冷却，同一故障在冷却期内只发一次。

另一个关键点：**未配置通知渠道时也必须留痕**。live 之前既没有告警钩子、.env 里也没有
任何 NOTIFY_* 键，备份失败只会写进没人看的 app.log。这里在无渠道时降级为 warn 日志，
至少让「告警发不出去」这件事本身可被发现。

.env 键：
  ALERT_ENABLED        0/1，默认 1
  ALERT_COOLDOWN_SEC   同 key 冷却秒数，默认 3600
  ALERT_SUB_FAILS      订阅连续失败多少次触发升级告警，默认 3（由 transfer 读取）
"""
import threading
import time

from core import config
from core import log

_LOCK = threading.Lock()
_LAST = {}          # key -> 上次成功发送的 unix 秒
_INFLIGHT = set()   # 正在发送中的 key（防并发重复触发）
_MAX_KEYS = 500     # 动态 key（如 sid）会增长，超限按最旧淘汰


def _truthy(v, default=True):
    s = str(v if v is not None else "").strip().lower()
    if s == "":
        return default
    return s not in ("0", "false", "no", "off")


def enabled():
    return _truthy(config.g("ALERT_ENABLED", "1"), True)


def _cooldown():
    try:
        return max(0, int(config.g("ALERT_COOLDOWN_SEC", "3600") or 3600))
    except Exception:
        return 3600


def _prune(now, cd):
    """key 无界增长保护。A-16：优先只淘汰冷却期已过的条目，避免把仍在冷却中的 key
    淘汰后放宽去重；若淘汰后仍超限（大量 key 均在冷却期），再按最旧补淘汰以保证有界。"""
    if len(_LAST) <= _MAX_KEYS:
        return
    expired = [k for k, ts in _LAST.items() if cd <= 0 or (now - ts) >= cd]
    for k in expired:
        _LAST.pop(k, None)
    if len(_LAST) > _MAX_KEYS:
        drop = sorted(_LAST.items(), key=lambda kv: kv[1])[: len(_LAST) - _MAX_KEYS]
        for k, _ts in drop:
            _LAST.pop(k, None)


def fire(key, title, text, cooldown=None):
    """发送一条告警。同一 key 在冷却期内只发一次。

    返回 True 表示已入队发送；False 表示被冷却/关闭/无渠道抑制（都会留日志）。
    任何异常都不外抛——告警层自己绝不能把主流程带崩。
    """
    try:
        if not enabled():
            return False
        now = time.time()
        cd = _cooldown() if cooldown is None else max(0, int(cooldown))
        with _LOCK:
            last = _LAST.get(key, 0)
            if cd > 0 and (now - last) < cd:
                return False
            # A-6：不在检查时立刻写冷却时间——等真正入队成功后再记账，
            # 否则一次发送失败也会消耗整个冷却窗口，真实故障被静默抑制。
            # 用 in-flight 集合挡住同 key 并发重复触发。
            if key in _INFLIGHT:
                return False
            _INFLIGHT.add(key)
        body = (str(text or "")).strip()
        try:
            from services import notify
        except Exception as e:
            with _LOCK:
                _INFLIGHT.discard(key)
            log.warn("alert.import", e, "key=%s" % key)
            return False
        if not notify.configured():
            # 无渠道：不能静默丢弃，否则「告警永远发不出去」无人知晓。
            with _LOCK:
                _INFLIGHT.discard(key)
            log.warn("alert.no_channel", None, "key=%s title=%s %s" % (key, title, body[:200]))
            return False
        # R5A-03：notify.send 只代表「已入队」。冷却记账必须等后台真正投递完成——
        # 把 on_done 回调传给 notify，成功才写 _LAST；失败只留日志，下次仍可重试。
        # _INFLIGHT 保持到投递结束，避免同一 key 在发送期间重复入队。
        def _done(res):
            _ok = bool(isinstance(res, dict) and res.get("ok") and not (res.get("errors") or []))
            with _LOCK:
                _INFLIGHT.discard(key)
                if _ok:
                    _LAST[key] = now
                    _prune(now, cd)
            if _ok:
                log.info("alert.fired", "key=%s title=%s" % (key, title))
            else:
                log.warn("alert.send_failed", None,
                         "key=%s title=%s res=%s" % (key, title, str(res)[:200]))

        res = notify.send(body, title=title, on_done=_done)
        ok = bool(isinstance(res, dict) and res.get("ok"))
        if not ok:
            with _LOCK:
                _INFLIGHT.discard(key)
            log.warn("alert.send_failed", None, "key=%s title=%s res=%s" % (key, title, str(res)[:200]))
        return ok
    except Exception as e:
        try:
            with _LOCK:
                _INFLIGHT.discard(key)
        except Exception:
            pass
        try:
            log.warn("alert.fire", e, "key=%s" % key)
        except Exception:
            pass
        return False


def reset(key=None):
    """清掉冷却记录（测试/手动恢复后用）。key=None 清全部。"""
    with _LOCK:
        if key is None:
            _LAST.clear()
        else:
            _LAST.pop(key, None)


def sub_fail_threshold():
    try:
        return max(1, int(config.g("ALERT_SUB_FAILS", "3") or 3))
    except Exception:
        return 3

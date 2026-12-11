"""P1 通知：飞书 / Telegram / 通用推送 webhook（可选，未配置则静默跳过）。

.env 键：
  NOTIFY_FEISHU_WEBHOOK   飞书自定义机器人 webhook URL
  NOTIFY_TG_TOKEN         Telegram bot token
  NOTIFY_TG_CHAT          Telegram chat_id
  NOTIFY_PUSH_URL         通用推送端点（GET ?title=&content=&type=markdown），
                          如自建推送服务 http://host:port/api/push/<token>
"""
import json
import threading
import urllib.request
import urllib.parse

from core import config
from core import log

# A-5：错误信息里可能带出 Telegram bot token（异常堆栈含 URL）或推送 URL 的 token，
# 统一脱敏后再落日志/返回，避免 token 泄漏到 app.log 或 API 响应。
_TG_TOKEN_RE = None


def _redact(s):
    try:
        s = str(s or "")
        tok = config.g("NOTIFY_TG_TOKEN", "") or ""
        if tok and tok in s:
            s = s.replace(tok, "***")
        # 兜底：形如 bot123456:AA... 的片段
        import re
        s = re.sub(r"bot\d+:[A-Za-z0-9_\-]+", "bot***:***", s)
        pu = config.g("NOTIFY_PUSH_URL", "") or ""
        if pu:
            m = pu.rstrip("/").rsplit("/", 1)
            if len(m) == 2 and len(m[1]) >= 8 and m[1] in s:
                s = s.replace(m[1], "***")
        return s
    except Exception:
        return str(s or "")

# D1-P2：通知发送改为后台异步，避免同步 urlopen(8s) 阻塞持锁的主流程/调度 tick。
_NOTIFY_Q = []
_NOTIFY_CV = threading.Condition()
_NOTIFY_STARTED = [False]


def _notify_worker():
    # A-12：worker 若在 wait()/循环中因意外异常退出，必须复位 _NOTIFY_STARTED，
    # 否则 _ensure_worker 恒判「已启动」，队列永久停摆。finally 兜底复位。
    try:
        while True:
            with _NOTIFY_CV:
                while not _NOTIFY_Q:
                    _NOTIFY_CV.wait()
                fn = _NOTIFY_Q.pop(0)
            try:
                fn()
            except Exception as e:
                # A-5：后台发送失败绝不能静默丢弃——留 warn 日志（脱敏后），否则「通知没送到」
                # 这件事永远无从发现。
                try:
                    log.warn("notify.worker", _redact(e))
                except Exception:
                    pass
    finally:
        _NOTIFY_STARTED[0] = False


def _ensure_worker():
    if _NOTIFY_STARTED[0]:
        return
    with _NOTIFY_CV:
        if _NOTIFY_STARTED[0]:
            return
        _NOTIFY_STARTED[0] = True
    t = threading.Thread(target=_notify_worker, name="notify-worker", daemon=True)
    t.start()


def _enqueue(fn):
    _ensure_worker()
    with _NOTIFY_CV:
        # 队列上限，防止异常场景无限堆积。
        if len(_NOTIFY_Q) < 500:
            _NOTIFY_Q.append(fn)
            _NOTIFY_CV.notify()
        else:
            # A-12：队列满时此前静默丢弃，现留 warn（脱敏），避免「通知没送到」无从发现。
            try:
                log.warn("notify.drop", "通知队列已满(500)，丢弃一条")
            except Exception:
                pass


def configured():
    return bool(config.g("NOTIFY_FEISHU_WEBHOOK") or
                config.g("NOTIFY_PUSH_URL") or
                (config.g("NOTIFY_TG_TOKEN") and config.g("NOTIFY_TG_CHAT")))


def _post_json(url, payload, timeout=8):
    data = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _post_form(url, form, timeout=8):
    data = urllib.parse.urlencode(form).encode("utf-8")
    req = urllib.request.Request(url, data=data, headers={"Content-Type": "application/x-www-form-urlencoded"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _get(url, params, timeout=8):
    """通用 GET 推送：把参数拼到 URL 查询串上（保留 URL 自带的 query）。"""
    q = urllib.parse.urlencode(params)
    sep = "&" if "?" in url else "?"
    req = urllib.request.Request(url + sep + q)
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def send(text, title=""):
    """向所有已配置渠道发送纯文本通知，吞掉异常，返回 {ok, errors[]}。

    D1-P2：实际 HTTP 发送投递到后台线程，本函数立即返回（不再阻塞调用方持锁主流程）。
    """
    text = (text or "").strip()
    if not text and not title:
        return {"ok": False, "errors": ["empty"]}
    if not configured():
        return {"ok": True, "sent": 0, "errors": [], "queued": False}
    _enqueue(lambda: _send_sync(text, title))
    return {"ok": True, "queued": True}


def _send_sync(text, title=""):
    """同步发送（仅供后台 worker 调用）。"""
    text = (text or "").strip()
    if not text and not title:
        return {"ok": False, "errors": ["empty"]}
    body = ((title + "\n") if title else "") + text
    errors = []
    sent = 0
    fw = config.g("NOTIFY_FEISHU_WEBHOOK")
    if fw:
        try:
            raw = _post_json(fw, {"msg_type": "text", "content": {"text": body}})
            # D3-P2：飞书自定义机器人失败时仍返回 HTTP 200，只在响应体里给 code != 0
            # （如 19024 关键词不匹配、9499 签名错误）。旧实现只看 HTTP 成功就计 sent+1，
            # 通知实际没送到却记成功。这里解析响应体，非 0 视为失败并带上 msg。
            try:
                obj = json.loads(raw) if raw else {}
            except Exception:
                obj = {}
            _code = obj.get("code", obj.get("StatusCode", 0))
            if _code not in (0, "0", None, ""):
                errors.append("feishu:code=%s %s" % (
                    _code, obj.get("msg") or obj.get("StatusMessage") or ""))
            else:
                sent += 1
        except Exception as e:
            errors.append("feishu:" + _redact(e))
    pu = config.g("NOTIFY_PUSH_URL")
    if pu:
        try:
            raw = _get(pu, {"title": title or "SubHub", "content": body, "type": "markdown"})
            # 与飞书同类问题：自建推送服务业务失败时也可能回 HTTP 200，
            # 只在响应体里给 success=false / code!=200。这里解析响应体判失败并带上 message。
            try:
                obj = json.loads(raw) if raw else {}
            except Exception:
                obj = {}
            if not isinstance(obj, dict):
                obj = {}
            _ok = obj.get("success", True)
            _code = obj.get("code", 200)
            if _ok is False or _code not in (200, "200", 0, "0", None, ""):
                errors.append("push:code=%s %s" % (_code, obj.get("message") or obj.get("msg") or ""))
            else:
                sent += 1
        except Exception as e:
            errors.append("push:" + _redact(e))
    tok = config.g("NOTIFY_TG_TOKEN")
    chat = config.g("NOTIFY_TG_CHAT")
    if tok and chat:
        try:
            raw = _post_form("https://api.telegram.org/bot%s/sendMessage" % tok,
                             {"chat_id": chat, "text": body, "disable_web_page_preview": "true"})
            # A-5：Telegram API 业务失败时（如 chat 不存在、被拉黑）可能仍回 HTTP 200，
            # 只在响应体里给 ok=false + description。解析响应体，非 ok 视为失败并脱敏。
            try:
                obj = json.loads(raw) if raw else {}
            except Exception:
                obj = {}
            if isinstance(obj, dict) and obj.get("ok") is False:
                errors.append("tg:code=%s %s" % (
                    obj.get("error_code", ""), _redact(obj.get("description") or "")))
            else:
                sent += 1
        except Exception as e:
            errors.append("tg:" + _redact(e))
    return {"ok": sent > 0, "sent": sent, "errors": errors}

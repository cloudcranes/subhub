"""P1 通知：飞书 / Telegram webhook（可选，未配置则静默跳过）。

.env 键：
  NOTIFY_FEISHU_WEBHOOK   飞书自定义机器人 webhook URL
  NOTIFY_TG_TOKEN         Telegram bot token
  NOTIFY_TG_CHAT          Telegram chat_id
"""
import json
import urllib.request
import urllib.parse

from core import config


def configured():
    return bool(config.g("NOTIFY_FEISHU_WEBHOOK") or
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


def send(text, title=""):
    """向所有已配置渠道发送纯文本通知，吞掉异常，返回 {ok, errors[]}。"""
    text = (text or "").strip()
    if not text and not title:
        return {"ok": False, "errors": ["empty"]}
    body = ((title + "\n") if title else "") + text
    errors = []
    sent = 0
    fw = config.g("NOTIFY_FEISHU_WEBHOOK")
    if fw:
        try:
            _post_json(fw, {"msg_type": "text", "content": {"text": body}})
            sent += 1
        except Exception as e:
            errors.append("feishu:" + str(e))
    tok = config.g("NOTIFY_TG_TOKEN")
    chat = config.g("NOTIFY_TG_CHAT")
    if tok and chat:
        try:
            _post_form("https://api.telegram.org/bot%s/sendMessage" % tok,
                       {"chat_id": chat, "text": body, "disable_web_page_preview": "true"})
            sent += 1
        except Exception as e:
            errors.append("tg:" + str(e))
    return {"ok": sent > 0, "sent": sent, "errors": errors}

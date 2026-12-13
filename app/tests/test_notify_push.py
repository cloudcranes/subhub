"""通用推送通道（NOTIFY_PUSH_URL）回归测试。

自建推送端点走 GET ?title=&content=&type=markdown；与飞书同类问题：
业务失败时可能仍回 HTTP 200，只在响应体里给 success=false / code!=200，
所以必须解析响应体判失败，不能只看 HTTP 成功。
"""
import json

from services import notify


class _Resp:
    def __init__(self, body):
        self._b = body.encode("utf-8")

    def read(self):
        return self._b

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _cfg(monkeypatch, **over):
    vals = {
        "NOTIFY_PUSH_URL": "http://push.local/api/push/tok",
        "NOTIFY_FEISHU_WEBHOOK": "",
        "NOTIFY_TG_TOKEN": "",
        "NOTIFY_TG_CHAT": "",
    }
    vals.update(over)
    monkeypatch.setattr(notify.config, "g", lambda k, d="": vals.get(k, d))


def test_configured_true_with_push_url(monkeypatch):
    _cfg(monkeypatch)
    assert notify.configured() is True


def test_configured_false_without_channels(monkeypatch):
    _cfg(monkeypatch, NOTIFY_PUSH_URL="")
    assert notify.configured() is False


def test_get_appends_query_and_keeps_existing(monkeypatch):
    seen = {}

    def _urlopen(req, timeout=8):
        seen["url"] = req.full_url
        return _Resp("{}")

    monkeypatch.setattr(notify.urllib.request, "urlopen", _urlopen)
    notify._get("http://h/api/push/tok?a=1", {"title": "T", "content": "C", "type": "markdown"})
    assert "a=1" in seen["url"]
    assert "title=T" in seen["url"] and "content=C" in seen["url"] and "type=markdown" in seen["url"]
    assert seen["url"].count("?") == 1


def test_get_encodes_non_ascii(monkeypatch):
    seen = {}

    def _urlopen(req, timeout=8):
        seen["url"] = req.full_url
        return _Resp("{}")

    monkeypatch.setattr(notify.urllib.request, "urlopen", _urlopen)
    notify._get("http://h/api/push/tok", {"title": "标题", "content": "正文", "type": "markdown"})
    assert "%E6%A0%87%E9%A2%98" in seen["url"]


def test_send_sync_counts_success(monkeypatch):
    _cfg(monkeypatch)
    calls = []
    monkeypatch.setattr(
        notify, "_get",
        lambda url, params, timeout=8: (
            calls.append((url, params))
            or json.dumps({"success": True, "code": 200, "message": "推送成功"})))
    r = notify._send_sync("正文", "标题")
    assert r["ok"] is True and r["sent"] == 1 and r["errors"] == []
    assert calls[0][1]["title"] == "标题" and calls[0][1]["type"] == "markdown"
    assert "正文" in calls[0][1]["content"]


def test_send_sync_does_not_duplicate_title_in_content(monkeypatch):
    """推送端点会单独渲染 title，content 再拼一遍会在每条通知里重复两行。"""
    _cfg(monkeypatch)
    calls = []
    monkeypatch.setattr(
        notify, "_get",
        lambda url, params, timeout=8: calls.append(params) or json.dumps({"success": True}))
    notify._send_sync("正文", "SubHub 转存失败 · 某剧")
    assert calls[0]["title"] == "SubHub 转存失败 · 某剧"
    assert calls[0]["content"] == "正文"
    assert "SubHub 转存失败" not in calls[0]["content"]


def test_send_sync_uses_default_title(monkeypatch):
    _cfg(monkeypatch)
    calls = []
    monkeypatch.setattr(
        notify, "_get",
        lambda url, params, timeout=8: calls.append(params) or json.dumps({"success": True}))
    notify._send_sync("正文")
    assert calls[0]["title"] == "SubHub"


def test_send_sync_detects_business_failure(monkeypatch):
    _cfg(monkeypatch)
    monkeypatch.setattr(
        notify, "_get",
        lambda url, params, timeout=8: json.dumps(
            {"success": False, "code": 500, "message": "渠道不可用"}))
    r = notify._send_sync("正文", "标题")
    assert r["ok"] is False and r["sent"] == 0
    assert r["errors"] and r["errors"][0].startswith("push:")
    assert "渠道不可用" in r["errors"][0]


def test_send_sync_detects_non_200_code(monkeypatch):
    _cfg(monkeypatch)
    monkeypatch.setattr(notify, "_get", lambda url, params, timeout=8: json.dumps({"code": 401}))
    r = notify._send_sync("正文")
    assert r["sent"] == 0 and r["errors"]


def test_send_sync_tolerates_non_json_body(monkeypatch):
    _cfg(monkeypatch)
    monkeypatch.setattr(notify, "_get", lambda url, params, timeout=8: "ok")
    r = notify._send_sync("正文")
    assert r["sent"] == 1 and r["errors"] == []


def test_send_sync_records_transport_error(monkeypatch):
    _cfg(monkeypatch)

    def _boom(url, params, timeout=8):
        raise OSError("connection refused")

    monkeypatch.setattr(notify, "_get", _boom)
    r = notify._send_sync("正文")
    assert r["sent"] == 0 and any("connection refused" in e for e in r["errors"])


def test_send_queues_when_push_configured(monkeypatch):
    _cfg(monkeypatch)
    queued = []
    # R4-Tier3：_enqueue 契约改为返回 bool（入队成功 True / 队列满或 worker 起不来 False）
    monkeypatch.setattr(notify, "_enqueue", lambda fn: (queued.append(fn), True)[1])
    r = notify.send("正文", "标题")
    assert r == {"ok": True, "queued": True} and len(queued) == 1

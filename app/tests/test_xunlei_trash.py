import json

from core import config
from services import xunlei_trash


def _cfg(monkeypatch, **kw):
    for k, v in kw.items():
        monkeypatch.setitem(config.ENV, k, str(v))


def test_stats_exposes_trash_without_token(monkeypatch):
    _cfg(monkeypatch, XUNLEI_CLOUD_TOKEN="", XUNLEI_TRASH_AUTO="0")
    monkeypatch.setattr(xunlei_trash, "_local_about", lambda: {
        "limit": 100, "usage": 60, "usage_in_trash": 30})
    monkeypatch.setattr(xunlei_trash, "_local_trash_count", lambda: 7)
    st = xunlei_trash.stats()
    assert st["ok"] is True
    assert st["configured"] is False
    assert st["trash_bytes"] == 30
    assert st["trash_gb"] == round(30 / (1024 ** 3), 2)
    assert st["trash_count"] == 7


def test_clear_requires_token(monkeypatch):
    _cfg(monkeypatch, XUNLEI_CLOUD_TOKEN="")
    monkeypatch.setattr(xunlei_trash, "stats", lambda: {"ok": True, "trash_gb": 1, "trash_count": 1})
    r = xunlei_trash.clear()
    assert r["ok"] is False
    assert "Token" in r["error"]


def test_clear_calls_official_api(monkeypatch, tmp_path):
    _cfg(monkeypatch, XUNLEI_CLOUD_TOKEN="tok")
    monkeypatch.setattr(xunlei_trash, "_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(xunlei_trash, "stats", lambda: {
        "ok": True, "trash_gb": 12.5, "trash_count": 3})
    calls = []

    def fake_req(method, path, payload=None, timeout=30):
        calls.append((method, path))
        return 200, {"task_id": "task-1"}

    monkeypatch.setattr(xunlei_trash, "_official_request", fake_req)
    r = xunlei_trash.clear()
    assert r["ok"] is True
    assert r["task_id"] == "task-1"
    assert calls == [("PATCH", "/drive/v1/files/trash:empty")]
    state = json.loads(open(tmp_path / "state.json").read())
    assert state["last_clear_at"] > 0
    assert state["last_error"] == ""


def test_auto_tick_threshold_and_interval(monkeypatch, tmp_path):
    _cfg(monkeypatch, XUNLEI_CLOUD_TOKEN="tok", XUNLEI_TRASH_AUTO="1",
         XUNLEI_TRASH_THRESHOLD_GB="10", XUNLEI_TRASH_INTERVAL_H="24")
    monkeypatch.setattr(xunlei_trash, "_STATE_PATH", str(tmp_path / "state.json"))
    monkeypatch.setattr(xunlei_trash, "stats", lambda: {
        "ok": True, "auto": True, "configured": True, "interval_h": 24,
        "threshold_gb": 10, "trash_bytes": 11 * 1024 ** 3})
    called = []
    monkeypatch.setattr(xunlei_trash, "clear", lambda dry=False: called.append(dry) or {"ok": True})
    xunlei_trash._auto_tick()
    assert called == [False]

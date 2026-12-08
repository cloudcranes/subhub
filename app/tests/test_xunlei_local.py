import os
import sys
import types

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import xunlei_local as xl


def test_token_parse_from_page(monkeypatch):
    class R:
        def __enter__(self): return self
        def __exit__(self, *a): return False
        def read(self): return b'<script>function uiauth(value){ return "abc123" }</script>'
    monkeypatch.setattr(xl.urllib.request, "urlopen", lambda *a, **k: R())
    xl._TOKEN.update({"value": "", "ts": 0.0, "base": ""})
    assert xl._token_value() == "abc123"


def test_add_url_task_payload(monkeypatch):
    calls = {}
    monkeypatch.setattr(xl, "info", lambda: {"target": "device_id#abc"})
    monkeypatch.setattr(xl, "_call", lambda path, **kw: calls.update({"path": path, **kw}) or {"task": {"id": "t1"}})
    r = xl.add_url_task("magnet:?xt=urn:btih:abc", "测试文件")
    assert r["task"]["id"] == "t1"
    assert calls["path"] == "drive/v1/task"
    assert calls["data"]["type"] == "user#download-url"
    assert calls["data"]["params"]["target"] == "device_id#abc"
    assert calls["data"]["params"]["url"].startswith("magnet:")


def test_phase_helpers():
    assert xl._phase_done({"phase": "PHASE_TYPE_COMPLETE", "progress": 100})
    assert xl._phase_done({"phase": "PHASE_TYPE_RUNNING", "progress": "100"})
    assert xl._phase_fail({"phase": "PHASE_TYPE_ERROR"})
    assert not xl._phase_done({"phase": "PHASE_TYPE_RUNNING", "progress": 3})


def test_import_to_123_calls_upload_norm_strm(tmp_path, monkeypatch):
    p = tmp_path / "八仙！"
    p.mkdir()
    (p / "a.mkv").write_bytes(b"x")
    saved = {}
    monkeypatch.setattr(xl.categories, "CATEGORIES", ["动画电影"])
    monkeypatch.setattr(xl.categories, "rel", lambda c: "电影/动画电影")
    monkeypatch.setattr(xl.fast123, "save_local", lambda path, target_path="": saved.update({"path": path, "target": target_path}) or {"ok": True})
    monkeypatch.setattr(xl.normalize, "reorganize_show", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(xl.strm, "trigger_and_wait", lambda *a, **k: {"ok": True})
    r = xl.import_to_123(str(p), "动画电影", "八仙！")
    assert r["ok"] is True
    assert saved["target"] == "EMBY/电影/动画电影/八仙！"
    assert r["target"] == "/123云盘/EMBY/电影/动画电影/八仙！"


def test_status_shape(monkeypatch):
    monkeypatch.setattr(xl, "info", lambda: {"user": {"name": "u", "id": "1", "vip": {"is_vip": True, "level": 8}},
                                             "task_daily_limit": {"title": "x"}, "target": "device_id#x"})
    monkeypatch.setattr(xl, "device_config", lambda: {"download_paths": ["/x"]})
    monkeypatch.setattr(xl, "list_tasks", lambda limit=30: [{"id": "t", "name": "n", "phase": "PHASE_TYPE_RUNNING", "progress": 1}])
    r = xl.status()
    assert r["ok"] and r["vip"]["level"] == 8 and r["tasks"][0]["id"] == "t"

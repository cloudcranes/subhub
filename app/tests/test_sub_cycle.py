# -*- coding: utf-8 -*-
"""GET/POST /api/settings/sub_cycle：订阅周期可配置，保存时批量更新所有订阅。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as appmod  # noqa: F401
from core import config
from api import settings as settingsmod


class _H:
    def __init__(self):
        self.client_address = ("127.0.0.1", 12345)
        self.code = None
        self.out = None

    def _json(self, code, obj):
        self.code = code
        self.out = obj
        return True


def test_sub_cycle_get_post(monkeypatch, tmp_path):
    envf = str(tmp_path / ".env")
    monkeypatch.setenv("SUBHUB_ENV", envf)
    monkeypatch.setattr(config, "_ENV_PATH", envf)
    monkeypatch.setattr(config, "ENV", {})
    monkeypatch.setattr(settingsmod.db, "add_job", lambda *a, **k: None)
    seen = {}
    monkeypatch.setattr(settingsmod.db, "set_all_pan_interval", lambda h: (seen.__setitem__('h', h), 231)[1])
    try:
        h = _H()
        assert settingsmod.handle(h, "/api/settings/sub_cycle", "GET", {}, {}) is True
        assert h.out == {"ok": True, "hours": 3}

        h = _H()
        assert settingsmod.handle(h, "/api/settings/sub_cycle", "POST", {}, {"hours": 3}) is True
        assert h.out["ok"] is True and h.out["hours"] == 3 and h.out["updated"] == 231
        assert seen["h"] == 3
        assert "SUB_CYCLE_HOURS=3" in open(envf, encoding="utf-8").read()
        assert config.g("SUB_CYCLE_HOURS", "") == "3"
    finally:
        os.environ.pop("SUB_CYCLE_HOURS", None)


def test_sub_cycle_invalid(monkeypatch, tmp_path):
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    monkeypatch.setattr(config, "_ENV_PATH", str(tmp_path / ".env"))
    monkeypatch.setattr(config, "ENV", {})
    monkeypatch.setattr(settingsmod.db, "add_job", lambda *a, **k: None)
    h = _H()
    assert settingsmod.handle(h, "/api/settings/sub_cycle", "POST", {}, {"hours": 0}) is True
    assert h.out["ok"] is False

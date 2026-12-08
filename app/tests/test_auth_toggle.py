# -*- coding: utf-8 -*-
"""POST /api/settings/auth：切换 SUBHUB_REQUIRE_AUTH，写入临时 .env 并经 config.reload() 生效。
使用临时 envfile / ENV，不触碰生产 .env 与数据库。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as appmod  # noqa: F401  (确保 core/api 已就绪)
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


def _setup(monkeypatch, tmp_path):
    envf = str(tmp_path / ".env")
    monkeypatch.setenv("SUBHUB_ENV", envf)
    monkeypatch.setattr(config, "_ENV_PATH", envf)
    monkeypatch.setattr(config, "ENV", {})
    monkeypatch.delenv("SUBHUB_REQUIRE_AUTH", raising=False)
    monkeypatch.setattr(settingsmod.db, "add_job", lambda *a, **k: None)
    return envf


def test_auth_toggle_on_off(monkeypatch, tmp_path):
    envf = _setup(monkeypatch, tmp_path)
    try:
        h = _H()
        assert settingsmod.handle(h, "/api/settings/auth", "GET", {}, {}) is True
        assert h.out["required"] is False

        h = _H()
        assert settingsmod.handle(h, "/api/settings/auth", "POST", {}, {"enabled": True}) is True
        assert h.out["ok"] is True and h.out["required"] is True
        assert "SUBHUB_REQUIRE_AUTH=1" in open(envf, encoding="utf-8").read()
        assert config.g("SUBHUB_REQUIRE_AUTH", "0") == "1"

        h = _H()
        assert settingsmod.handle(h, "/api/settings/auth", "POST", {}, {"enabled": False}) is True
        assert h.out["required"] is False
        assert "SUBHUB_REQUIRE_AUTH=0" in open(envf, encoding="utf-8").read()
    finally:
        os.environ.pop("SUBHUB_REQUIRE_AUTH", None)


def test_auth_toggle_local_only(monkeypatch, tmp_path):
    _setup(monkeypatch, tmp_path)
    try:
        h = _H()
        h.client_address = ("8.8.8.8", 9)  # 公网来源（私网 192.168.x 现按本机放行）
        settingsmod.handle(h, "/api/settings/auth", "POST", {}, {"enabled": True})
        assert h.code == 403
    finally:
        os.environ.pop("SUBHUB_REQUIRE_AUTH", None)

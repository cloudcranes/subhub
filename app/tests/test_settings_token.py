# -*- coding: utf-8 -*-
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import api.settings as st
from core import accesstoken


class FakeH:
    def __init__(self, addr=("127.0.0.1", 1)):
        self.client_address = addr
        self.out = None
    def _json(self, code, obj):
        self.out = (code, obj)


def _patch_file(monkeypatch, tmp_path):
    monkeypatch.setattr(accesstoken, "TOKEN_FILE", str(tmp_path / "access_token.txt"))
    monkeypatch.setattr(accesstoken, "env_locked", lambda: False)


def test_get_token_local(monkeypatch, tmp_path):
    _patch_file(monkeypatch, tmp_path)
    h = FakeH()
    assert st.handle(h, "/api/settings/access_token", "GET", {}, {}) is True
    code, obj = h.out
    assert code == 200 and obj["ok"] and len(obj["token"]) == 32 and obj["source"] == "file"
    assert obj["masked"].endswith(obj["token"][-4:])


def test_get_token_remote_forbidden(monkeypatch, tmp_path):
    _patch_file(monkeypatch, tmp_path)
    h = FakeH(("8.8.8.8", 5))  # 公网来源（私网 10.x 现按本机放行）
    assert st.handle(h, "/api/settings/access_token", "GET", {}, {}) is True
    assert h.out[0] == 403


def test_reset_token(monkeypatch, tmp_path):
    _patch_file(monkeypatch, tmp_path)
    h = FakeH()
    st.handle(h, "/api/settings/access_token", "GET", {}, {})
    old = h.out[1]["token"]
    h2 = FakeH()
    # A-05：重置必须提供当前令牌作为二次确认
    assert st.handle(h2, "/api/settings/access_token/reset", "POST", {}, {"token": old}) is True
    code, obj = h2.out
    assert code == 200 and obj["ok"] and obj["token"] != old and len(obj["token"]) == 32


def test_reset_token_without_current_forbidden(monkeypatch, tmp_path):
    _patch_file(monkeypatch, tmp_path)
    h = FakeH()
    st.handle(h, "/api/settings/access_token", "GET", {}, {})
    h2 = FakeH()
    assert st.handle(h2, "/api/settings/access_token/reset", "POST", {}, {}) is True
    assert h2.out[0] == 403


def test_reset_env_locked(monkeypatch, tmp_path):
    _patch_file(monkeypatch, tmp_path)
    monkeypatch.setattr(accesstoken, "env_locked", lambda: True)
    monkeypatch.setattr(accesstoken, "reset", lambda: (None, "env"))
    h = FakeH()
    assert st.handle(h, "/api/settings/access_token/reset", "POST", {}, {}) is True
    code, obj = h.out
    assert code == 200 and obj["ok"] is False and obj["source"] == "env"

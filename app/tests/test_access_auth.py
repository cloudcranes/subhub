# -*- coding: utf-8 -*-
"""局域网访问令牌：默认免认证；SUBHUB_REQUIRE_AUTH=1 时恢复令牌校验。
_req_authed / _cookie_token / _token_value / _login_page / _auth_required。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as appmod


def _force(monkeypatch, on):
    if on:
        monkeypatch.setitem(appmod.config.ENV, "SUBHUB_REQUIRE_AUTH", "1")
        monkeypatch.setenv("SUBHUB_REQUIRE_AUTH", "1")
    else:
        monkeypatch.delitem(appmod.config.ENV, "SUBHUB_REQUIRE_AUTH", raising=False)
        monkeypatch.delenv("SUBHUB_REQUIRE_AUTH", raising=False)


def test_local_always_allowed():
    assert appmod._req_authed(("127.0.0.1", 1), {}, "tk") is True
    assert appmod._req_authed("", {}, "tk") is True
    assert appmod._req_authed(None, {}, "tk") is True


def test_default_remote_allowed_without_token(monkeypatch):
    _force(monkeypatch, False)
    ra = ("192.168.1.50", 5555)
    assert appmod._auth_required() is False
    assert appmod._req_authed(ra, {}, "tk") is True
    assert appmod._req_authed(ra, {"X-SubHub-Token": "bad"}, "tk") is True


def test_remote_requires_token_when_on(monkeypatch):
    _force(monkeypatch, True)
    ra = ("192.168.1.50", 5555)
    assert appmod._auth_required() is True
    assert appmod._req_authed(ra, {}, "tk") is False
    assert appmod._req_authed(ra, {"X-SubHub-Token": "tk"}, "tk") is True
    assert appmod._req_authed(ra, {"X-SubHub-Token": "bad"}, "tk") is False
    assert appmod._req_authed(ra, {"Authorization": "Bearer tk"}, "tk") is True
    assert appmod._req_authed(ra, {}, "tk", query_token="tk") is True


def test_cookie_token(monkeypatch):
    _force(monkeypatch, True)
    ra = ("10.0.0.9", 6)
    h = {"Cookie": "a=1; subhub_token=tk; b=2"}
    assert appmod._cookie_token(h) == "tk"
    assert appmod._req_authed(ra, h, "tk") is True


def test_empty_token_blocks_remote_when_on(monkeypatch):
    """M-05：开启鉴权但服务端未配置令牌时空 token 必须 fail-closed，拒绝非本机来源。"""
    _force(monkeypatch, True)
    assert appmod._req_authed(("10.0.0.9", 6), {}, "") is False
    # 本机回环仍放行
    assert appmod._req_authed(("127.0.0.1", 6), {}, "") is True
    # 默认免认证时不受影响
    _force(monkeypatch, False)
    assert appmod._req_authed(("10.0.0.9", 6), {}, "") is True


def test_token_value_from_env(monkeypatch):
    monkeypatch.setattr(appmod.config, "g", lambda k, d=None: "envtok" if k == "SUBHUB_TOKEN" else d)
    assert appmod._token_value() == "envtok"


def test_login_page_has_form():
    html, ctype = appmod._login_page()
    assert "action=\"__auth\"" in html and "name=\"token\"" in html and "text/html" in ctype

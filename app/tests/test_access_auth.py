# -*- coding: utf-8 -*-
"""局域网访问令牌：默认要求鉴权；显式 SUBHUB_REQUIRE_AUTH=0 才免认证。
_req_authed / _cookie_token / _token_value / _login_page / _auth_required。"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
import app as appmod


def _force(monkeypatch, on):
    if on:
        monkeypatch.setitem(appmod.config.ENV, "SUBHUB_REQUIRE_AUTH", "1")
        monkeypatch.setenv("SUBHUB_REQUIRE_AUTH", "1")
    else:
        monkeypatch.setitem(appmod.config.ENV, "SUBHUB_REQUIRE_AUTH", "0")
        monkeypatch.setenv("SUBHUB_REQUIRE_AUTH", "0")


def test_local_always_allowed():
    assert appmod._req_authed(("127.0.0.1", 1), {}, "tk") is True
    assert appmod._req_authed("", {}, "tk") is True
    assert appmod._req_authed(None, {}, "tk") is True


def test_default_remote_requires_token():
    ra = ("192.168.1.50", 5555)
    assert appmod._auth_required() is True
    assert appmod._req_authed(ra, {}, "tk") is False
    assert appmod._req_authed(ra, {"X-SubHub-Token": "bad"}, "tk") is False
    assert appmod._req_authed(ra, {"X-SubHub-Token": "tk"}, "tk") is True


def test_remote_allowed_when_auth_explicitly_disabled(monkeypatch):
    _force(monkeypatch, False)
    ra = ("192.168.1.50", 5555)
    assert appmod._auth_required() is False
    assert appmod._req_authed(ra, {}, "tk") is True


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
    # 显式关闭鉴权时不受影响
    _force(monkeypatch, False)
    assert appmod._req_authed(("10.0.0.9", 6), {}, "") is True


def test_token_value_from_env(monkeypatch):
    monkeypatch.setattr(appmod.config, "g", lambda k, d=None: "envtok" if k == "SUBHUB_TOKEN" else d)
    assert appmod._token_value() == "envtok"


def test_login_page_has_form(monkeypatch):
    """R5E-05：action 必须是带前缀的绝对路径，否则无尾斜杠入口提交会 404。"""
    monkeypatch.setenv("SUBHUB_PREFIX", "/app/subhub")
    html, ctype = appmod._login_page()
    assert "action=\"/app/subhub/__auth\"" in html
    assert "action=\"__auth\"" not in html
    assert "name=\"token\"" in html and "text/html" in ctype


def test_query_token_is_ignored_for_api(monkeypatch):
    _force(monkeypatch, True)
    ra = ("192.168.1.50", 5555)
    assert appmod._req_authed(ra, {}, "tk", query_token="tk", allow_query=False) is False
    assert appmod._req_authed(ra, {}, "tk", query_token="tk", allow_query=True) is True


def test_auth_cookie_scope_and_secure(monkeypatch):
    monkeypatch.setenv("SUBHUB_PREFIX", "/app/subhub")
    hdr = {"X-Forwarded-Proto": "https"}
    c = appmod._auth_cookie_header("tk", hdr)
    assert "Path=/app/subhub" in c
    assert "Secure" in c
    assert "HttpOnly" in c
    monkeypatch.setenv("SUBHUB_PREFIX", "/")
    assert "Path=/" in appmod._auth_cookie_header("tk", {})

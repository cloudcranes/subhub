# -*- coding: utf-8 -*-
"""v2.28.1：教父登录态复用 —— 不再频繁登录、后台不再堆登录设备。

覆盖：
1. `_ensure_login` 在已有有效 Cookie 时**不**触发 `_login`（零新增设备）。
2. 探测结果不明确但有 Cookie 时同样复用，不登录。
3. 完全没有 Cookie 且明确未登录时才登录一次，并写入 login state。
4. 冷却期内 Cookie 失效 → 抛错，不登录。
5. `JIAOFU_LOGIN_DISABLED=1` → 绝不登录，直接抛错。
6. `_get` 仅在响应明确未登录时才调用 `_ensure_login` 重试一次。
7. `status()` 只探测、绝不登录。
8. 配置/校验/设置页三处接线。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from integrations import jiaofu as J  # noqa: E402


# ────────────────────────── 桩 ──────────────────────────
class _Resp:
    def __init__(self, text="", url="", status=200):
        self.text = text
        self.url = url
        self.status_code = status


class _Cookies(dict):
    def get_dict(self):
        return dict(self)


class _Sess:
    def __init__(self, pages, cookies=None):
        self.pages = pages           # path -> _Resp 或 callable
        self.cookies = _Cookies(cookies or {})
        self.calls = []

    def get(self, url, timeout=None, **kw):
        path = url.replace(J._base(), "")
        self.calls.append(path)
        p = self.pages.get(path)
        if callable(p):
            return p(self)
        return p if p is not None else _Resp("")

    def post(self, url, data=None, headers=None, timeout=None, **kw):
        raise AssertionError("不应发起登录 POST：%s" % url)


LOGGED_IN = '"u":{"n":"tester"}'
LOGGED_OUT = "未登录，访问受限"


@pytest.fixture(autouse=True)
def _isolate(monkeypatch, tmp_path):
    """隔离环境：cookie/登录状态都落到 tmp_path，绝不碰真实 .env 与真实站点。"""
    monkeypatch.setattr(J, "_SESSION", None, raising=False)
    monkeypatch.setattr(J, "g", lambda k, d="": {
        "JIAOFU_USER": "u", "JIAOFU_PASS": "p",
        "JIAOFU_COOKIE_FILE": str(tmp_path / "cookies.json"),
        "JIAOFU_LOGIN_MIN_INTERVAL": "900",
        "JIAOFU_LOGIN_DISABLED": "0",
        "JIAOFU_BASE": "https://jiaofu.example",
    }.get(k, d), raising=False)
    monkeypatch.setattr(J, "_base", lambda: "https://jiaofu.example", raising=False)
    yield


# ────────────────────────── 复用 ──────────────────────────
def test_valid_cookie_reuses_without_login(monkeypatch):
    """已有有效 Cookie：直接复用，一次 POST 都没有。"""
    s = _Sess({"/": _Resp(LOGGED_IN, url="https://jiaofu.example/")},
              cookies={"PHPSESSID": "abc"})
    called = []
    monkeypatch.setattr(J, "_login", lambda sess: called.append(1))
    assert J._ensure_login(s) is True
    assert called == []


def test_unknown_probe_with_cookie_still_reuses(monkeypatch):
    """探测不明确（None）但有 Cookie：复用，不新增登录设备。"""
    s = _Sess({"/": _Resp("<html>plain</html>", url="https://jiaofu.example/")},
              cookies={"PHPSESSID": "abc"})
    called = []
    monkeypatch.setattr(J, "_login", lambda sess: called.append(1))
    assert J._ensure_login(s) is True
    assert called == []


def test_no_cookie_and_logged_out_logs_in_once(monkeypatch, tmp_path):
    """无 Cookie 且明确未登录：登录一次，并写 last_login/count。"""
    s = _Sess({"/": _Resp(LOGGED_OUT, url="https://jiaofu.example/")})
    calls = []

    def fake_login(sess):
        calls.append(1)
        sess.cookies["PHPSESSID"] = "new"

    monkeypatch.setattr(J, "_login", fake_login)
    assert J._ensure_login(s) is True
    assert len(calls) == 1
    st = J._read_login_state()
    assert st["count"] == 1 and st["last_login"] > 0
    assert os.path.exists(J._login_state_path())


def test_cooldown_blocks_relogin(monkeypatch, tmp_path):
    """冷却期内 Cookie 失效：抛错而不是继续登录。"""
    J._write_login_state({"last_login": __import__("time").time(), "count": 3})
    s = _Sess({"/": _Resp(LOGGED_OUT, url="https://jiaofu.example/")})
    called = []
    monkeypatch.setattr(J, "_login", lambda sess: called.append(1))
    with pytest.raises(RuntimeError) as e:
        J._ensure_login(s)
    assert "冷却" in str(e.value)
    assert called == []


def test_login_disabled_never_logs_in(monkeypatch):
    monkeypatch.setattr(J, "g", lambda k, d="": {
        "JIAOFU_USER": "u", "JIAOFU_PASS": "p",
        "JIAOFU_COOKIE_FILE": "/tmp/x/cookies.json",
        "JIAOFU_LOGIN_MIN_INTERVAL": "0",
        "JIAOFU_LOGIN_DISABLED": "1",
    }.get(k, d), raising=False)
    s = _Sess({"/": _Resp(LOGGED_OUT, url="https://jiaofu.example/")})
    called = []
    monkeypatch.setattr(J, "_login", lambda sess: called.append(1))
    with pytest.raises(RuntimeError) as e:
        J._ensure_login(s)
    assert "JIAOFU_LOGIN_DISABLED" in str(e.value)
    assert called == []


# ────────────────────────── _get / status ──────────────────────────
def test_get_only_relogins_on_explicit_logout(monkeypatch):
    """正常响应不触发 `_ensure_login`；明确未登录才触发一次。"""
    s = _Sess({"/search": _Resp(LOGGED_IN, url="https://jiaofu.example/search")},
              cookies={"PHPSESSID": "abc"})
    ensured = []
    monkeypatch.setattr(J, "_ensure_login", lambda sess: ensured.append(1) or True)
    J._get(s, "/search")
    assert ensured == []

    s2 = _Sess({"/search": _Resp(LOGGED_OUT, url="https://jiaofu.example/search")})
    monkeypatch.setattr(J, "_ensure_login", lambda sess: ensured.append(2) or True)
    J._get(s2, "/search")
    assert ensured == [2]


def test_status_never_logs_in(monkeypatch):
    """status() 只探测，绝不登录。"""
    s = _Sess({"/": _Resp(LOGGED_IN, url="https://jiaofu.example/")},
              cookies={"PHPSESSID": "abc"})
    monkeypatch.setattr(J, "_new_session", lambda: s)
    called = []
    monkeypatch.setattr(J, "_login", lambda sess: called.append(1))
    info = J.status()
    assert info["configured"] is True
    assert info["ok"] is True
    assert "复用" in info["detail"]
    assert called == []
    assert "cookie_file" in info and "login_count" in info


def test_status_reports_expired_cookie_without_login(monkeypatch):
    s = _Sess({"/": _Resp(LOGGED_OUT, url="https://jiaofu.example/")})
    monkeypatch.setattr(J, "_new_session", lambda: s)
    called = []
    monkeypatch.setattr(J, "_login", lambda sess: called.append(1))
    info = J.status()
    assert info["ok"] is False
    assert "失效" in info["detail"]
    assert called == []


# ────────────────────────── 接线 ──────────────────────────
def test_config_defaults_declared():
    from core import config
    assert config._DEFAULTS["JIAOFU_COOKIE_FILE"] == ""
    assert config._DEFAULTS["JIAOFU_LOGIN_MIN_INTERVAL"] == "900"
    assert config._DEFAULTS["JIAOFU_LOGIN_DISABLED"] == "0"


def test_settings_validation_wired():
    from api import settings as st
    assert st._ENV_RANGES["JIAOFU_LOGIN_MIN_INTERVAL"] == (0, 86400)
    assert "JIAOFU_LOGIN_DISABLED" in st._ENV_FLAGS
    assert st._ENV_CHECKS["JIAOFU_COOKIE_FILE"] is st._chk_abs_path_opt
    assert st._env_check_error("JIAOFU_COOKIE_FILE", "") is None
    assert st._env_check_error("JIAOFU_COOKIE_FILE", "relative/path") is not None
    assert st._env_check_error("JIAOFU_COOKIE_FILE", "/abs/cookies.json") is None
    assert st._env_check_error("JIAOFU_LOGIN_DISABLED", "2") is not None
    # 数值范围由保存期 _ENV_RANGES + _num_ok 统一拦截
    assert st._num_ok("999999", *st._ENV_RANGES["JIAOFU_LOGIN_MIN_INTERVAL"]) is False
    assert st._num_ok("900", *st._ENV_RANGES["JIAOFU_LOGIN_MIN_INTERVAL"]) is True
    assert st._num_ok("0", *st._ENV_RANGES["JIAOFU_LOGIN_MIN_INTERVAL"]) is True


def test_settings_ui_exposes_keys():
    root = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
    js = open(os.path.join(root, "static/js/pages/settings.js"), encoding="utf-8").read()
    for k in ("JIAOFU_COOKIE_FILE", "JIAOFU_LOGIN_MIN_INTERVAL", "JIAOFU_LOGIN_DISABLED"):
        assert k in js, k
    assert "教父 Cookie 文件" in js
    assert "禁止重新登录教父" in js


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 文件权限/符号链接语义，Windows 不适用")
def test_login_state_file_is_private(tmp_path):
    J._write_login_state({"last_login": 1.0, "count": 1})
    p = J._login_state_path()
    assert os.path.exists(p)
    assert oct(os.stat(p).st_mode & 0o777) == "0o600"

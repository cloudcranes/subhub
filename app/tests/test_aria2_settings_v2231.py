# -*- coding: utf-8 -*-
"""v2.27.0：VPS aria2-pro 设置项在设置页可保存 + 保存期语义校验。

覆盖：
- R1：11 个 ARIA2_VPS_* 都能通过 POST /api/settings 落盘并回读（写 tmp_path/.env）。
- R2：ENABLED 只允许 0/1；SSH_HOST 必须是 IP/域名；RPC_URL 必须 http(s)；
  WORKER/KEY/SECRET_FILE/DOWNLOAD_ROOT 必须是绝对路径且不能含 ..；
  SSH_PORT/TIMEOUT/POLL 必须落在范围内。
- R3：测试全程不触碰真实 .env（SUBHUB_ENV 指向 tmp_path，并对比源文件字节）。
"""
import os

import pytest

from core import config

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
REAL_ENV = os.path.join(APP_DIR, ".env")

ARIA2_VALID = {
    "ARIA2_VPS_ENABLED": "1",
    "ARIA2_VPS_SSH_HOST": "vps.example.com",
    "ARIA2_VPS_SSH_PORT": "10022",
    "ARIA2_VPS_SSH_USER": "root",
    "ARIA2_VPS_SSH_KEY": "/root/.ssh/id_ed25519",
    "ARIA2_VPS_RPC_URL": "http://127.0.0.1:6800",
    "ARIA2_VPS_RPC_SECRET_FILE": "/opt/aria2/rpc-secret",
    "ARIA2_VPS_DOWNLOAD_ROOT": "/opt/aria2/downloads",
    "ARIA2_VPS_WORKER": "/opt/aria2/aria2_job.py",
    "ARIA2_VPS_TIMEOUT": "21600",
    "ARIA2_VPS_POLL": "5",
}


class _H:
    def __init__(self, addr=("127.0.0.1", 12345)):
        self.client_address = addr
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj
        return True


def _post(monkeypatch, tmp_path, payload):
    """SUBHUB_ENV 指向 tmp_path，绝不写真实 .env。"""
    from api import settings as st
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    h = _H()
    st.handle(h, "/api/settings", "POST", {}, payload)
    return h


def _get(monkeypatch, tmp_path):
    from api import settings as st
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    h = _H()
    st.handle(h, "/api/settings", "GET", {}, {})
    return h


# ────────────────────────── R1 可保存 / 可回读 ──────────────────────────
def test_aria2_valid_values_save_and_readback(monkeypatch, tmp_path, fresh_db):
    h = _post(monkeypatch, tmp_path, dict(ARIA2_VALID))
    assert h.code == 200 and h.obj["ok"] is True, h.obj
    assert set(ARIA2_VALID).issubset(set(h.obj["updated"]))

    envfile = tmp_path / ".env"
    text = envfile.read_text(encoding="utf-8")
    for k, v in ARIA2_VALID.items():
        assert "%s=%s" % (k, v) in text, k

    g = _get(monkeypatch, tmp_path)
    assert g.code == 200
    assert g.obj["ARIA2_VPS_SSH_HOST"] == "vps.example.com"
    assert g.obj["ARIA2_VPS_SSH_PORT"] == "10022"
    assert g.obj["ARIA2_VPS_RPC_URL"] == "http://127.0.0.1:6800"
    assert g.obj["ARIA2_VPS_TIMEOUT"] == "21600"
    assert g.obj["ARIA2_VPS_POLL"] == "5"
    # 路径型键名含 KEY/SECRET，GET 一律掩码（不泄露私钥路径细节）
    assert g.obj["ARIA2_VPS_SSH_KEY"] == "***"
    assert g.obj["ARIA2_VPS_RPC_SECRET_FILE"] == "***"


def test_aria2_settings_schema_declared():
    """设置页/校验表必须真的登记了 aria2 键（防止只改前端不改后端）。"""
    from api import settings as st
    assert "ARIA2_VPS_ENABLED" in st._ENV_FLAGS
    for k in ("ARIA2_VPS_SSH_KEY", "ARIA2_VPS_RPC_SECRET_FILE",
              "ARIA2_VPS_DOWNLOAD_ROOT", "ARIA2_VPS_WORKER"):
        assert k in st._ENV_ABS_PATHS, k
        assert st._ENV_CHECKS.get(k) is st._chk_abs_path, k
    assert st._ENV_CHECKS.get("ARIA2_VPS_SSH_HOST") is st._chk_host
    assert st._ENV_CHECKS.get("ARIA2_VPS_RPC_URL") is st._chk_http_url
    assert st._ENV_RANGES["ARIA2_VPS_SSH_PORT"] == (1, 65535)
    assert st._ENV_RANGES["ARIA2_VPS_TIMEOUT"] == (60, 604800)
    assert st._ENV_RANGES["ARIA2_VPS_POLL"] == (1, 300)


# ────────────────────────── R2 非法值拒绝 ──────────────────────────
def test_aria2_enabled_must_be_binary(monkeypatch, tmp_path):
    for bad in ("2", "on", "yes"):
        h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_ENABLED": bad})
        assert h.obj["ok"] is False, bad
        assert "只能是 0 或 1" in h.obj["error"]


def test_aria2_ssh_host_rejects_path_like(monkeypatch, tmp_path):
    for bad in ("a/b", "root@1.2.3.4", "1.2.3.4 5"):
        h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_SSH_HOST": bad})
        assert h.obj["ok"] is False, bad
        assert "IP 或域名" in h.obj["error"]
    ok = _post(monkeypatch, tmp_path, {"ARIA2_VPS_SSH_HOST": "192.210.135.118"})
    assert ok.obj["ok"] is not False


def test_aria2_rpc_url_requires_http(monkeypatch, tmp_path):
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_RPC_URL": "ftp://x"})
    assert h.obj["ok"] is False and "http://" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_RPC_URL": "ws://127.0.0.1:6800/jsonrpc"})
    assert h.obj["ok"] is False


def test_aria2_paths_must_be_absolute(monkeypatch, tmp_path):
    for key in ("ARIA2_VPS_WORKER", "ARIA2_VPS_SSH_KEY",
                "ARIA2_VPS_RPC_SECRET_FILE", "ARIA2_VPS_DOWNLOAD_ROOT"):
        h = _post(monkeypatch, tmp_path, {key: "../x"})
        assert h.obj["ok"] is False, key
        assert "绝对路径" in h.obj["error"], key
        h = _post(monkeypatch, tmp_path, {key: "/opt/../etc/passwd"})
        assert h.obj["ok"] is False and ".." in h.obj["error"], key
        h = _post(monkeypatch, tmp_path, {key: "/opt/a b"})
        assert h.obj["ok"] is False and "空白" in h.obj["error"], key


def test_aria2_numeric_ranges(monkeypatch, tmp_path):
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_TIMEOUT": "999999"})
    assert h.obj["ok"] is False and "越界" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_TIMEOUT": "30"})
    assert h.obj["ok"] is False and "越界" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_POLL": "0"})
    assert h.obj["ok"] is False and "越界" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_SSH_PORT": "70000"})
    assert h.obj["ok"] is False and "越界" in h.obj["error"]
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_POLL": "abc"})
    assert h.obj["ok"] is False and "越界" in h.obj["error"]


# ────────────────────────── R3 不触碰真实 .env ──────────────────────────
def test_aria2_post_never_writes_source_env(monkeypatch, tmp_path, fresh_db):
    before = None
    if os.path.exists(REAL_ENV):
        with open(REAL_ENV, "rb") as f:
            before = f.read()
    h = _post(monkeypatch, tmp_path, dict(ARIA2_VALID))
    assert h.obj["ok"] is True
    if before is not None:
        with open(REAL_ENV, "rb") as f:
            assert f.read() == before, "真实 .env 被测试改写"
    assert (tmp_path / ".env").exists()


# ────────────────────────── B-1：SSH 用户名/私钥校验 ──────────────────────────
def test_b1_ssh_user_validation(monkeypatch, tmp_path):
    # 合法用户名通过
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_SSH_USER": "root"})
    assert h.obj["ok"] is True, h.obj
    # 以 - 开头（ssh argv 注入面）被拒
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_SSH_USER": "-oProxyCommand=id"})
    assert h.obj["ok"] is False and "用户名" in h.obj["error"], h.obj
    # 含空格/@ 被拒
    h = _post(monkeypatch, tmp_path, {"ARIA2_VPS_SSH_USER": "a b"})
    assert h.obj["ok"] is False, h.obj


def test_b1_ssh_key_must_be_abs(monkeypatch, tmp_path):
    h = _post(monkeypatch, tmp_path, {"QBT_VPS_SSH_KEY": "relative/key"})
    assert h.obj["ok"] is False, h.obj
    h = _post(monkeypatch, tmp_path, {"QBT_VPS_SSH_KEY": "/abs/id_rsa"})
    assert h.obj["ok"] is True, h.obj

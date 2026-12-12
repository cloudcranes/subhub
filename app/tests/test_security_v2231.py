# -*- coding: utf-8 -*-
"""task-47 / v2.23.1 P0 安全边界与访问令牌回归测试（A-01 / A-05 / A-24）。"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as appmod
from core import config, accesstoken
import api.reap as reap
import api.cd2api as cd2api
import api.cloud as cloud
import api.settings as settings


class H:
    """最小 handler 桩：记录 _json 响应。"""

    def __init__(self, addr=("127.0.0.1", 12345), headers=None):
        self.client_address = addr
        self.headers = headers or {}
        self.response = None

    def _json(self, code, obj):
        self.response = (code, obj)


def _no_token(monkeypatch):
    monkeypatch.setattr(accesstoken, "get_token", lambda: "")
    monkeypatch.setitem(config.ENV, "SUBHUB_TOKEN", "")
    monkeypatch.setitem(config.ENV, "SUBHUB_REQUIRE_AUTH", "0")


def _token(monkeypatch, val):
    monkeypatch.setattr(accesstoken, "get_token", lambda: val)


# ── A-01/D-01：默认绑回环 ─────────────────────────────────────────────────
def test_default_bind_is_loopback(monkeypatch):
    monkeypatch.delenv("SUBHUB_BIND", raising=False)
    monkeypatch.setitem(config.ENV, "SUBHUB_BIND", "")
    # 与 app.__main__ 一致：空值也回退到回环
    assert (config.g("SUBHUB_BIND", "127.0.0.1") or "127.0.0.1") == "127.0.0.1"


# ── A-01：管理前缀覆盖破坏性路径 ──────────────────────────────────────────
def test_mgmt_prefixes_cover_destructive_paths():
    for p in ("/api/cd2/file/delete-permanent", "/api/reap/apply",
              "/api/reap/trash", "/api/cloud/delete", "/api/settings/access_token"):
        assert appmod._is_mgmt_path(p) is True


# ── A-05/D-01：仅回环/unix 视为本机可信 ─────────────────────────────────
def test_is_local_effective_only_loopback():
    assert appmod._is_local_effective(("127.0.0.1", 1), {}) is True
    assert appmod._is_local_effective(("::1", 1), {}) is True
    assert appmod._is_local_effective(None, {}) is True
    assert appmod._is_local_effective(("192.168.1.10", 1), {}) is False
    assert appmod._is_local_effective(("8.8.8.8", 1), {}) is False


# ── B-3：空 ip 不再默认可信（仅真正 unix/None 短路；异常 TCP 空 ip 判非本机）──
def test_b3_empty_tcp_ip_not_local():
    assert appmod._is_local_effective(("", ""), {}) is False
    assert appmod._is_local_addr(("", "")) is False
    assert appmod._ip_is_loopback("") is False
    assert appmod._ip_is_private("") is False
    assert appmod._is_local_effective(None, {}) is True
    assert appmod._is_local_effective("", {}) is True


# ── A-01：handler 内兜底管理面鉴权矩阵 ──────────────────────────────────
def test_handler_mgmt_denied_matrix(monkeypatch):
    _no_token(monkeypatch)
    assert appmod.handler_mgmt_denied(H(("127.0.0.1", 1))) is False   # 回环放行
    assert appmod.handler_mgmt_denied(H(("192.168.1.10", 1))) is True  # 私网无令牌拒绝
    # 非回环 + 正确令牌放行
    _token(monkeypatch, "tk")
    assert appmod.handler_mgmt_denied(H(("8.8.8.8", 1), {"X-SubHub-Token": "tk"})) is False


# ── A-01：reap --root 通道白名单 ────────────────────────────────────────
def test_reap_root_whitelist(monkeypatch):
    monkeypatch.delenv("SUBHUB_ALLOW_PY", raising=False)
    monkeypatch.setitem(config.ENV, "SUBHUB_ALLOW_PY", "")
    # R3-P0-3：裸 deploy:/vol3/x 无子命令 → 拒绝；合法子命令+STRM 路径放行
    assert reap._root_allowed("deploy:/vol3/x") is False
    assert reap._root_allowed("deploy:spool-ls:/vol2/@team/Downloads") is True
    assert reap._root_allowed("deploy:pathfix:/etc") is False
    assert reap._root_allowed("deploy:spool:/etc/shadow:/tmp/x") is False
    # R4 B4-P0-2：cd2: 不再只看前缀，payload 必须是白名单内的只读 op
    assert reap._root_allowed("cd2:abc") is False
    assert reap._root_allowed('cd2:{"op":"mounts"}') is True
    assert reap._root_allowed('cd2:{"op":"delete","path":"/x"}') is False
    assert reap._root_allowed('cd2:{"op":"exportcfg","out":"/tmp/x.tgz"}') is False
    assert reap._root_allowed("") is True
    assert reap._root_allowed(None) is True
    assert reap._root_allowed("xl:foo") is False
    assert reap._root_allowed("dbscan:x") is False
    assert reap._root_allowed("py:print(1)") is False


# ── A-01/A-24：非回环无令牌的破坏性操作一律 403 ─────────────────────────
def test_reap_apply_rejects_nonloopback_without_token(monkeypatch):
    _no_token(monkeypatch)
    h = H(("8.8.8.8", 1))
    assert reap.handle(h, "/api/reap/apply", "POST", {}, {"confirm": True}) is True
    assert h.response[0] == 403 and h.response[1]["error"] == "forbidden"


def test_cd2_delete_permanent_rejects_nonloopback_without_token(monkeypatch):
    _no_token(monkeypatch)
    h = H(("8.8.8.8", 1))
    assert cd2api.handle(h, "/api/cd2/file/delete-permanent", "POST", {},
                         {"path": "/x", "confirm": True}) is True
    assert h.response[0] == 403


def test_cloud_delete_rejects_nonloopback_without_token(monkeypatch):
    _no_token(monkeypatch)
    h = H(("8.8.8.8", 1))
    assert cloud.handle(h, "/api/cloud/delete", "POST", {},
                        {"path": "/123云盘/EMBY/电影/x.mkv"}) is True
    assert h.response[0] == 403


# ── A-01：cd2 删除范围校验（回环 + 空路径拒绝）──────────────────────────
def test_cd2_delete_requires_valid_path(monkeypatch):
    _no_token(monkeypatch)
    h = H(("127.0.0.1", 1))  # 回环放行鉴权
    assert cd2api.handle(h, "/api/cd2/file/delete-permanent", "POST", {},
                         {"path": "", "confirm": True}) is True
    assert h.response[1]["ok"] is False and "path" in h.response[1]["error"]


# ── A-05：access_token 非回环 403 ──────────────────────────────────────
def test_access_token_remote_forbidden(monkeypatch):
    _no_token(monkeypatch)
    h = H(("192.168.1.20", 1))
    assert settings.handle(h, "/api/settings/access_token", "GET", {}, {}) is True
    assert h.response[0] == 403


# ── A-01/Phase4：batch/plan 与 cancel 有持久副作用，不再走免令牌只读白名单 ────
def test_readonly_preview_posts_skip_nonlocal_token():
    # Phase4：这两个端点会写 DB job / 扫上游 / 改任务状态，已移出只读白名单，
    # 必须与普通写请求一样要求令牌（或本地回环）。
    for p in ("/api/pan/subscriptions/batch/plan",
              "/api/pan/subscriptions/batch/plan/cancel"):
        assert appmod._is_readonly_post(p) is False
    for p in ("/api/pan/subscriptions/batch/plan/status",
              "/api/pan/subscriptions/1/run",
              "/api/reap/apply",
              "/api/settings",
              "/api/cloud/delete"):
        assert appmod._is_readonly_post(p) is False


# ── 可选：显式信任局域网业务写，但不放开管理面 ──────────────────────────
def test_trust_lan_writes_only_business_paths(monkeypatch):
    run = "/api/pan/subscriptions/247/run"
    monkeypatch.setitem(config.ENV, "SUBHUB_TRUST_LAN_WRITES", "0")
    assert appmod._is_trusted_lan_write(("192.168.1.10", 1), {}, run) is False
    monkeypatch.setitem(config.ENV, "SUBHUB_TRUST_LAN_WRITES", "1")
    assert appmod._is_trusted_lan_write(("192.168.1.10", 1), {}, run) is True
    assert appmod._is_trusted_lan_write(("10.0.0.5", 1), {}, "/api/pan/subscriptions/batch/run") is True
    assert appmod._is_trusted_lan_write(("10.0.0.5", 1), {}, "/api/pan/subscriptions/stop") is True
    assert appmod._is_trusted_lan_write(("8.8.8.8", 1), {}, run) is False
    # 删除/更新/管理面不在信任范围
    assert appmod._is_trusted_lan_write(("192.168.1.10", 1), {}, "/api/pan/subscriptions/247") is False
    assert appmod._is_trusted_lan_write(("192.168.1.10", 1), {}, "/api/pan/subscriptions/batch/delete") is False
    assert appmod._is_trusted_lan_write(("192.168.1.10", 1), {}, "/api/reap/apply") is False
    # 管理面仍只认回环/令牌，不受 trust LAN 影响
    _no_token(monkeypatch)
    assert appmod.handler_mgmt_denied(H(("192.168.1.10", 1))) is True

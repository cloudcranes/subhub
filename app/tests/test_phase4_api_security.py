# -*- coding: utf-8 -*-
"""Phase 4：API 安全回归测试。

覆盖 00-summary.md Phase 4 的六项修复：
- cloud.py _clean 拒绝 "." / ".." / NUL 路径穿越。
- cloud/mkdir 补管理面鉴权 + parent 前缀校验 + name 校验。
- cd2api file/delete-permanent 限定在 /123云盘/EMBY 前缀内。
- batch/plan 与 cancel 不再走免令牌只读白名单（需令牌/本地）。
- batch/plan/cancel 归属令牌（owner）校验。
- library 审计导入 gzip 解压上限。
- fastsave/save123share/fastlocal 的 target 路径校验。
"""

import gzip
import json

import pytest


class H:
    def __init__(self, addr=("127.0.0.1", 12345), headers=None):
        self.client_address = addr
        self.headers = headers or {}
        self.response = None

    def _json(self, code, obj):
        self.response = (code, obj)


# ── cloud.py _clean 拒穿越 ───────────────────────────────────────────────
def test_clean_rejects_dotdot():
    from api import cloud
    for bad in ("/123云盘/EMBY/../secret", "/123云盘/EMBY/../../x",
                "/123云盘/EMBY/x/..", "/a/./../b", "/x\x00y"):
        with pytest.raises(ValueError):
            cloud._clean(bad)


def test_clean_normalizes_normal_paths():
    from api import cloud
    assert cloud._clean("/123云盘/EMBY//国漫/") == "/123云盘/EMBY/国漫"
    assert cloud._clean("123云盘/EMBY") == "/123云盘/EMBY"
    assert cloud._clean("/a/./b") == "/a/b"


def test_cloud_list_dotdot_returns_400(monkeypatch):
    from api import cloud
    h = H()
    cloud.handle(h, "/api/cloud/list", "GET", {"path": ["/123云盘/EMBY/../x"]}, {})
    assert h.response[0] == 400
    assert "非法" in h.response[1]["error"]


# ── cloud/mkdir 鉴权 + 前缀 ──────────────────────────────────────────────
def test_cloud_mkdir_requires_mgmt(monkeypatch):
    from api import cloud
    # 非回环 + 无令牌 → _mgmt_denied True → 403
    monkeypatch.setattr(cloud, "_mgmt_denied", lambda h: True)
    h = H(addr=("8.8.8.8", 1))
    cloud.handle(h, "/api/cloud/mkdir", "POST", {}, {"parent": "/123云盘/EMBY/国漫", "name": "x"})
    assert h.response[0] == 403


def test_cloud_mkdir_rejects_parent_outside_root(monkeypatch):
    from api import cloud
    monkeypatch.setattr(cloud, "_mgmt_denied", lambda h: False)
    created = {}
    monkeypatch.setattr(cloud.cd2, "create_folder", lambda p, n: created.setdefault("p", p) or {"status": "0", "success": True})
    h = H()
    cloud.handle(h, "/api/cloud/mkdir", "POST", {}, {"parent": "/etc", "name": "x"})
    assert h.response[0] == 403
    assert "parent" not in created


def test_cloud_mkdir_rejects_bad_name(monkeypatch):
    from api import cloud
    monkeypatch.setattr(cloud, "_mgmt_denied", lambda h: False)
    h = H()
    for nm in ("a/b", "..", ".", "x\x00y"):
        cloud.handle(h, "/api/cloud/mkdir", "POST", {}, {"parent": "/123云盘/EMBY", "name": nm})
        assert h.response[0] == 400, nm


def test_cloud_mkdir_ok_in_root(monkeypatch):
    from api import cloud
    monkeypatch.setattr(cloud, "_mgmt_denied", lambda h: False)
    called = {}
    monkeypatch.setattr(cloud.cd2, "create_folder", lambda p, n: called.update(p=p, n=n) or {"status": "0", "success": True})
    h = H()
    cloud.handle(h, "/api/cloud/mkdir", "POST", {}, {"parent": "/123云盘/EMBY/国漫", "name": "新剧"})
    assert h.response[0] == 200
    assert called["p"] == "/123云盘/EMBY/国漫" and called["n"] == "新剧"


# ── cd2api delete-permanent 前缀 ────────────────────────────────────────
def test_cd2_delete_permanent_outside_root_rejected(monkeypatch):
    from api import cd2api
    monkeypatch.setattr(cd2api, "_mgmt_denied", lambda h: False)
    called = {"n": 0}
    monkeypatch.setattr(cd2api.cd2, "delete_permanent", lambda p: called.__setitem__("n", called["n"] + 1) or {"ok": True})
    h = H()
    for bad in ("/etc/passwd", "/123云盘/EMBY/../x", "/root/.ssh/id_rsa"):
        cd2api.handle(h, "/api/cd2/file/delete-permanent", "POST", {},
                      {"path": bad, "confirm": True})
        assert h.response[1]["ok"] is False, bad
    assert called["n"] == 0


def test_cd2_delete_permanent_inside_root_ok(monkeypatch):
    from api import cd2api
    monkeypatch.setattr(cd2api, "_mgmt_denied", lambda h: False)
    got = {}
    monkeypatch.setattr(cd2api.cd2, "delete_permanent", lambda p: got.update(p=p) or {"ok": True})
    h = H()
    cd2api.handle(h, "/api/cd2/file/delete-permanent", "POST", {},
                  {"path": "/123云盘/EMBY/国漫/x.mkv", "confirm": True})
    assert h.response[1]["ok"] is True
    assert got["p"] == "/123云盘/EMBY/国漫/x.mkv"


# ── batch/plan 不再免令牌 ───────────────────────────────────────────────
def test_batch_plan_not_readonly():
    import app as appmod
    assert appmod._is_readonly_post("/api/pan/subscriptions/batch/plan") is False
    assert appmod._is_readonly_post("/api/pan/subscriptions/batch/plan/cancel") is False


# ── batch/plan/cancel owner 校验 ────────────────────────────────────────
def test_cancel_requires_owner(fresh_db):
    from api import subs_batch
    # 造一个带 owner 的 job
    detail = {"ts": 1.0, "total": 1, "order": [1], "results": {}, "cancel": False,
              "error": "", "subs": {}, "status": "running", "owner": "abc123"}
    import api.subs as _T
    jid = fresh_db.add_job(_T._BATCH_JOB_KIND, "批量预演", "running", "x", detail=detail)
    h = H()
    # 无 owner → 403
    subs_batch._h_batch_plan_cancel(h, "/api/pan/subscriptions/batch/plan/cancel", "POST", {}, {"job": str(jid)}, False)
    assert h.response[0] == 403
    # 错误 owner → 403
    subs_batch._h_batch_plan_cancel(h, "/api/pan/subscriptions/batch/plan/cancel", "POST", {}, {"job": str(jid), "owner": "wrong"}, False)
    assert h.response[0] == 403
    # 正确 owner → 200
    subs_batch._h_batch_plan_cancel(h, "/api/pan/subscriptions/batch/plan/cancel", "POST", {}, {"job": str(jid), "owner": "abc123"}, False)
    assert h.response[0] == 200


# ── library gzip 上限 ───────────────────────────────────────────────────
def test_library_audit_import_gzip_bomb_limit(monkeypatch):
    from api import library
    # 构造一个解压后 > 64MB 的 gzip
    big = b"a" * (65 * 1024 * 1024)
    gz = gzip.compress(big)
    h = H(headers={"X-SubHub-Import": "1"})
    library.handle(h, "/api/library/audit/import", "POST", {}, {"_raw": gz})
    assert h.response[0] == 400
    assert "过大" in h.response[1]["error"]


def test_library_audit_import_normal_gzip(monkeypatch):
    from api import library
    from services import library_audit
    monkeypatch.setattr(library_audit, "save_audit", lambda d: True)
    monkeypatch.setattr(library_audit, "recheck_audit", lambda: {"ok": True})
    payload = gzip.compress(json.dumps({"items": [{"name": "a", "path": "/x"}]}).encode())
    h = H(headers={"X-SubHub-Import": "1"})
    library.handle(h, "/api/library/audit/import", "POST", {}, {"_raw": payload})
    assert h.response[0] == 200


# ── downloads target 校验 ───────────────────────────────────────────────
def test_validate_target():
    from api import downloads
    assert downloads._validate_target("国漫/某剧 (2025)") == ("国漫/某剧 (2025)", True)
    assert downloads._validate_target("/国漫//某剧/") == ("国漫/某剧", True)
    assert downloads._validate_target("") == ("", True)
    assert downloads._validate_target("a/../b") == ("", False)
    assert downloads._validate_target("/etc") == ("etc", True)   # 归一成相对，被根限定
    assert downloads._validate_target("a\x00b") == ("", False)


def test_fastsave_rejects_dotdot_target(monkeypatch):
    from api import downloads
    h = H()
    downloads.handle(h, "/api/downloads/fastsave", "POST", {},
                     {"url": "https://x", "target": "../../etc"})
    assert h.response[0] == 400
    assert "target" in h.response[1]["error"].lower() or "非法" in h.response[1]["error"]

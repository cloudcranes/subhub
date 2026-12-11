"""task-39（A-architecture P1/P2）加固单元测试。

覆盖 A-01/A-02/A-06/A-07/A-16/A-17/A-18/A-23/A-24。全部使用 monkeypatch 隔离
网络与子进程，不触碰生产环境。
"""
import os
import stat

import pytest


class H:
    """最小 HTTP handler 替身：捕获 _json(code, obj)。"""

    def __init__(self, client_address=("127.0.0.1", 12345), headers=None):
        self.response = None
        self.client_address = client_address
        self.headers = headers or {}

    def _json(self, code, obj):
        self.response = (code, obj)
        return True


# ── A-18 safe_int ────────────────────────────────────────────────────────────
def test_safe_int_ok_invalid_and_clamp(monkeypatch):
    from core import config

    monkeypatch.setitem(config.ENV, "T39_A", "42")
    assert config.safe_int("T39_A", 1) == 42

    monkeypatch.setitem(config.ENV, "T39_B", "not-a-number")
    assert config.safe_int("T39_B", 7) == 7  # 坏值回退默认

    monkeypatch.setitem(config.ENV, "T39_C", "999")
    assert config.safe_int("T39_C", 1, 1, 64) == 64  # 上夹

    monkeypatch.setitem(config.ENV, "T39_D", "-5")
    assert config.safe_int("T39_D", 1, 0, 100) == 0  # 下夹

    monkeypatch.setitem(config.ENV, "T39_E", "")
    assert config.safe_int("T39_E", 5) == 5


def test_state_port_is_int():
    from core import state
    assert isinstance(state.PORT, int)
    assert 1 <= state.PORT <= 65535


# ── A-16 权限 0600 / 0700 ────────────────────────────────────────────────────
def test_accesstoken_file_mode_0600(tmp_path, monkeypatch):
    from core import accesstoken
    tf = tmp_path / "access_token.txt"
    monkeypatch.setattr(accesstoken, "TOKEN_FILE", str(tf))
    accesstoken._write("s3cret")
    mode = stat.S_IMODE(os.stat(str(tf)).st_mode)
    assert mode == 0o600
    assert tf.read_text().strip() == "s3cret"


def test_atomic_write_lines_mode_0600_dir_0700(tmp_path):
    from api import settings
    sub = tmp_path / "envdir"
    sub.mkdir()
    envfile = sub / ".env"
    envfile.write_text("A=1\n")
    settings._atomic_write_lines(str(envfile), ["A=2", "B=3"])
    assert stat.S_IMODE(os.stat(str(envfile)).st_mode) == 0o600
    assert stat.S_IMODE(os.stat(str(sub)).st_mode) == 0o700
    assert envfile.read_text().splitlines() == ["A=2", "B=3"]


# ── A-06 fast123 ok 语义 ─────────────────────────────────────────────────────
def test_save_manifest_all_miss_not_ok(monkeypatch):
    from services import fast123
    monkeypatch.setattr(fast123.pan123, "ensure_folder_path", lambda base, d: "0")
    monkeypatch.setattr(fast123.pan123, "upload_request",
                        lambda pid, name, size, md5: {"Reuse": False})
    files = [{"name": "a.mp4", "rel": "a.mp4", "size": 1, "md5": "m" * 32}]
    r = fast123.save_manifest(files)
    assert r["ok"] is False
    assert r["status"] == "all_miss"
    assert r["partial"] is True
    assert r["reused_count"] == 0 and r["need_download_count"] >= 1


def test_save_manifest_reuse_ok(monkeypatch):
    from services import fast123
    monkeypatch.setattr(fast123.pan123, "ensure_folder_path", lambda base, d: "0")
    monkeypatch.setattr(fast123.pan123, "upload_request",
                        lambda pid, name, size, md5: {"Reuse": True, "Info": {"FileId": "9"}})
    files = [{"name": "a.mp4", "rel": "a.mp4", "size": 1, "md5": "m" * 32},
             {"name": "b.mp4", "rel": "b.mp4", "size": 1, "md5": "n" * 32}]
    r = fast123.save_manifest(files)
    assert r["ok"] is True and r["status"] == "ok"
    assert r["reused_count"] == 2 and r["truncated"] is False


def test_save_manifest_truncated_not_ok(monkeypatch):
    from services import fast123
    monkeypatch.setattr(fast123.pan123, "ensure_folder_path", lambda base, d: "0")
    monkeypatch.setattr(fast123.pan123, "upload_request",
                        lambda pid, name, size, md5: {"Reuse": True, "Info": {"FileId": "9"}})
    files = [{"name": "a%d.mp4" % i, "rel": "a%d.mp4" % i, "size": 1, "md5": "m" * 32}
             for i in range(3)]
    r = fast123.save_manifest(files, max_files=1)
    assert r["ok"] is False
    assert r["truncated"] is True
    assert r["status"] == "truncated"
    assert r["processed_count"] == 1 and r["total"] == 3


def test_save_123_share_fail_not_ok(monkeypatch):
    from services import fast123
    monkeypatch.setattr(fast123, "preview_123",
                        lambda *a, **k: {"ok": True, "share_key": "K", "top_name": "Show",
                                         "files": [{"name": "E01.mp4", "rel": "Show/E01.mp4"}]})
    monkeypatch.setattr(fast123.pan123, "ensure_folder_path", lambda base, d: "0")
    monkeypatch.setattr(fast123.pan123, "save_share", lambda *a, **k: (False, "", "boom"))
    r = fast123.save_123_share("K", rename=False)
    assert r["ok"] is False
    assert r["fail_count"] == 1 and r["saved_count"] == 0


# ── A-07 cd2x.stage 检测非目录新增 ───────────────────────────────────────────
def test_cd2x_stage_detects_new_file(monkeypatch):
    from services import cd2x
    monkeypatch.setattr(cd2x, "new_slot", lambda: "/slot")
    monkeypatch.setattr(cd2x.time, "sleep", lambda *_: None)
    seq = {0: [], 1: [{"name": "movie.mp4", "isDirectory": False,
                       "fullPath": "/slot/movie.mp4"}]}
    calls = {"n": 0}

    def fake_list(path, force=True):
        i = calls["n"]
        calls["n"] += 1
        return {"files": seq.get(i, seq[1])}

    monkeypatch.setattr(cd2x.cd2, "list_dir", fake_list)
    monkeypatch.setattr(cd2x.cd2, "add_shared_link", lambda *a, **k: {"ok": True})
    r = cd2x.stage("http://x")
    assert r["ok"] is True
    assert r["path"] == "/slot/movie.mp4"
    assert r["count"] == 1


# ── A-24 reap 范围校验 / 确认 / cd2 删除确认 ────────────────────────────────
def test_reap_argv_ok_bounds():
    from api import reap
    assert reap._reap_argv_ok({})[0] is True
    assert reap._reap_argv_ok({"min_age_days": 10})[0] is True
    assert reap._reap_argv_ok({"min_age_days": -1})[0] is False
    assert reap._reap_argv_ok({"limit_gb": 10 ** 9})[0] is False
    assert reap._reap_argv_ok({"older_days": "x"})[0] is False


def test_reap_apply_needs_confirm_and_range(fresh_db):
    from api import reap
    h = H()
    reap.handle(h, "/api/reap/apply", "POST", {}, {})
    assert h.response[1]["ok"] is False and "confirm" in h.response[1]["error"]

    h2 = H()
    reap.handle(h2, "/api/reap/apply", "POST", {}, {"confirm": True, "min_age_days": 99999})
    assert h2.response[1]["ok"] is False and "越界" in h2.response[1]["error"]


def test_reap_preview_range_reject(fresh_db):
    from api import reap
    h = H()
    reap.handle(h, "/api/reap/preview", "POST", {}, {"min_age_days": -5})
    assert h.response[1]["ok"] is False and "越界" in h.response[1]["error"]


def test_cd2_delete_permanent_needs_confirm(monkeypatch):
    from api import cd2api
    monkeypatch.setattr(cd2api, "_mgmt_denied", lambda h: False)
    called = {"n": 0}
    monkeypatch.setattr(cd2api.cd2, "delete_permanent",
                        lambda p: called.__setitem__("n", called["n"] + 1) or {"ok": True})
    h = H()
    cd2api.handle(h, "/api/cd2/file/delete-permanent", "POST", {}, {"path": "/123云盘/EMBY/国漫/x.mkv"})
    assert h.response[1]["ok"] is False and "confirm" in h.response[1]["error"]
    assert called["n"] == 0  # 未确认时不得执行删除

    # Phase4：超出媒体库根的路径即使确认也必须拒绝
    hx = H()
    cd2api.handle(hx, "/api/cd2/file/delete-permanent", "POST", {}, {"path": "/etc/passwd", "confirm": True})
    assert hx.response[1]["ok"] is False
    assert called["n"] == 0

    h2 = H()
    cd2api.handle(h2, "/api/cd2/file/delete-permanent", "POST", {}, {"path": "/123云盘/EMBY/国漫/x.mkv", "confirm": True})
    assert called["n"] == 1


# ── A-17 settings 越界拒绝 ───────────────────────────────────────────────────
def test_settings_post_out_of_range_rejected(fresh_db, monkeypatch):
    from api import settings
    from core import config
    monkeypatch.setitem(config.ENV, "PORT", "8788")
    h = H()
    settings.handle(h, "/api/settings", "POST", {}, {"PORT": "99999"})
    code, obj = h.response
    assert obj["ok"] is False and "越界" in obj["error"]
    # 越界必须在写盘前拒绝，ENV 不得被改坏
    assert config.ENV.get("PORT") == "8788"


def test_settings_post_rejects_bad_type(fresh_db, monkeypatch):
    from api import settings
    from core import config
    monkeypatch.setitem(config.ENV, "SOME_KEY", "x")
    h = H()
    settings.handle(h, "/api/settings", "POST", {}, {"SOME_KEY": {"a": 1}})
    assert h.response[1]["ok"] is False and "类型非法" in h.response[1]["error"]


# ── A-01 管理面访问控制 ──────────────────────────────────────────────────────
def test_mgmt_allowed_matrix(monkeypatch):
    import app as appmod
    from core import config

    # 关闭强制鉴权（默认）
    monkeypatch.setitem(config.ENV, "SUBHUB_REQUIRE_AUTH", "0")
    monkeypatch.setitem(config.ENV, "SUBHUB_TRUSTED_PROXIES", "")

    # A-05/D-01：仅回环/unix 视为本机可信；局域网私网直连不再默认放行（需令牌）
    assert appmod._mgmt_allowed(("127.0.0.1", 1), {}, "") is True
    assert appmod._mgmt_allowed(("192.168.1.10", 1), {}, "") is False
    # 私网+正确令牌放行
    assert appmod._mgmt_allowed(("192.168.1.10", 1), {"X-SubHub-Token": "tk"}, "tk") is True
    # 公网来源无令牌拒绝
    assert appmod._mgmt_allowed(("8.8.8.8", 1), {}, "") is False
    # 公网+正确令牌放行
    assert appmod._mgmt_allowed(("8.8.8.8", 1), {"X-SubHub-Token": "tk"}, "tk") is True
    # 公网+错误令牌拒绝
    assert appmod._mgmt_allowed(("8.8.8.8", 1), {"X-SubHub-Token": "bad"}, "tk") is False


def test_mgmt_path_and_trusted_proxy_xff(monkeypatch):
    import app as appmod
    from core import config
    monkeypatch.setitem(config.ENV, "SUBHUB_TRUSTED_PROXIES", "10.0.0.1")
    assert appmod._is_mgmt_path("/api/settings") is True
    assert appmod._is_mgmt_path("/api/settings/categories") is True
    assert appmod._is_mgmt_path("/api/cloudstatus") is True
    assert appmod._is_mgmt_path("/api/xunlei/import") is False
    # 可信代理传入公网 XFF → 视为公网
    assert appmod._is_local_effective(("10.0.0.1", 1),
                                      {"X-Forwarded-For": "8.8.8.8"}) is False
    # 非可信代理的 XFF 被忽略，仍按直连来源判定（A-05：私网不再默认本机）
    assert appmod._is_local_effective(("192.168.1.5", 1),
                                      {"X-Forwarded-For": "8.8.8.8"}) is False


# ── A-02 每任务文件认领隔离 ─────────────────────────────────────────────────
def test_claim_files_isolation():
    from services import xunlei_local as xl
    xl._CLAIMS.clear()
    p = "/spool/a.mp4"
    assert xl._claim_files([p], 1) == [p]
    assert xl._claim_files([p], 2) == []      # 已被 1 认领
    assert xl._claim_files([p], 1) == [p]     # 自己可重复认领
    xl._release_claims(1)
    assert xl._claim_files([p], 2) == [p]     # 释放后 2 可认领
    xl._release_claims(2)
    xl._CLAIMS.clear()


# ── A-23 spool 清理 ─────────────────────────────────────────────────────────
def test_cleanup_task_files_only_under_spool(tmp_path):
    from services import xunlei_local as xl
    spool = tmp_path / "spool"
    sub = spool / "taskdir"
    sub.mkdir(parents=True)
    inside = sub / "a.mp4"
    inside.write_text("x")
    outside = tmp_path / "keep.mp4"
    outside.write_text("y")
    removed = xl.cleanup_task_files([str(inside), str(outside)], str(spool))
    assert removed == 1
    assert not inside.exists()
    assert outside.exists()          # spool 外文件绝不删除
    assert not sub.exists()          # 空目录被清理


def test_cleanup_spool_ttl(tmp_path, monkeypatch):
    from services import xunlei_local as xl
    monkeypatch.setattr(xl, "_spool", lambda: str(tmp_path))
    old = tmp_path / "old.mp4"
    new = tmp_path / "new.mp4"
    old.write_text("o")
    new.write_text("n")
    os.utime(str(old), (1000, 1000))  # 远古 mtime
    removed = xl.cleanup_spool_ttl(1)
    assert removed == 1
    assert not old.exists()
    assert new.exists()


# ── A-03 import_to_123 总 ok 语义（M-03 验收补充） ──────────────────────────
def test_import_to_123_strm_fail_not_ok(tmp_path, monkeypatch):
    from services import xunlei_local as xl
    from services import fast123, normalize, strm
    from core import categories
    cat = categories.CATEGORIES[0]
    f = tmp_path / "x.mp4"
    f.write_text("x")
    monkeypatch.setattr(fast123, "save_local", lambda *a, **k: {"ok": True, "target": "t"})
    monkeypatch.setattr(normalize, "reorganize_show", lambda *a, **k: {"ok": True})
    monkeypatch.setattr(strm, "trigger_and_wait", lambda *a, **k: {"ok": False, "error": "未增长"})
    out = xl.import_to_123(str(f), cat, "x")
    assert out["ok"] is False
    assert out["stage"] == "strm"
    assert "strm" in out["error"]


# ── A-05/D-01：敏感设置接口仅回环/unix 可访问，局域网私网与公网一律 403 ──
def test_settings_local_guard_only_loopback(fresh_db):
    from api import settings
    # 回环可访问
    h = H(("127.0.0.1", 54321))
    settings.handle(h, "/api/settings/categories", "GET", {}, None)
    assert h.response[0] == 200 and h.response[1]["ok"] is True

    # 局域网私网 IP 不再视为本机 → 403
    h2 = H(("192.168.1.50", 1234))
    settings.handle(h2, "/api/settings/auth", "GET", {}, None)
    assert h2.response[0] == 403

    # 公网来源拒绝
    h3 = H(("8.8.8.8", 80))
    settings.handle(h3, "/api/settings/categories", "GET", {}, None)
    assert h3.response[0] == 403


# ── B-P2-11：SUBHUB_TRUSTED_PROXIES="*" 不再信任任意来源的 XFF（防回环伪造绕过）──
def test_bp211_wildcard_proxy_no_xff_trust(monkeypatch):
    import app as appmod
    from core import config
    monkeypatch.setitem(config.ENV, "SUBHUB_TRUSTED_PROXIES", "*")
    # 任意来源伪造 XFF: 127.0.0.1 不再被判本机
    assert appmod._is_local_effective(("8.8.8.8", 1), {"X-Forwarded-For": "127.0.0.1"}) is False

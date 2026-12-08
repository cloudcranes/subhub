"""task-32 安全与迅雷入口修复回归：M-01 / M-02 / M-03 / M-04 / T-05。

覆盖点：
  M-01  xunlei_local.guess_name 从 magnet / ed2k / 普通 URL 推断名称，任何输入不抛。
  M-02  resolve_spool_path 仅放行 spool 目录内真实路径；/api/xunlei/import 拒绝目录外路径；
        api.downloads._local_upload_allowed 仅放行 spool/白名单根目录。
  M-03  import_to_123 规范化或 strm 失败时总 ok=False 并给出 stage。
  M-04  api.xunlei._launch 按 dedup_key 去重；/api/xunlei/stop 能取消运行中任务。
  T-05  _phase_done 非数字 progress 不抛；_is_sidecar 过滤侧车；_choose_import_path 多目录；
        fast123.save_local 目录上传跳过 .xlinfo/.sync_info。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import pytest

from services import xunlei_local as xl


# ── M-01 guess_name ───────────────────────────────────────────────────────
def test_guess_name_variants():
    assert xl.guess_name("magnet:?xt=urn:btih:ABCDEF123456&dn=%E5%85%AB%E4%BB%99%EF%BC%81") == "八仙！"
    assert xl.guess_name("magnet:?xt=urn:btih:ABCDEF123456") == "磁力_ABCDEF123456"
    assert xl.guess_name("ed2k://|file|Movie.Name.2024.mkv|12345|HASH|/") == "Movie.Name.2024.mkv"
    assert xl.guess_name("http://host/path/Show.S01E01.mkv") == "Show.S01E01.mkv"
    assert xl.guess_name("") == ""
    assert xl.guess_name(None) == ""
    # 不抛
    assert isinstance(xl.guess_name("::::garbage::::"), str)


# ── M-02 spool 路径校验 ───────────────────────────────────────────────────
def test_resolve_spool_path(tmp_path, monkeypatch):
    monkeypatch.setattr(xl, "_spool", lambda: str(tmp_path))
    inside = tmp_path / "a"
    inside.mkdir()
    assert xl.resolve_spool_path(str(inside)) == os.path.realpath(str(inside))
    assert xl.resolve_spool_path(str(tmp_path)) == os.path.realpath(str(tmp_path))
    assert xl.resolve_spool_path("/etc/passwd") is None
    assert xl.resolve_spool_path("") is None
    assert xl.resolve_spool_path(None) is None


def test_import_endpoint_rejects_outside_spool(monkeypatch):
    import api.xunlei as xu
    monkeypatch.setattr(xu.xunlei_local, "resolve_spool_path", lambda p: None)

    class H:
        def __init__(self):
            self.last = None

        def _json(self, code, obj):
            self.last = (code, obj)

    h = H()
    handled = xu.handle(h, "/api/xunlei/import", "POST", {}, {"path": "/etc/passwd"})
    assert handled is True
    assert h.last[0] == 403 and h.last[1]["ok"] is False


def test_downloads_local_upload_allowed(tmp_path, monkeypatch):
    import api.downloads as dl
    from services import xunlei_local
    monkeypatch.setattr(xunlei_local, "spool_root", lambda: str(tmp_path))
    monkeypatch.setenv("SUBHUB_FASTLOCAL_ROOTS", "")
    inside = tmp_path / "x"
    inside.mkdir()
    assert dl._local_upload_allowed(str(inside)) == os.path.realpath(str(inside))
    assert dl._local_upload_allowed("/etc/passwd") is None
    # 额外白名单根目录
    extra = tmp_path.parent / "extraroot"
    extra.mkdir(exist_ok=True)
    sub = extra / "y"
    sub.mkdir(exist_ok=True)
    monkeypatch.setenv("SUBHUB_FASTLOCAL_ROOTS", str(extra))
    assert dl._local_upload_allowed(str(sub)) == os.path.realpath(str(sub))


# ── M-03 import_to_123 失败纳入总 ok ──────────────────────────────────────
def _setup_import(monkeypatch, tmp_path, norm_ok=True, strm_ok=True, strm_err="strm 未增长（0 → 0）"):
    p = tmp_path / "show"
    p.mkdir()
    (p / "a.mkv").write_bytes(b"x")
    monkeypatch.setattr(xl.categories, "CATEGORIES", ["动画电影"])
    monkeypatch.setattr(xl.categories, "rel", lambda c: "电影/动画电影")
    monkeypatch.setattr(xl.fast123, "save_local", lambda path, target_path="": {"ok": True})
    monkeypatch.setattr(xl.normalize, "reorganize_show", lambda *a, **k: {"ok": norm_ok, "error": "规范化失败X"})
    monkeypatch.setattr(xl.strm, "trigger_and_wait", lambda *a, **k: {"ok": strm_ok, "error": strm_err})
    return p


def test_import_to_123_strm_fail(tmp_path, monkeypatch):
    p = _setup_import(monkeypatch, tmp_path, strm_ok=False)
    r = xl.import_to_123(str(p), "动画电影", "show")
    assert r["ok"] is False and r["stage"] == "strm"
    assert "strm" in r["error"]


def test_import_to_123_normalize_fail(tmp_path, monkeypatch):
    p = _setup_import(monkeypatch, tmp_path, norm_ok=False)
    r = xl.import_to_123(str(p), "动画电影", "show")
    assert r["ok"] is False and r["stage"] == "normalize"


def test_import_to_123_all_ok(tmp_path, monkeypatch):
    p = _setup_import(monkeypatch, tmp_path, norm_ok=True, strm_ok=True)
    r = xl.import_to_123(str(p), "动画电影", "show")
    assert r["ok"] is True and r["target"] == "/123云盘/EMBY/电影/动画电影/show"


# ── M-04 去重 / 取消 ──────────────────────────────────────────────────────
class _FakePool:
    def __init__(self):
        self.tasks = []

    def submit(self, fn):
        self.tasks.append(fn)


def test_launch_dedup_and_stop(monkeypatch):
    import api.xunlei as xu
    xu._ACTIVE.clear()
    monkeypatch.setattr(xu.db, "add_job", lambda *a, **k: 101)
    fp = _FakePool()
    monkeypatch.setattr(xu, "_pool", lambda: fp)
    j1, r1 = xu._launch("t", "x", "url:abc", lambda jid, ev: {"ok": True})
    j2, r2 = xu._launch("t", "x", "url:abc", lambda jid, ev: {"ok": True})
    assert j1 == j2 == 101
    assert r1 is False and r2 is True  # 第二次复用
    assert len(fp.tasks) == 1  # 只提交一次
    ev = xu._find_event(101)
    assert ev is not None and not ev.is_set()

    class H:
        def __init__(self):
            self.last = None

        def _json(self, code, obj):
            self.last = (code, obj)

    h = H()
    handled = xu.handle(h, "/api/xunlei/stop", "POST", {}, {"job_id": 101})
    assert handled is True and h.last[1].get("cancelled") is True
    assert ev.is_set()
    xu._ACTIVE.clear()


def test_run_job_cancel_marks_failed(fresh_db, monkeypatch):
    db = fresh_db
    jid = db.add_job("xunlei_dl", "t", "pending", "m")
    monkeypatch.setattr(xl, "_spool", lambda: "/tmp/xl_spool_test_cancel")
    monkeypatch.setattr(xl, "ensure_spool", lambda: None)
    monkeypatch.setattr(xl, "add_url_task", lambda url, name: {"task": {"id": "t1"}})
    monkeypatch.setattr(xl, "wait_task", lambda *a, **k: {"ok": False, "cancelled": True, "error": "已取消"})
    out = xl.run_job(jid, "magnet:?x", "n", "动画电影", cancel=lambda: True)
    # D-04：取消改为结构化 stopped（不再抛裸 RuntimeError 落到 fail 统计里）
    assert out["ok"] is False and out.get("stopped") is True
    assert out["detail"].get("phase") == "stopped"
    assert db.get_job(jid)["status"] == "stopped"


# ── T-05 细节 ─────────────────────────────────────────────────────────────
def test_phase_done_non_numeric():
    assert xl._phase_done({"phase": "PHASE_TYPE_RUNNING", "progress": "n/a"}) is False
    assert xl._phase_done({"phase": "PHASE_TYPE_RUNNING", "progress": None}) is False
    assert xl._phase_done({"phase": "PHASE_TYPE_COMPLETE", "progress": None}) is True
    assert xl._phase_done({"phase": "PHASE_TYPE_COMPLETE", "progress": 100}) is True


def test_is_sidecar():
    assert xl._is_sidecar("a.mkv.xlinfo")
    assert xl._is_sidecar("b.sync_info")
    assert xl._is_sidecar(".DS_Store")
    assert xl._is_sidecar("Thumbs.db")
    assert xl._is_sidecar("")
    assert not xl._is_sidecar("movie.mkv")


def test_choose_import_path(tmp_path):
    sp = str(tmp_path)
    a = os.path.join(sp, "dir1", "a.mkv")
    b = os.path.join(sp, "dir1", "b.mkv")
    c = os.path.join(sp, "dir2", "c.mkv")
    assert xl._choose_import_path([a], sp) == a
    assert xl._choose_import_path([a, b], sp) == os.path.join(sp, "dir1")
    # 不同父目录 → 公共根即 sp → 退回首文件目录
    assert xl._choose_import_path([a, c], sp) == os.path.join(sp, "dir1")


def test_fast123_save_local_skips_sidecar(tmp_path, monkeypatch):
    from services import fast123 as f123
    import services.cd2x as cd2x
    d = tmp_path / "show"
    d.mkdir()
    (d / "a.mkv").write_bytes(b"1")
    (d / "a.mkv.xlinfo").write_bytes(b"2")
    (d / "x.sync_info").write_bytes(b"3")
    up = []
    monkeypatch.setattr(cd2x, "upload_local", lambda p2, sub, name="": up.append(p2) or {"ok": True})
    r = f123.save_local(str(d), target_path="EMBY/x/show")
    assert r["ok"] is True
    assert len(up) == 1 and up[0].endswith("a.mkv")


# ── P1-11 失败状态统一为 fail（/api/tasks 不再显示 pending）───────────────
def test_run_job_failure_status_is_fail_not_pending(fresh_db, tmp_path, monkeypatch):
    """run_job 失败时写标准终态 'fail'；/api/tasks 将其计入 fail，不再落入 pending。"""
    import api.tasks as tasks

    db = fresh_db
    monkeypatch.setattr(xl, "_spool", lambda: str(tmp_path))
    monkeypatch.setattr(xl, "ensure_spool", lambda: None)

    def _boom(url, name=""):
        raise RuntimeError("add_url_task boom")
    monkeypatch.setattr(xl, "add_url_task", _boom)

    jid = db.add_job("xunlei_dl", "magnet:?xt=urn:btih:DEADBEEF", "running", "迅雷下载排队中")

    payload = xl.run_job(jid, "magnet:?xt=urn:btih:DEADBEEF", "测试任务", "电影")
    assert payload["ok"] is False

    # 后端落库状态应为标准 'fail'（而不是旧的 'failed'）
    assert db.get_job(jid)["status"] == "fail"

    # /api/tasks 汇总：该任务计入 fail，pending 不应包含它
    class H:
        def __init__(self):
            self.code = None
            self.obj = None

        def _json(self, code, obj):
            self.code, self.obj = code, obj

    h = H()
    handled = tasks.handle(h, "/api/tasks", "GET", {}, {})
    assert handled is True and h.code == 200
    statuses = [j.get("status") for j in h.obj["jobs"]]
    assert "fail" in statuses and "failed" not in statuses
    assert h.obj["summary"]["fail"] >= 1
    assert h.obj["summary"]["pending"] == 0

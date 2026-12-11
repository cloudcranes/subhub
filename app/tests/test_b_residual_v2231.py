"""task-58（v2.23.1 Phase 9）B 路残余修复回归测试。

覆盖 D-10（删 123 原生离线死代码）、D-11（no_source vs source_error）、
D-12（批量预演同步兜底超时 ≤10s）、D-14（status/stage 一致）、D-21（strm 年份精确匹配）、
D-24（旧下载器默认停用）、D-28（取消位清理）、D-29（单一 meta 预热调度）。
"""
import importlib
import os
import threading

import pytest

from core import config


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


# ───────────────────────── D-10：离线死代码已删除 ─────────────────────────
def test_d10_offline_keys_and_module_removed():
    for k in ("PAN123_OFFLINE_ENABLED", "PAN123_OFFLINE_TIMEOUT", "PAN123_OFFLINE_POLL"):
        assert k not in config.ENV, "config 不应再含 %s" % k
    with pytest.raises(ModuleNotFoundError):
        importlib.import_module("services.pan123_offline")


# ───────────────────────── D-11：源异常区分 ─────────────────────────
def test_d11_source_error_vs_no_source():
    from services import transfer
    # 全部源成功 → no_source
    transfer._src_reset()
    transfer._src_ok("cloudsaver", 0)
    res = transfer.source_error_result({"ok": False, "msg": "123 无可用候选"})
    assert res["no_source"] is True and res["source_error"] is False
    # 任一上游异常 → source_error，带 errors
    transfer._src_reset()
    transfer._src_fail("cloudsaver", RuntimeError("上游 502"))
    res2 = transfer.source_error_result({"ok": False, "msg": "x"})
    assert res2["source_error"] is True and res2["no_source"] is False
    assert res2["errors"] and "上游 502" in res2["msg"]
    assert res2.get("source_status", {}).get("cloudsaver", {}).get("ok") is False


def test_d11_candidates_does_not_cache_on_source_error(monkeypatch):
    from services import transfer
    from integrations import pan
    transfer._CAND_CACHE.clear()
    monkeypatch.setitem(config.ENV, "JIAOFU_ENABLED", "0")

    def _boom(*a, **k):
        raise RuntimeError("network down")

    monkeypatch.setattr(pan, "cs_search_links", _boom)
    monkeypatch.setattr(pan, "pansou_search", _boom)
    monkeypatch.setattr(transfer, "_btn_apply", lambda kw, c: c)
    monkeypatch.setattr(transfer, "guards", type("G", (), {"filter_candidates": staticmethod(lambda c: [])})())
    monkeypatch.setattr(transfer, "_apply_layers", lambda sub, cands: cands)

    sub = {"keyword": "某剧", "name": "某剧", "media_type": "tv"}
    out = transfer._candidates(sub)
    assert out == []
    st = transfer.last_source_status()
    assert st["failed"] >= 1 and st["errors"]
    # 上游异常不得写候选缓存
    assert len(transfer._CAND_CACHE) == 0


# ───────────────────────── D-12：同步兜底超时 ≤10s ─────────────────────────
def test_d12_sync_plan_timeout_capped_and_pending(monkeypatch):
    from api import subs
    captured = {}

    def _fake_wait(futs, timeout=None):
        captured["timeout"] = timeout
        return set(), list(futs)  # 全部未完成 → 触发 preparing 分支

    monkeypatch.setattr(subs, "_cf_wait", _fake_wait)
    monkeypatch.setattr(subs, "_batch_plan_summary", lambda x: {"id": x["id"], "ok": True})
    monkeypatch.setattr(subs.db, "list_pan_subs",
                        lambda: [{"id": 1, "name": "a"}, {"id": 2, "name": "b"}])
    monkeypatch.setitem(config.ENV, "SUBHUB_BATCH_PLAN_WAIT", "8")
    h = _H()
    assert subs._h_batch_plan(h, "/api/pan/subscriptions/batch/plan", "POST", {},
                              {"sync": True}, None) is True
    assert h.code == 200
    assert captured["timeout"] <= 10
    assert all(x.get("preparing") for x in h.obj["results"])


# ───────────────────────── D-14：status/stage 一致 ─────────────────────────
def test_d14_add_job_stage_follows_status(fresh_db):
    db = fresh_db
    j1 = db.add_job("k", "t", "running", "m")
    j2 = db.add_job("k", "t", "queued", "m")
    j3 = db.add_job("k", "t", "done", "m")
    assert db.get_job(j1)["stage"] == "running"
    assert db.get_job(j2)["stage"] == "queued"
    assert db.get_job(j3)["stage"] == "done"
    # 显式 stage 仍可覆盖
    j4 = db.add_job("k", "t", "running", "m", stage="organizing")
    assert db.get_job(j4)["stage"] == "organizing"


# ───────────────────────── D-21：strm 年份精确匹配 ─────────────────────────
def test_d21_strm_year_exact_match(monkeypatch, tmp_path):
    import core.categories as C
    from services import strm
    monkeypatch.setattr(C, "rel", lambda cat: "测试")
    monkeypatch.setattr(config, "g", lambda k, d=None: str(tmp_path) if k == "STRM_ROOT" else d)
    base = tmp_path / "测试"
    (base / "剧名 (2021)").mkdir(parents=True)
    (base / "剧名 (2021)" / "e1.strm").write_text("x")
    (base / "剧名 (2019)").mkdir(parents=True)
    (base / "剧名 (2019)" / "e2.strm").write_text("x")
    (base / "剧名 (2019)" / "sub").mkdir()
    (base / "剧名 (2019)" / "sub" / "e3.strm").write_text("x")

    d2021 = strm._strm_dir_for("x", "剧名 (2021)")
    assert d2021 and d2021.endswith("剧名 (2021)")
    # 只统计 2021，不串到 2019
    assert strm._strm_count_for("x", "剧名 (2021)") == 1
    detail = {}
    # 无年份走别名兜底；文件数含多级子目录（2019 有 2 个）
    assert strm._strm_count_for("x", "剧名 (2019)", detail) == 2
    assert detail["strm_dir"].endswith("剧名 (2019)")


# ───────────────────────── D-24：旧下载器默认停用 ─────────────────────────
def test_d24_legacy_downloader_gate(monkeypatch):
    from api import downloads
    monkeypatch.setitem(config.ENV, "SUBHUB_ENABLE_LEGACY_DOWNLOADER", "0")
    assert downloads._legacy_downloader_enabled() is False
    h = _H()
    assert downloads.handle(h, "/api/downloads", "GET", {}, {}) is True
    assert h.code == 403 and "停用" in h.obj["error"]
    monkeypatch.setitem(config.ENV, "SUBHUB_ENABLE_LEGACY_DOWNLOADER", "1")
    assert downloads._legacy_downloader_enabled() is True


# ───────────────────────── D-28：取消位清理 ─────────────────────────
def test_d28_transfer_stop_clears_cancel_for_non_running(fresh_db, monkeypatch):
    from services import transfer
    from api import subs
    db = fresh_db
    jid = int(db.add_job("pan_transfer", "x", "done", "ok"))
    assert transfer.request_cancel_job(jid) is True
    key = "j:%d" % jid
    assert key in transfer._CANCEL
    h = _H()
    assert subs._h_transfer_stop(h, "/api/pan/transfer/stop", "POST", {},
                                 {"job_id": jid}, None) is True
    assert h.code == 200
    # 非运行/排队 job 的取消位应被立即清理，避免泄漏
    assert key not in transfer._CANCEL


def test_d28_running_cancel_kept(fresh_db):
    from services import transfer
    from api import subs
    db = fresh_db
    jid = int(db.add_job("pan_transfer", "x", "running", "ok"))
    h = _H()
    try:
        subs._h_transfer_stop(h, "/api/pan/transfer/stop", "POST", {}, {"job_id": jid}, None)
        assert ("j:%d" % jid) in transfer._CANCEL  # 运行中保留，由 worker 消费后清理
    finally:
        transfer.clear_cancel_job(jid)


# ───────────────────────── D-29：单一 meta 预热调度 ─────────────────────────
def test_d29_single_meta_warm_scheduler():
    import app
    import api.subs as S
    assert not hasattr(app, "_warm_meta_loop"), "app 不应再有独立 _warm_meta_loop"
    assert hasattr(S, "_meta_warm_loop"), "meta 预热应统一在 api.subs"
    src = open(app.__file__, encoding="utf-8").read()
    assert "def _warm_meta_loop" not in src
    assert "target=_warm_meta_loop" not in src
    assert "subs._start_meta_warm()" in src


# ───────────────────────── D4-P2-9：_h_transfer 参数校验 ─────────────────────────
def _transfer_h():
    h = _H()
    return h


def test_d4p29_transfer_rejects_bad_category(monkeypatch):
    from api import subs_run
    h = _transfer_h()
    ok = subs_run._h_transfer(h, "/api/pan/transfer", "POST", {},
                              {"shareCode": "abc", "category": "../../evil"}, None)
    assert ok is True
    assert h.code == 400 and "分类" in (h.obj or {}).get("error", "")


def test_d4p29_transfer_rejects_overlong_name(monkeypatch):
    from api import subs_run
    h = _transfer_h()
    ok = subs_run._h_transfer(h, "/api/pan/transfer", "POST", {},
                              {"shareCode": "abc", "name": "x" * 300}, None)
    assert ok is True
    assert h.code == 400 and "name" in (h.obj or {}).get("error", "")


def test_d4p29_transfer_rejects_bad_picks(monkeypatch):
    from api import subs_run
    h = _transfer_h()
    ok = subs_run._h_transfer(h, "/api/pan/transfer", "POST", {},
                              {"shareCode": "abc", "picks": [""]}, None)
    assert ok is True
    assert h.code == 400 and "picks" in (h.obj or {}).get("error", "")


def test_d4p29_transfer_rejects_nonstring_sharecode(monkeypatch):
    from api import subs_run
    h = _transfer_h()
    ok = subs_run._h_transfer(h, "/api/pan/transfer", "POST", {},
                              {"shareCode": 12345}, None)
    assert ok is True
    assert h.code == 400 and "shareCode" in (h.obj or {}).get("error", "")


def test_cp26_cancel_during_merge_not_marked_done(tmp_path, monkeypatch):
    """C-P2-26：合并阶段到达的取消不应被吞成 done。模拟多连接下载完成后，
    在置 done 前状态变为 cancelled → 应清理最终文件并返回 cancelled。"""
    import services.downloader as D
    path = str(tmp_path / "f.bin")
    total = 1024 * 1024
    with open(path + ".part", "wb") as f:
        f.write(b"\0" * total)
    monkeypatch.setattr(D, "_supports_range", lambda u: False)   # conn=1 单片
    calls = {"n": 0}
    def _one(tid):
        calls["n"] += 1
        # pre 复查返回 downloading（下载循环正常结束），post 复查返回 cancelled
        return {"status": "downloading"} if calls["n"] == 1 else {"status": "cancelled"}
    monkeypatch.setattr(D, "_one", _one)
    monkeypatch.setattr(D, "_set", lambda tid, **kv: None)
    monkeypatch.setattr(D, "_dl_touch", lambda tid: None)
    monkeypatch.setattr(D, "_dl_meta_rm", lambda mp: None)
    # 分片已完成：done=[total] → tot==total，跳过 size-mismatch
    monkeypatch.setattr(D, "_dl_resume_plan", lambda *a, **k: ([total], path + ".meta"))
    monkeypatch.setattr(D.time, "sleep", lambda s: None)
    def _fake_thread(*a, **k):
        return type("T", (), {"daemon": True, "start": lambda self: None,
                              "is_alive": lambda self: False, "join": lambda self, **kw: None})()
    monkeypatch.setattr(D.threading, "Thread", _fake_thread)
    ret = D._download_file(1, "http://x/y", path, total)
    assert ret == "cancelled"
    assert not __import__("os").path.exists(path)

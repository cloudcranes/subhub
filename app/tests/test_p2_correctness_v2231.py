"""v2.23.1 Phase 5 · P2 正确性/并发回归测试（A-14/A-15/A-16/A-17/A-18/A-19/A-36）。

全部外部依赖用 monkeypatch 打桩，DB 走 conftest 的临时库，不触碰真实网络/磁盘。
"""
import threading
import time

import pytest

import services.transfer as T


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _clean_sid(transfer, sid):
    for _m in ("_ORPHAN", "_LEASE_KEEP", "_RUN_LOCKS", "_COOLDOWN"):
        _d = getattr(transfer, _m, None)
        if hasattr(_d, "pop"):
            _d.pop(sid, None)


# ───────────────────────────── A-14：job_id 贯穿 ─────────────────────────────
def test_a14_job_id_threaded_to_transfer_and_cur_job(fresh_db, monkeypatch):
    """_run_pan 生成的 jid 必须作为 job_id 显式传入 _transfer，且执行线程 _cur_job() 一致。"""
    from services import transfer
    db = fresh_db
    sid = int(db.add_pan_sub("A14", "a14kw", "tv"))
    _clean_sid(transfer, sid)
    monkeypatch.setattr(transfer, "run_max_seconds", lambda: 10)

    # 用真实 add_job 生成 jid，同时记录它，避免伪造不存在 job 触发 update_job 副作用。
    _real_add = transfer.db.add_job
    captured = {}

    def _wrap_add(*a, **k):
        jid = _real_add(*a, **k)
        captured["jid"] = jid
        return jid

    monkeypatch.setattr(transfer.db, "add_job", _wrap_add)

    def _ft(sub, apply, season=None, job_id=None):
        captured["jid_arg"] = job_id
        captured["cur"] = transfer._cur_job()
        return {"ok": True, "moved": ["S01E01"], "moved_count": 1,
                "skipped_count": 0, "missing_count": 0, "still_missing": [], "ranking": []}

    monkeypatch.setattr(transfer, "_transfer", _ft)
    ret = transfer._run_pan(sid, False)   # 预演分支，避免成功入库/通知副作用
    assert ret is not False, "预演不应被判为未获得执行权"
    assert captured.get("jid", 0) > 0
    assert captured.get("jid_arg") == captured.get("jid"), "job_id 未传入 _transfer：%r" % (captured,)
    assert captured.get("cur") == captured.get("jid"), "执行线程 _cur_job() 未贯通：%r" % (captured,)


def test_a14_set_cur_jobid_roundtrip_and_cleanup():
    from services import transfer
    transfer._set_cur_jobid(1234)
    assert transfer._cur_job() == 1234
    transfer._set_cur_jobid(0)
    assert transfer._cur_job() == 0


# ──────────────────────── A-15：_move_picks_from_tmp ok 判定 ─────────────────
def _stub_move_env(monkeypatch, *, ex_names, move_results):
    from services import transfer, normalize, episodes
    # _move_picks_from_tmp 现今会在集级去重阶段调用 resolve_show_dir_multi +
    # _scan_eps_strict（真实 network 扫描）。测试必须同 stub，否则会走真实 123 列举：
    # 无凭据时抛「未配置」，有凭据时打到真实接口 —— 两者都会让断言失真。
    monkeypatch.setattr(episodes, "resolve_show_dir_multi", lambda cat, names: ("123", "剧X"))
    monkeypatch.setattr(episodes, "_scan_eps_strict", lambda fid: set())
    monkeypatch.setattr(transfer.guards, "check_space", lambda need: (True, "ok"))
    monkeypatch.setattr(transfer.guards, "cross_dir_dupes", lambda cat, pn, bases: [])
    monkeypatch.setattr(transfer, "_cd2_list_dirs",
                        lambda catpath, retries=1: [{"name": "剧X", "path": "/123云盘/EMBY/tv/剧X"}])
    monkeypatch.setattr(transfer.cd2, "create_folder", lambda *a, **k: None)
    monkeypatch.setattr(transfer.cd2, "list_dir",
                        lambda path, force=False: {"status": "0",
                                                   "files": [{"name": n} for n in ex_names]})
    _it = iter(move_results)

    def _mv(paths, tgt):
        return next(_it)

    monkeypatch.setattr(transfer.cd2, "move_file", _mv)
    monkeypatch.setattr(normalize, "VIDEO_EXTS", {"mp4"})
    monkeypatch.setattr(normalize, "_parse_episode", lambda b: 1)
    monkeypatch.setattr(normalize, "_parse_quality", lambda b: "1080p")
    monkeypatch.setattr(normalize, "_ep_newname", lambda *a, **k: None)
    monkeypatch.setattr(normalize, "_year_of", lambda *a, **k: 2024)
    monkeypatch.setattr(normalize, "reorganize_show", lambda *a, **k: {"msg": "ok"})
    monkeypatch.setattr(transfer, "_season_for", lambda name, base: 0)
    monkeypatch.setattr(transfer, "_ledger", lambda *a, **k: True)
    monkeypatch.setattr(transfer._strm, "_strm_count_for", lambda c, n: 0)
    monkeypatch.setattr(transfer._strm, "trigger", lambda c, n: None)
    monkeypatch.setattr(transfer, "_strm_spot_check", lambda *a, **k: None)


def test_a15_all_move_fail_is_not_ok(monkeypatch, fresh_db):
    _stub_move_env(monkeypatch, ex_names=[],
                   move_results=[{"status": "false", "errmsg": "boom"},
                                 {"status": "false", "errmsg": "boom"}])
    r = T._move_picks_from_tmp("/tmp/x", "tv", "剧X", ["a/01.mp4", "a/02.mp4"], True)
    assert r["ok"] is False
    assert r.get("stage") == "move"
    assert r["moved_count"] == 0 and r["failed_count"] == 2


def test_a15_partial_move_success_is_ok(monkeypatch, fresh_db):
    _stub_move_env(monkeypatch, ex_names=[],
                   move_results=[{"status": "0", "success": True},
                                 {"status": "false", "errmsg": "boom"}])
    r = T._move_picks_from_tmp("/tmp/x", "tv", "剧X", ["a/01.mp4", "a/02.mp4"], True)
    assert r["ok"] is True
    assert r["moved_count"] == 1 and r["failed_count"] == 1


def test_a15_all_exist_is_ok(monkeypatch, fresh_db):
    _stub_move_env(monkeypatch, ex_names=["01.mp4"], move_results=[])
    r = T._move_picks_from_tmp("/tmp/x", "tv", "剧X", ["a/01.mp4"], True)
    assert r["ok"] is True
    assert r["moved_count"] == 0 and r["failed_count"] == 0


# ───────────────────────────── A-16：_copy_result ok 判定 ────────────────────
_GOLDEN_KEYS = {"ok", "msg", "moved", "skipped", "target", "done", "strm_failed"}


def test_a16_copy_result_matrix_and_schema():
    # 保持返回 schema 与既有 golden dict 一致（不新增键，避免等价性回归）
    r = T._copy_result(["a"], [], "t", [], "L")
    assert set(r.keys()) == _GOLDEN_KEYS and r["ok"] is True
    # 全部 skipped 均为已存在/源缺失（expected=0）→ 空操作但仍 ok=True
    assert T._copy_result([], ["01.mp4（已存在）"], "t", [], "L", expected=0)["ok"] is True
    assert T._copy_result([], ["01.mp4（源缺失）"], "t", [], "L", expected=0)["ok"] is True
    # 存在非"已存在/源缺失"的失败跳过 → ok=False
    assert T._copy_result([], ["01.mp4（移动失败：x）"], "t", [], "L", expected=0)["ok"] is False
    # 期望复制(expected>0)但实际 moved==0 → ok=False（防"空操作成功"）
    assert T._copy_result([], ["01.mp4（已存在）"], "t", [], "L", expected=2)["ok"] is False
    # strm 失败即便有 moved 也判失败，且文案不追加空操作说明
    r2 = T._copy_result(["a"], [], "t", ["E"], "L")
    assert r2["ok"] is False and "未实际复制" not in r2["msg"]


# ─────────────────────── A-17：_PLAN_DISK 加锁 + _plan_bg 线程池 ─────────────
def test_a17_plan_disk_concurrent_store_no_error(tmp_path, monkeypatch):
    from services import transfer
    monkeypatch.setattr(transfer, "_PLAN_FILE", str(tmp_path / "plan_cache.json"))
    monkeypatch.setattr(transfer, "_PLAN_DISK", {})

    def _w(i):
        for j in range(10):
            transfer._plan_store("k%d_%d" % (i, j), {"ok": True, "msg": "x"})
            transfer._plan_cache_get("k%d_%d" % (i, j))

    ths = [threading.Thread(target=_w, args=(i,)) for i in range(6)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    d = transfer._plan_disk_load()
    assert len(d) >= 60, "并发写入后 _PLAN_DISK 应包含全部 60 条，实际 %d" % len(d)


def test_a17_plan_bg_dedup_and_uses_pool(monkeypatch):
    from concurrent.futures import ThreadPoolExecutor
    from services import transfer
    # 用独立缓存避免真实磁盘
    monkeypatch.setattr(transfer, "_plan_cache_get", lambda k: None)
    with transfer._PLAN_BUSY_LK:
        transfer._PLAN_BUSY.clear()

    ev = threading.Event()
    calls = []

    def _fake_compute(sub, apply=False):
        calls.append(1)
        ev.wait(2.0)
        return {"ok": True, "msg": "x"}

    monkeypatch.setattr(transfer, "_plan_compute", _fake_compute)
    monkeypatch.setattr(transfer, "_plan_store", lambda k, r: None)

    sub = {"id": 1, "name": "t"}
    transfer._plan_bg(sub, "bgkey")
    transfer._plan_bg(sub, "bgkey")  # 同 key 应被 _PLAN_BUSY 去重，不再提交
    time.sleep(0.05)
    assert len(calls) == 1, "同 key 并发应只起一个后台计算，实际 %d" % len(calls)
    assert isinstance(transfer._plan_pool(), ThreadPoolExecutor)
    ev.set()
    # 等待 busy 清理
    _t0 = time.time()
    while time.time() - _t0 < 2.0:
        with transfer._PLAN_BUSY_LK:
            if "bgkey" not in transfer._PLAN_BUSY:
                break
        time.sleep(0.02)


# ───────────────────────────── A-18：add_job 失败不伪造成功 ──────────────────
def test_a18_add_job_raise_returns_zero_false(monkeypatch):
    from api import downloads

    def _boom(*a, **k):
        raise RuntimeError("addjob boom")

    monkeypatch.setattr(downloads.db, "add_job", _boom)
    jid, ok = downloads._submit("dl_x", "t", lambda: (200, {"ok": True}))
    assert jid == 0 and ok is False


def test_a18_add_job_returns_zero_is_failure(monkeypatch):
    from api import downloads
    monkeypatch.setattr(downloads.db, "add_job", lambda *a, **k: 0)
    jid, ok = downloads._submit("dl_x", "t", lambda: (200, {"ok": True}))
    assert jid == 0 and ok is False


def test_a18_accepted_returns_500_on_create_fail(monkeypatch):
    from api import downloads

    def _boom(*a, **k):
        raise RuntimeError("addjob boom")

    monkeypatch.setattr(downloads.db, "add_job", _boom)
    h = _H()
    downloads._accepted(h, "dl_x", "t", lambda: (200, {"ok": True}))
    assert h.code == 500
    assert h.obj["ok"] is False and "创建失败" in h.obj["error"]


def test_a18_normal_path_returns_jid(monkeypatch):
    from api import downloads
    monkeypatch.setattr(downloads.db, "add_job", lambda *a, **k: 4321)
    monkeypatch.setattr(downloads.db, "update_job", lambda *a, **k: None)
    jid, ok = downloads._submit("dl_x", "t", lambda: (200, {"ok": True}))
    assert jid == 4321 and ok is True


# ───────────────────────────── A-19：空 ids 不当作全部 ──────────────────────
def _enabled_subs(n=2):
    return [{"id": 1000 + i, "name": "订阅%d" % i, "enabled": 1} for i in range(n)]


def test_a19_empty_ids_means_zero(fresh_db, monkeypatch):
    from api import subs as S
    monkeypatch.setattr(S.db, "list_pan_subs", lambda *a, **k: _enabled_subs(2))
    h = _H()
    S._h_batch_run(h, "/api/pan/subscriptions/batch/run", "POST", {}, {"ids": []}, None)
    assert h.code == 200
    assert h.obj["started"] == [] and h.obj["total"] == 0


def test_a19_none_ids_means_all(fresh_db, monkeypatch):
    from api import subs as S
    monkeypatch.setattr(S.db, "list_pan_subs", lambda *a, **k: _enabled_subs(2))
    monkeypatch.setattr(S, "_claim_active", lambda sid: True)
    monkeypatch.setattr(S, "_reserve_slots", lambda n: n)
    monkeypatch.setattr(S.db, "add_pan_run_jobs",
                        lambda pairs: [(sid, 5000 + i) for i, (sid, _n) in enumerate(pairs)])
    monkeypatch.setattr(S, "_submit_prepared", lambda fn, sid: True)
    monkeypatch.setattr(S.transfer, "_run_pan", lambda *a, **k: True)
    h = _H()
    S._h_batch_run(h, "/api/pan/subscriptions/batch/run", "POST", {}, {"ids": None}, None)
    assert h.code == 200
    assert set(h.obj["started"]) == {1000, 1001}


# ───────────────────── A-36：fastlocal 关闭文案 & 死配置说明 ─────────────────
def test_a36_fastlocal_disabled_message(monkeypatch):
    from api import downloads
    monkeypatch.setattr(downloads.config, "g",
                        lambda k, d=None: "0" if k == "XUNLEI_LOCAL_DOWNLOAD_ENABLED" else d)
    h = _H()
    ret = downloads.handle(h, "/api/downloads/fastlocal", "POST", {}, {})
    assert ret is True
    assert h.code == 403
    assert h.obj["error"] == "NAS 本地上传已禁用，请使用 VPS qBittorrent 磁力下载"
    # SUBHUB_FASTLOCAL_ROOTS 仅在开关开启时有效（文档/注释已标注为死配置）
    assert "XUNLEI_LOCAL_DOWNLOAD_ENABLED=1" in (downloads._local_upload_allowed.__doc__ or "")


def test_cp28_success_state_write_failure_does_not_mark_error(fresh_db, monkeypatch):
    """C-P2-8：成功运行中，若 update_job(done) 抛 DB 异常，不应把成功运行改判 error+退避。"""
    import services.transfer as S
    with S._ACTIVE_SIDS_LK:
        S._ACTIVE_SIDS.clear()
    db = fresh_db
    sid = db.add_pan_sub("C28剧", "kw28", "电视剧")
    db.update_pan_sub(sid, enabled=1)

    # _transfer 返回成功（apply=True）→ 走 ok 分支，主状态写 done
    monkeypatch.setattr(S, "_transfer", lambda *a, **k: {"ok": True, "moved": ["x"], "moved_count": 1})

    _orig = db.update_job
    _state = {"n": 0}

    def _boom_once(jid, *a, **k):
        # 只在第一次（主状态写 done）抖一次，模拟瞬时 DB 故障；之后恢复正常。
        _state["n"] += 1
        if _state["n"] == 1:
            raise RuntimeError("db is locked")
        return _orig(jid, *a, **k)
    monkeypatch.setattr(S.db, "update_job", _boom_once)

    # 不应抛异常逃逸
    S._run_pan(sid, True)
    # 关键断言：主状态写虽抖了一次（异常被 try 捕获），但运行未被外层 except 记 error。
    assert _state["n"] >= 1
    row = db.get_pan_sub(sid) or {}
    assert str(row.get("last_status") or "") not in ("error",)

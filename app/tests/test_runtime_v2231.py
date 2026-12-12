"""v2.23.1 Phase2 运行时任务闭环与 qbt 链路回归测试。

覆盖：
- A-06/D-03：空闲点击停止不得置取消位（不毒化下一次运行）；运行中才 request_cancel。
- A-07/D-02：单订阅手动运行预建 job 并返回 job_id；抢锁/租约失败回写 fail，不假 started。
- A-08：qB 密码不进请求 URL/Referer，只在登录表单 body 里（原 VPS argv/env 承接已随 qbt_vps 删除）。
- D-07：cleanup_orphan_runs 对 sid=0 的 job 用 owner 存活判定；有 remote_id 标 orphaned，无则 interrupted；存活 owner 保留 running。
- A-02/D-08：_run_pan 超时孤儿冷却期重跑直接失败并把预建 job 回写 fail；worker finally 必清孤儿标记。
"""
import threading
import time

import pytest


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


@pytest.fixture(autouse=True)
def _clean_state():
    """清零 transfer 模块级跨用例状态（活跃集/孤儿/冷却/租约保留），避免用例间污染。"""
    from services import transfer
    def _clear():
        try:
            with transfer._ACTIVE_SIDS_LK:
                transfer._ACTIVE_SIDS.clear()
        except Exception:
            pass
        try:
            with transfer._ORPHAN_LOCK:
                transfer._ORPHAN.clear()
                transfer._COOLDOWN.clear()
                transfer._LEASE_KEEP.clear()
        except Exception:
            pass
    _clear()
    yield
    _clear()


def _call(api, path, method, q=None, body=None):
    h = _H()
    ret = api.handle(h, path, method, q or {}, body or {})
    return ret, h


# ─────────────────────────── A-06/D-03 停止语义 ───────────────────────────
def test_stop_idle_does_not_poison(fresh_db, monkeypatch):
    from api import subs as api
    from services import transfer
    sid = fresh_db.add_pan_sub("闲置", "kw", category="日番", quality="1080p")
    called = {"n": 0}
    monkeypatch.setattr(transfer, "request_cancel", lambda s: called.__setitem__("n", called["n"] + 1))
    monkeypatch.setattr(api, "_is_pending", lambda s: False)
    ret, h = _call(api, "/api/pan/subscriptions/stop", "POST", body={"id": sid})
    assert ret is True and h.code == 200
    assert h.obj["running"] is False and h.obj["queued"] is False
    # 关键：空闲点击绝不调用 request_cancel
    assert called["n"] == 0


def test_stop_running_sets_cancel_and_stopping(fresh_db, monkeypatch):
    from api import subs as api
    from services import transfer
    sid = fresh_db.add_pan_sub("运行中", "kw", category="日番", quality="1080p")
    fresh_db.claim_pan_sub_run(sid, fresh_db.current_owner(), 7200)
    called = {"n": 0}
    monkeypatch.setattr(transfer, "request_cancel", lambda s: called.__setitem__("n", called["n"] + 1) or True)
    ret, h = _call(api, "/api/pan/subscriptions/stop", "POST", body={"id": sid})
    assert ret is True and h.code == 200
    assert h.obj["running"] is True and h.obj["queued"] is False
    assert called["n"] == 1
    assert fresh_db.get_pan_sub(sid)["last_status"] == "stopping"


# ────────────────────────── A-07/D-02 手动运行预建 job ──────────────────────────
def test_manual_run_prebuilds_job_and_passes_job_id(fresh_db, monkeypatch):
    from api import subs as api
    from services import transfer
    sid = fresh_db.add_pan_sub("手动", "kw", category="日番", quality="1080p")
    captured = {}

    def _fake_submit(fn, s):
        captured["fn"] = fn
        captured["sid"] = s
        return True

    monkeypatch.setattr(api, "_submit_prepared", _fake_submit)
    seen = {}

    def _fake_run_pan(s, ap, job_id=None):
        seen["sid"] = s
        seen["job_id"] = job_id
        return True

    monkeypatch.setattr(transfer, "_run_pan", _fake_run_pan)
    ret, h = _call(api, "/api/pan/subscriptions/%d/run" % sid, "POST", q={"apply": ["0"]})
    assert ret is True and h.code == 200
    assert h.obj["ok"] is True and h.obj["started"] is True
    jid = h.obj["job"]
    assert jid and jid == h.obj["job_id"]
    # 预建的 queued job 行存在且属于该 sid
    with fresh_db.connx() as c:
        row = dict(c.execute("SELECT id,status,sid FROM job WHERE id=?", (jid,)).fetchone())
    assert row["sid"] == sid and row["status"] == "queued"
    # 手动执行 runner：_run_pan 应以相同 job_id 调用（不再 job_id=None 自建）
    captured["fn"]()
    assert seen["sid"] == sid and seen["job_id"] == jid


def test_manual_run_not_granted_writes_fail(fresh_db, monkeypatch):
    from api import subs as api
    from services import transfer
    sid = fresh_db.add_pan_sub("抢锁失败", "kw", category="日番", quality="1080p")
    captured = {}

    def _fake_submit(fn, s):
        captured["fn"] = fn
        return True

    monkeypatch.setattr(api, "_submit_prepared", _fake_submit)
    monkeypatch.setattr(transfer, "_run_pan", lambda s, ap, job_id=None: False)
    ret, h = _call(api, "/api/pan/subscriptions/%d/run" % sid, "POST")
    assert h.obj["ok"] is True and h.obj["started"] is True
    jid = h.obj["job"]
    captured["fn"]()   # runner 执行，_run_pan 返回 False → job 回写 fail
    with fresh_db.connx() as c:
        row = dict(c.execute("SELECT status,message FROM job WHERE id=?", (jid,)).fetchone())
    assert row["status"] == "fail"


def test_manual_run_notfound(fresh_db, monkeypatch):
    from api import subs as api
    ret, h = _call(api, "/api/pan/subscriptions/999999/run", "POST")
    assert ret is True and h.code == 404


# ────────────────────────── A-02/D-08 孤儿冷却 ──────────────────────────
def test_run_pan_cooldown_early_fail(fresh_db, monkeypatch):
    from services import transfer
    sid = fresh_db.add_pan_sub("冷却", "kw", category="日番", quality="1080p")
    jid = fresh_db.add_job("pan_run", "冷却", "queued", "排", sid=sid)
    # 模拟：上一次超时孤儿仍在收尾（_ORPHAN 有标记、冷却未到期）
    with transfer._ORPHAN_LOCK:
        transfer._ORPHAN[sid] = time.time()
        transfer._COOLDOWN[sid] = time.time() + 300
    try:
        res = transfer._run_pan(sid, True, job_id=jid)
        assert res is False
        with fresh_db.connx() as c:
            row = dict(c.execute("SELECT status,message FROM job WHERE id=?", (jid,)).fetchone())
        assert row["status"] == "fail"
        assert "收尾" in (row["message"] or "")
    finally:
        with transfer._ORPHAN_LOCK:
            transfer._ORPHAN.pop(sid, None)
            transfer._COOLDOWN.pop(sid, None)
            transfer._LEASE_KEEP.pop(sid, None)


# ────────────────────────── A-08 qB 凭据不进 URL ──────────────────────────
def test_qbt_pass_only_in_form_body(monkeypatch):
    """A-08：qB 密码不出现于请求 URL/Referer，只放在登录表单 body（POST）里。"""
    from core import config
    from services import qbt_local

    secret = "test-pw-OnlyForUnitTest"
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_URL", "http://127.0.0.1:8091")
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_USER", "admin")
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_PASS", secret)
    seen = {}

    class _Resp:
        status = 200

        def read(self):
            return b"Ok."

        def getheader(self, name, default=""):
            return "SID=abc; path=/" if name.lower() == "set-cookie" else default

    class _Opener:
        def open(self, req, timeout=30):
            seen["url"] = req.full_url
            seen["referer"] = req.get_header("Referer")
            seen["body"] = req.data or b""
            return _Resp()

    c = qbt_local._QbtClient(opener=_Opener())
    assert c.login() is True
    assert secret not in seen["url"] and secret not in (seen["referer"] or "")
    assert secret.encode() in seen["body"]





# ────────────────────────── D-07 重启孤儿判定 ──────────────────────────
def test_orphan_job_marks_orphaned_when_remote(fresh_db):
    jid = fresh_db.add_job("qbt_download", "t", "running", "跑", sid=0,
                           remote_id="hash123", owner="pid:999999:0")
    # R3-P0-4：模拟「上次进程遗留」——ts 改到本进程启动之前
    with fresh_db.connx() as _c:
        _c.execute("UPDATE job SET ts=? WHERE id=?", ("2000-01-01 00:00:00", int(jid)))
    fresh_db.cleanup_orphan_runs()
    with fresh_db.connx() as c:
        row = dict(c.execute("SELECT status,message FROM job WHERE id=?", (jid,)).fetchone())
    assert row["status"] == "orphaned"
    assert "远端" in (row["message"] or "")


def test_orphan_job_interrupted_without_remote(fresh_db):
    jid = fresh_db.add_job("pan_transfer", "t", "running", "跑", sid=0,
                           remote_id="", owner="pid:999998:0")
    # R3-P0-4：模拟「上次进程遗留」——ts 改到本进程启动之前
    with fresh_db.connx() as _c:
        _c.execute("UPDATE job SET ts=? WHERE id=?", ("2000-01-01 00:00:00", int(jid)))
    fresh_db.cleanup_orphan_runs()
    with fresh_db.connx() as c:
        row = dict(c.execute("SELECT status FROM job WHERE id=?", (jid,)).fetchone())
    assert row["status"] == "interrupted"


def test_orphan_job_alive_owner_kept(fresh_db):
    jid = fresh_db.add_job("qbt_download", "t", "running", "跑", sid=0,
                           remote_id="h", owner=fresh_db.current_owner())
    fresh_db.cleanup_orphan_runs()
    with fresh_db.connx() as c:
        row = dict(c.execute("SELECT status FROM job WHERE id=?", (jid,)).fetchone())
    # 归属进程仍存活（本进程）→ 保持 running（暗示 reattach）
    assert row["status"] == "running"


# ────────────────────────── A-07 xunlei._launch 双检去孤儿 ──────────────────────────
def test_xunlei_launch_double_check_deletes_orphan(fresh_db, monkeypatch):
    from api import xunlei
    deleted = []
    monkeypatch.setattr(xunlei.db, "delete_jobs", lambda ids: deleted.extend(ids))
    dkey = "magnet:?xt=race"

    def _fake_add(*a, **k):
        # 模拟竞态：add_job 期间另一线程已登记同名 dedup
        with xunlei._ACTIVE_LOCK:
            xunlei._ACTIVE[dkey] = {"job_id": 999, "event": threading.Event()}
        return 4242

    monkeypatch.setattr(xunlei.db, "add_job", _fake_add)
    try:
        jid, reused = xunlei._launch("qbt_download", "t", dkey, lambda j, e: {"ok": True})
        assert reused is True and jid == 999
        assert deleted == [4242]      # 刚建的 pending 孤儿被删除
    finally:
        with xunlei._ACTIVE_LOCK:
            xunlei._ACTIVE.pop(dkey, None)

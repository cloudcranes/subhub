"""Phase1 后端修复回归测试：FIX-P0-1 / P1-1 / P1-2 / P1-3 / P1-4。

覆盖点：
  P0-1  app._req_authed 本机免鉴权 / 非本机空 token 拒绝（M-05）/ token 匹配放行；
        api.reap._root_allowed 对 py: 通道默认禁用、deploy/cd2 等放行、开关可打开。
  P1-1  update_job 终态回写 stage（skip→skipped、interrupted→failed、partial→done）；
        job_stage_counts 默认全量语义 + active_only 仅非终态；init 回填历史卡 queued 行。
  P1-2  core.log.err 落盘不抛，日志不可写也不抛。
  P1-3  downloader._merge_parts 合并大小正确；模拟中途异常时不残留最终文件/.tmp。
  P1-4  record_item 并发同 key 不抛且只 1 条；init() 幂等（重复 ALTER 被吞）。
"""
import threading

import pytest


def _stage(db, jid):
    with db.connx() as c:
        r = c.execute("SELECT stage, review FROM job WHERE id=?", (jid,)).fetchone()
    return dict(r) if r else {}


# ── FIX-P0-1 ──────────────────────────────────────────────────────────────
def test_req_authed_empty_token_rejects_remote(monkeypatch):
    """M-05：要求鉴权时，空 token（服务端未配置）不得放行非本机来源。"""
    import app as appmod
    monkeypatch.setattr(appmod, "_auth_required", lambda: True)
    # 本机回环 / unix socket 恒放行
    assert appmod._req_authed(("127.0.0.1", 1), {}, "") is True
    assert appmod._req_authed(None, {}, "") is True
    # 非本机 + 空 token → 拒绝
    assert appmod._req_authed(("10.1.2.3", 5), {}, "") is False
    # 非本机 + token 命中放行，不匹配拒绝
    assert appmod._req_authed(("10.1.2.3", 5), {"X-SubHub-Token": "tk"}, "tk") is True
    assert appmod._req_authed(("10.1.2.3", 5), {"Authorization": "Bearer tk"}, "tk") is True
    assert appmod._req_authed(("10.1.2.3", 5), {"X-SubHub-Token": "no"}, "tk") is False
    # 默认免认证（SUBHUB_REQUIRE_AUTH=0）→ 任何来源放行
    monkeypatch.setattr(appmod, "_auth_required", lambda: False)
    assert appmod._req_authed(("10.1.2.3", 5), {}, "") is True


def test_reap_root_allowed_py_gate(monkeypatch):
    import api.reap as reap
    from core import config
    monkeypatch.delenv("SUBHUB_ALLOW_PY", raising=False)
    monkeypatch.setitem(config.ENV, "SUBHUB_ALLOW_PY", "")
    # 默认：py: 高危通道禁用；空/implicit 与受限前缀放行
    assert reap._root_allowed("py:print(1)") is False
    assert reap._root_allowed("PY:__import__('os').system('id')") is False
    assert reap._root_allowed("") is True
    assert reap._root_allowed(None) is True
    # R3-P0-3：deploy: 现为「子命令 + 路径」双重白名单，裸 deploy:/vol3/x 无子命令 → 拒绝
    assert reap._root_allowed("deploy:/vol3/x") is False
    assert reap._root_allowed("deploy:strm-fill:日番/某剧") is True
    # B4-P0-2：cd2: 由「前缀放行」收紧为「只读 op 白名单 + 参数消毒」，非法 payload 一律拒绝
    assert reap._root_allowed("cd2:abc") is False
    assert reap._root_allowed('cd2:{"op":"mounts"}') is True
    assert reap._root_allowed('cd2:{"op":"exportcfg","out":"/tmp/x.tgz"}') is False
    assert reap._root_allowed('cd2:{"op":"delete","path":"/x"}') is False
    assert reap._root_allowed("xl:foo") is False  # A-01：仅 deploy:/cd2: 白名单，其余前缀拒绝
    # 显式开启后放行
    monkeypatch.setenv("SUBHUB_ALLOW_PY", "1")
    assert reap._root_allowed("py:print(1)") is True


# ── FIX-P1-1 ──────────────────────────────────────────────────────────────
def test_update_job_terminal_stage(fresh_db):
    db = fresh_db
    a = db.add_job("k", "a", "running", "go")
    db.update_job(a, "skip", "no source")
    assert _stage(db, a)["stage"] == "skipped"
    b = db.add_job("k", "b", "running", "go")
    db.update_job(b, "interrupted", "killed")
    assert _stage(db, b)["stage"] == "failed"
    c = db.add_job("k", "c", "running", "go")
    # 未知状态兜底 failed（不再保留旧 queued）
    db.update_job(c, "weird_status", "?")
    assert _stage(db, c)["stage"] == "failed"


def test_job_stage_counts_default_and_active(fresh_db):
    db = fresh_db
    # 非终态：organizing + running
    q = db.add_job("k", "q", "running", "go")
    db.set_job_stage(q, "organizing")
    r = db.add_job("k", "r", "running", "go")
    db.update_job(r, "running", "run")
    # 终态：done / skipped
    d = db.add_job("k", "d", "running", "go")
    db.update_job(d, "done", "ok")
    s = db.add_job("k", "s", "running", "go")
    db.update_job(s, "skip", "skip")

    full = db.job_stage_counts()
    act = db.job_stage_counts(active_only=True)
    # 默认全量语义必须保留终态键（兼容 test_stage_c 等既有用例）
    assert full.get("done") == 1
    assert full.get("skipped") == 1
    assert full.get("organizing") == 1
    assert full.get("running") == 1
    # active_only 只含非终态
    assert set(act.keys()) <= {"queued", "running", "organizing"}
    assert act.get("done", 0) == 0 and act.get("skipped", 0) == 0
    # 显式全量接口与默认等价
    assert db.job_stage_all() == full


def test_init_backfill_stuck_queued(fresh_db):
    db = fresh_db
    # 模拟历史脏数据：status=skip/interrupted 却被 add_job 置成 stage=queued
    with db.connx() as c:
        c.execute("INSERT INTO job(ts,kind,target,status,message,stage) VALUES(?,?,?,?,?,?)",
                  (db.now(), "k", "t", "skip", "old", "queued"))
        c.execute("INSERT INTO job(ts,kind,target,status,message,stage) VALUES(?,?,?,?,?,?)",
                  (db.now(), "k", "t", "interrupted", "old", "queued"))
    db.init()  # 触发回填迁移
    with db.connx() as c:
        sk = c.execute("SELECT stage FROM job WHERE status='skip'").fetchone()["stage"]
        it = c.execute("SELECT stage FROM job WHERE status='interrupted'").fetchone()["stage"]
    assert sk == "skipped"
    assert it == "failed"


# ── FIX-P1-2 ──────────────────────────────────────────────────────────────
def test_log_err_writes_and_no_raise(tmp_path, monkeypatch):
    from core import log
    p = tmp_path / "app.log"
    monkeypatch.setenv("SUBHUB_LOG", str(p))
    log.err("unit.test", ValueError("boom"), "k=v")
    txt = p.read_text(encoding="utf-8")
    assert "unit.test" in txt
    assert "ValueError" in txt and "boom" in txt
    # 各种异常入参都不能抛
    log.err("unit.none")
    log.err("unit.obj", object(), {"a": 1})


def test_log_swallows_unwritable(monkeypatch):
    from core import log
    monkeypatch.setenv("SUBHUB_LOG", "/proc/definitely/not/writable/app.log")
    log.err("x", RuntimeError("y"))  # 不应抛异常


# ── FIX-P1-3 ──────────────────────────────────────────────────────────────
def test_merge_parts_success(tmp_path):
    from services import downloader
    p1 = tmp_path / "a.part0"
    p2 = tmp_path / "a.part1"
    p1.write_bytes(b"A" * 1000)
    p2.write_bytes(b"B" * 500)
    out = tmp_path / "final.mkv"
    assert downloader._merge_parts([str(p1), str(p2)], str(out)) is True
    assert out.exists() and out.stat().st_size == 1500
    assert out.read_bytes() == b"A" * 1000 + b"B" * 500


def test_merge_parts_failure_no_final(tmp_path, monkeypatch):
    from services import downloader
    p1 = tmp_path / "b.part0"
    p2 = tmp_path / "b.part1"
    p1.write_bytes(b"A" * 1000)
    p2.write_bytes(b"B" * 500)
    out = tmp_path / "final2.mkv"

    def boom(src, dst, length=0):
        raise IOError("disk full")

    monkeypatch.setattr(downloader.shutil, "copyfileobj", boom)
    with pytest.raises(Exception):
        downloader._merge_parts([str(p1), str(p2)], str(out))
    # 不残留最终文件，也不残留 .tmp
    assert not out.exists()
    assert not (tmp_path / "final2.mkv.tmp").exists()


# ── FIX-P1-4 ──────────────────────────────────────────────────────────────
def test_record_item_concurrent_no_raise(fresh_db):
    db = fresh_db
    errs = []

    def w():
        try:
            db.record_item("hashX", "ep01.mkv", source="quark", sid=1, season=1, episode=1)
        except Exception as e:  # pragma: no cover - 触发即为失败
            errs.append(e)

    ths = [threading.Thread(target=w) for _ in range(20)]
    for t in ths:
        t.start()
    for t in ths:
        t.join()
    assert not errs, errs
    assert db.item_stats()["total"] == 1


def test_init_idempotent(fresh_db):
    db = fresh_db
    db.init()
    db.init()  # 重复 init 不应因 ALTER 重列而抛异常


def test_cp21_schema_version_drift_detected(fresh_db, monkeypatch):
    """C-P2-21：init() 读 user_version 与 _SCHEMA_VERSION 不一致时告警（不阻断）。"""
    db = fresh_db
    db.init()
    # 人为把 user_version 改成离谱值
    with db.connx() as c:
        c.execute("PRAGMA user_version=99")
    warned = []
    monkeypatch.setattr(db.log, "warn", lambda *a, **k: warned.append(a))
    db.init()  # 不应抛异常
    assert any("schema_version" in str(a[0]) for a in warned)

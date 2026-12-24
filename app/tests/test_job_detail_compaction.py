"""方向 5：job.detail 体积治理 —— subs_batch_plan 终态压缩整行订阅快照。

- db.compact_job_detail：subs 整行快照 → 仅 id/name；非重类型/非法输入原样返回。
- _bp_save：running 保留完整快照（重启可恢复），终态落库自动压缩。
- 迁移 7：存量终态 heavy job 压缩，running 与非 heavy 不受影响；幂等。
- init() 按 user_version 在升级时执行该迁移。
"""
import json

from core import db as dbmod


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


_FULL_SUB = {"id": 1, "name": "剧", "keyword": "k", "category": "日番",
             "quality": "1080p", "media_type": "tv", "season": 1,
             "tmdb_id": 0, "enabled": 1, "archived": 0}


def test_compact_job_detail_unit():
    d = {"total": 1, "order": [1], "results": {}, "subs": {"1": dict(_FULL_SUB)}}
    nd, changed = dbmod.compact_job_detail("subs_batch_plan", d)
    assert changed is True
    assert nd["subs"] == {"1": {"id": 1, "name": "剧"}}
    assert nd["total"] == 1 and nd["order"] == [1]
    # 不修改入参
    assert d["subs"]["1"]["keyword"] == "k"
    # 已精简：无变化
    nd2, changed2 = dbmod.compact_job_detail("subs_batch_plan", nd)
    assert changed2 is False and nd2["subs"] == nd["subs"]
    # JSON 字符串输入
    nd3, ch3 = dbmod.compact_job_detail("subs_batch_plan", json.dumps(d, ensure_ascii=False))
    assert ch3 is True and nd3["subs"] == {"1": {"id": 1, "name": "剧"}}
    # 非重类型 / 非法 detail / 无 subs
    assert dbmod.compact_job_detail("pan_run", d) == (d, False)
    assert dbmod.compact_job_detail("subs_batch_plan", "{bad") == ("{bad", False)
    assert dbmod.compact_job_detail("subs_batch_plan", {"total": 1}) == ({"total": 1}, False)


def test_bp_save_compacts_terminal_only(fresh_db):
    from api import subs_batch
    db = fresh_db
    jid = db.add_job("subs_batch_plan", "批量预演", "running", "开始",
                     detail={"ts": 1, "total": 1, "order": [1], "results": {},
                             "subs": {"1": dict(_FULL_SUB)}})
    job = subs_batch._bp_load(jid)
    assert job and job["subs"][1]["keyword"] == "k"

    # running 保存：保留完整快照（重启恢复依赖）
    subs_batch._bp_save(job, status="running", message="进行中 0/1")
    raw = json.loads(db.get_job(jid)["detail"])
    assert raw["subs"]["1"]["keyword"] == "k"

    # 终态保存：subs 压缩为 id/name，结果仍完整
    job["results"][1] = {"id": 1, "name": "剧", "ok": True, "state": "done"}
    subs_batch._bp_save(job, status="done", message="完成（1 项）")
    raw = json.loads(db.get_job(jid)["detail"])
    assert raw["subs"] == {"1": {"id": 1, "name": "剧"}}
    assert raw["results"]["1"]["ok"] is True
    assert raw["done"] == 1 and raw["status"] == "done"
    # 终态后仍可回读状态与名称
    loaded = subs_batch._bp_load(jid)
    assert loaded["status"] == "done" and loaded["subs"][1]["name"] == "剧"


def test_migration_compacts_terminal_heavy_jobs(fresh_db):
    db = fresh_db
    detail = {"total": 1, "subs": {"1": dict(_FULL_SUB)}}
    term = db.add_job("subs_batch_plan", "done", "done", "ok", detail=detail)
    run = db.add_job("subs_batch_plan", "run", "running", "进行中", detail=detail)
    other = db.add_job("pan_run", "x", "done", "ok", detail=detail)
    with db.connx() as c:
        db._m_compact_heavy_job_detail(c)
    assert json.loads(db.get_job(term)["detail"])["subs"] == {"1": {"id": 1, "name": "剧"}}
    assert json.loads(db.get_job(run)["detail"])["subs"]["1"]["keyword"] == "k"
    assert json.loads(db.get_job(other)["detail"])["subs"]["1"]["keyword"] == "k"
    # 幂等：再跑一次结果不变
    before = db.get_job(term)["detail"]
    with db.connx() as c:
        db._m_compact_heavy_job_detail(c)
    assert db.get_job(term)["detail"] == before


def test_init_runs_compaction_migration_on_upgrade(fresh_db):
    db = fresh_db
    detail = {"total": 1, "subs": {"1": dict(_FULL_SUB)}}
    jid = db.add_job("subs_batch_plan", "done", "done", "ok", detail=detail)
    with db.connx() as c:
        c.execute("PRAGMA user_version=%d" % (db._SCHEMA_VERSION - 1))
    db.init()
    assert json.loads(db.get_job(jid)["detail"])["subs"] == {"1": {"id": 1, "name": "剧"}}
    with db.connx() as c:
        assert int(c.execute("PRAGMA user_version").fetchone()[0]) == db._SCHEMA_VERSION

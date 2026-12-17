# -*- coding: utf-8 -*-
"""D 组：磁力编排（magnet_download）单后端 qbt_local 契约。

对应规格第 7 节 D1–D6、D8（D7/D9/D10 直接驱动 qbt_local，见 test_qbt_local.py）。
"""
import json

from core import config, db
from services import magnet_download, qbt_local, sub_magnet

MAGNET = "magnet:?xt=urn:btih:" + "a" * 40


def _enable(monkeypatch, value="1"):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", value)


def _new_job(fresh_db, kind="magnet"):
    return fresh_db.add_job(kind, "test-target", "queued", "任务已提交")


def _row(jid):
    j = db.get_job(jid) or {}
    d = j.get("detail")
    if isinstance(d, str):
        try:
            d = json.loads(d or "{}")
        except Exception:
            d = {}
    return j, (d or {})


def _run(jid, **kw):
    return magnet_download.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", **kw)


# ---------------------------------------------------------------- D1
def test_magnet_dry_run_no_qbt(fresh_db, monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(qbt_local, "run_job",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("dry_run 不应提交本机 qBittorrent")))
    jid = _new_job(fresh_db)
    r = _run(jid, dry_run=True)
    assert r.get("ok") is True
    assert r.get("dry_run") is True
    assert r.get("mode") == "qbt_local"
    row, _det = _row(jid)
    assert row.get("status") == "done"
    assert "本机 qBittorrent 预演完成" in str(row.get("message") or "")


# ---------------------------------------------------------------- D2
def test_magnet_disabled_fails_without_fallback(fresh_db, monkeypatch):
    _enable(monkeypatch, "0")
    jid = _new_job(fresh_db)
    r = _run(jid)
    assert r.get("ok") is False
    assert "磁力下载链路未启用（QBT_LOCAL_ENABLED=0）" in str(r.get("error") or "")
    assert (r.get("detail") or {}).get("phase") == "qbt_disabled"
    assert not r.get("fallback")
    assert "fallback_from" not in (r.get("detail") or {})
    row, _det = _row(jid)
    assert row.get("status") == "fail"


# ---------------------------------------------------------------- D3
def test_magnet_success_passthrough(fresh_db, monkeypatch):
    _enable(monkeypatch)
    payload = {"ok": True, "target": "/transfer/Show.S02E05.mkv",
               "files": [{"src": "Show.S02E05.mkv", "dest": "/transfer/x", "how": "move"}],
               "labels": ["S02E05"], "failed": [], "detail": {"phase": "qbt_done"}}
    monkeypatch.setattr(qbt_local, "run_job", lambda *a, **k: dict(payload))
    jid = _new_job(fresh_db)
    r = _run(jid)
    assert r.get("ok") is True
    assert r.get("mode") == "qbt_local"
    assert r.get("target") == payload["target"]
    assert r.get("files") == payload["files"]
    assert r.get("labels") == ["S02E05"]
    row, _det = _row(jid)
    assert row.get("status") == "done"


# ---------------------------------------------------------------- D4
def test_magnet_infra_error_propagates(fresh_db, monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(qbt_local, "run_job",
                        lambda *a, **k: {"ok": False, "infra": True,
                                         "error": "无法连接本机 qBittorrent"})
    jid = _new_job(fresh_db)
    r = _run(jid)
    assert r.get("ok") is False
    assert r.get("infra") is True
    assert "无法连接" in str(r.get("error") or "")
    row, _det = _row(jid)
    assert row.get("status") == "fail"


def test_sub_magnet_infra_marks_ledger_and_breaks(fresh_db, monkeypatch):
    """D4 后半：infra 失败记台账并中断本批后续磁力。"""
    plan = {"magnet": [{"magnet": MAGNET, "title": "E01", "episodes": ["S02E01"],
                        "info_hash": "a" * 40, "season": 2, "episode": 1},
                       {"magnet": MAGNET.replace("a" * 40, "b" * 40), "title": "E02",
                        "episodes": ["S02E02"], "info_hash": "b" * 40,
                        "season": 2, "episode": 2}],
            "show_dir": "Show (2025)", "covered": ["S02E01", "S02E02"],
            "missing_count": 2, "existing_count": 0}
    monkeypatch.setattr(sub_magnet, "plan_for_sub", lambda sub, apply=True: plan)
    calls = []

    def _run_once(*a, **k):
        calls.append(a)
        return {"ok": False, "infra": True, "error": "磁盘满"}

    monkeypatch.setattr(sub_magnet.magnet_download, "run_job", _run_once)
    marks = []
    monkeypatch.setattr(fresh_db, "magnet_mark",
                        lambda *a, **k: marks.append(a) or True)
    r = sub_magnet.apply_for_sub({"id": 7, "name": "Show", "category": "欧美剧"})
    assert len(calls) == 1, "infra 失败后应中断本批后续磁力"
    # 提交前会先记一条 submitted；infra 失败后必须补记 infra（冷却后重试）
    assert "infra" in [m[3] for m in marks], marks
    assert r["infra_error"] is True
    assert "磁盘满" in r["infra_msg"]


# ---------------------------------------------------------------- D5
def test_magnet_plan_override_and_pack_passthrough(fresh_db, monkeypatch):
    _enable(monkeypatch)
    seen = {}

    def _fake(jid, url, name, category, **kw):
        seen.update(kw)
        seen["url"] = url
        seen["name"] = name
        seen["category"] = category
        return {"ok": True, "labels": ["S02E05"]}

    monkeypatch.setattr(qbt_local, "run_job", _fake)
    name_map = [{"src": "E01.mkv", "dst": "Show.S02E05.mkv", "label": "S02E05"}]
    jid = _new_job(fresh_db)
    r = magnet_download.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧",
                                show_dir="Show (2025)", season=2, episode=5,
                                name_map=name_map, pack=True)
    assert r.get("ok") is True
    plan = seen.get("plan") or {}
    assert plan.get("show") == "Show"
    assert plan.get("year") == "2025"
    assert plan.get("season") == 2
    assert plan.get("episode") == 5
    assert plan.get("target_name") == ""
    assert seen.get("name_map") == name_map
    assert seen.get("pack") is True


def test_magnet_dead_link_meta_timeout_not_infra(fresh_db, monkeypatch):
    """元数据超时属于死链/源失败，不能被兜底误判为 infra。"""
    _enable(monkeypatch)
    monkeypatch.setattr(
        qbt_local, "run_job",
        lambda *a, **k: {"ok": False, "infra": False, "dead": True,
                         "error": "qBittorrent 未在 120 秒内获取到磁力元数据（磁力可能已失效）"})
    jid = _new_job(fresh_db)
    r = _run(jid)
    assert r.get("ok") is False
    assert r.get("infra") is not True
    assert r.get("dead") is True


# ---------------------------------------------------------------- D6
def test_magnet_failure_has_no_fallback_fields(fresh_db, monkeypatch):
    _enable(monkeypatch)
    monkeypatch.setattr(qbt_local, "run_job",
                        lambda *a, **k: {"ok": False, "infra": False, "error": "种子无速度"})
    jid = _new_job(fresh_db)
    r = _run(jid)
    assert r.get("ok") is False
    assert r.get("error") == "种子无速度"
    assert not r.get("fallback")
    det = r.get("detail") or {}
    for key in ("fallback_from", "cd2_error", "aria2"):
        assert key not in det


# ---------------------------------------------------------------- D8
def test_sub_magnet_uses_magnet_kind(fresh_db, monkeypatch):
    plan = {"magnet": [{"magnet": MAGNET, "title": "Show.S02E01",
                        "episodes": ["S02E01"], "info_hash": "a" * 40,
                        "season": 2, "episode": 1}],
            "show_dir": "Show (2025)", "covered": ["S02E01", "S02E02"],
            "missing_count": 2, "existing_count": 0}
    monkeypatch.setattr(sub_magnet, "plan_for_sub", lambda sub, apply=True: plan)
    monkeypatch.setattr(sub_magnet.magnet_download, "run_job",
                        lambda *a, **k: {"ok": True, "labels": ["S02E01"]})
    r = sub_magnet.apply_for_sub({"id": 7, "name": "Show", "category": "欧美剧"})
    jobs = [j for j in fresh_db.list_jobs() if int(j.get("sid") or 0) == 7]
    assert jobs, "订阅磁力应创建 job"
    assert jobs[0]["kind"] == "magnet"
    assert jobs[0]["sid"] == 7
    assert r["moved_count"] == 1
    assert "S02E02" in r["still_missing"]

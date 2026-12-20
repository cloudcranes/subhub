# -*- coding: utf-8 -*-
"""D 组：磁力编排（magnet_download）单后端 qbt_local 契约。

对应规格第 7 节 D1–D6、D8（D7/D9/D10 直接驱动 qbt_local，见 test_qbt_local.py）。
"""
import json

from core import config, db
from services import magnet_download, qbt_local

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


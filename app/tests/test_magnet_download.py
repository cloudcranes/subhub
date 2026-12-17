# -*- coding: utf-8 -*-
"""磁力下载编排：本机 qBittorrent（`services.qbt_local`）为主后端，NAS 本机迅雷
（`services.xunlei_local`）为死磁力兜底（`XUNLEI_LOCAL_ENABLED=1` 时生效）。

断言：未启用直接失败、预演不碰 qB、成功/失败/停止原样透传、订阅覆盖参数与整季包
原样透传；只有 qB 判定死链（dead=True）才尝试迅雷兜底，环境故障与普通失败不回退。
路由与 qB 客户端细节分别由 test_magnet_routes_qbt.py / test_qbt_local.py 覆盖，
迅雷兜底细节由 test_xunlei_local.py 覆盖。
"""
import pytest

from core import config
from services import magnet_download


@pytest.fixture(autouse=True)
def _qbt_enabled(monkeypatch):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", "1")


def _no_job(*a, **k):
    return None


def _boom(what):
    def _f(*a, **k):
        raise AssertionError("不应调用 %s" % what)
    return _f


def test_enabled_dispatches_to_qbt_local(monkeypatch):
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    seen = {}

    def _run(jid, url, name, category, **kw):
        seen.update({"jid": jid, "url": url, "name": name, "category": category})
        seen.update(kw)
        return {"ok": True, "msg": "已移入转移目录", "target": "/t/x",
                "detail": {"phase": "qbt_done"}}

    monkeypatch.setattr(magnet_download.qbt_local, "run_job", _run)
    r = magnet_download.run_job(1, "magnet:?xt=urn:btih:abc", "Show.S01E01.mkv", "动画电影")
    assert r["ok"] is True
    assert r["mode"] == "qbt_local"
    assert seen["jid"] == 1 and seen["url"] == "magnet:?xt=urn:btih:abc"
    assert seen["plan"]["show"] and seen["plan"]["episode"] == 1


def test_disabled_fails_without_calling_qbt(monkeypatch):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", "0")
    rows = []
    monkeypatch.setattr(magnet_download.db, "update_job",
                        lambda jid, st, msg, det=None: rows.append((st, msg, det)))
    monkeypatch.setattr(magnet_download.qbt_local, "run_job", _boom("qbt_local.run_job"))
    r = magnet_download.run_job(2, "magnet:?xt=urn:btih:def", "x", "电影")
    assert r["ok"] is False
    assert "QBT_LOCAL_ENABLED=0" in r["error"]
    assert r["detail"]["phase"] == "qbt_disabled"
    assert rows and rows[-1][0] == "fail"


def test_dry_run_does_not_touch_qbt(monkeypatch):
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_local, "run_job", _boom("qbt_local.run_job"))
    r = magnet_download.run_job(3, "magnet:?xt=urn:btih:ghi", "Show.S02E05.mkv", "欧美剧",
                                dry_run=True)
    assert r["ok"] is True and r["dry_run"] is True
    assert r["mode"] == "qbt_local"
    assert r["detail"]["plan"]["episode"] == 5


def test_qbt_failure_passthrough_has_no_fallback(monkeypatch):
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_local, "run_job",
                        lambda *a, **k: {"ok": False, "infra": True,
                                         "error": "无法连接本机 qBittorrent（x）：down",
                                         "detail": {"phase": "qbt_unreachable"}})
    r = magnet_download.run_job(4, "magnet:?xt=urn:btih:jkl", "y", "电影")
    assert r["ok"] is False
    assert r["infra"] is True
    assert "无法连接本机 qBittorrent" in r["error"]
    assert "fallback_from" not in r and "fallback_from" not in (r.get("detail") or {})
    assert "aria2" not in str(r) and "cd2_error" not in str(r)


def test_stopped_passthrough_writes_stopped(monkeypatch):
    rows = []
    monkeypatch.setattr(magnet_download.db, "update_job",
                        lambda jid, st, msg, det=None: rows.append((st, msg)))
    monkeypatch.setattr(magnet_download.qbt_local, "run_job",
                        lambda *a, **k: {"ok": False, "stopped": True, "msg": "已停止",
                                         "detail": {"phase": "qbt_stopped"}})
    r = magnet_download.run_job(5, "magnet:?xt=urn:btih:mno", "z", "剧集")
    assert r["mode"] == "qbt_local"
    assert rows[-1][0] == "stopped" and rows[-1][1] == "已停止"


def test_plan_override_and_pack_passthrough(monkeypatch):
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    seen = {}

    def _run(jid, url, name, category, plan=None, name_map=None, pack=False, cancel=None):
        seen.update({"plan": plan, "name_map": name_map, "pack": pack})
        return {"ok": True, "msg": "ok", "detail": {"phase": "qbt_done"}}

    monkeypatch.setattr(magnet_download.qbt_local, "run_job", _run)
    nm = [{"src": "E01.mkv", "dst": "Show.S02E01.mkv", "label": "S02E01"}]
    magnet_download.run_job(6, "magnet:?xt=urn:btih:pqr", "Pack.S02.mkv", "欧美剧",
                            show_dir="Show (2025)", season=2, episode=5,
                            name_map=nm, pack=True)
    assert seen["plan"]["show"] == "Show" and seen["plan"]["year"] == "2025"
    assert seen["plan"]["season"] == 2 and seen["plan"]["episode"] == 5
    assert seen["plan"]["target_name"] == ""
    assert seen["name_map"] == nm and seen["pack"] is True


def test_magnet_name_plan_strips_group_and_quality():
    plan = magnet_download._magnet_plan("[SubGroup] Some.Show.S03E07.1080p.mkv", "欧美剧")
    assert plan["show"] == "Some.Show"
    assert plan["season"] == 3 and plan["episode"] == 7
    assert plan["target_name"].startswith("Some.Show")


def test_legacy_switch_keys_do_not_gate_magnet(monkeypatch):
    """旧链路开关残留时磁力只看 QBT_LOCAL_ENABLED：旧键=1 不会让磁力可用，=0 也不会让它失败。"""
    for k in ("QBT_VPS_ENABLED", "CD2_OFFLINE_ENABLED", "XUNLEI_LOCAL_DOWNLOAD_ENABLED"):
        monkeypatch.setitem(config.ENV, k, "0")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_local, "run_job",
                        lambda *a, **k: {"ok": True, "msg": "ok", "detail": {"phase": "qbt_done"}})
    assert magnet_download.run_job(7, "magnet:?xt=urn:btih:stu", "s", "电影")["ok"] is True


def test_cp227_dispatch_rolls_back_active_on_thread_start_failure(monkeypatch):
    """C-P2-27：Thread.start() 抛异常时回滚 _ACTIVE 槽位，避免 id 永久泄漏不再调度。"""
    import services.downloader as dl
    monkeypatch.setattr(dl, "_cfg", lambda k, d=None: "2")
    monkeypatch.setattr(dl, "_q", lambda sql, args=(): [{"id": 123, "status": "queued"}])
    dl._ACTIVE.clear()
    class _BadThread:
        def __init__(self, *a, **k): pass
        def start(self): raise RuntimeError("can't start new thread")
    monkeypatch.setattr(dl.threading, "Thread", _BadThread)
    dl._dispatch()
    assert 123 not in dl._ACTIVE


# ---------------------------------------------------------------- 死磁力兜底（xunlei_local）
_DEAD_QBT = {"ok": False, "dead": True, "infra": False,
             "error": "qBittorrent 未在 120 秒内获取到磁力元数据（磁力可能已失效）",
             "detail": {"phase": "qbt_meta_timeout"}}


def test_dead_magnet_falls_back_to_xunlei(monkeypatch):
    monkeypatch.setitem(config.ENV, "XUNLEI_LOCAL_ENABLED", "1")
    rows = []
    monkeypatch.setattr(magnet_download.db, "update_job",
                        lambda jid, st, msg, det=None: rows.append((jid, st, msg, det)))
    seen = {}

    def _xl(jid, url, name, category, **kw):
        seen.update({"jid": jid, "url": url, "name": name, "category": category})
        seen.update(kw)
        return {"ok": True, "msg": "已移入转移目录，等待 CD2 上传 123",
                "labels": ["S01E01"], "detail": {"phase": "xunlei_done"}}

    monkeypatch.setattr(magnet_download.qbt_local, "run_job", lambda *a, **k: dict(_DEAD_QBT))
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job", _xl)
    r = magnet_download.run_job(11, "magnet:?xt=urn:btih:abc", "Show.S01E01.1080p.mkv",
                                "欧美剧", show_dir="Show (2025)", season=1, episode=1)
    assert r["ok"] is True
    assert r["mode"] == "xunlei_local" and r["via"] == "xunlei_fallback"
    assert seen["jid"] == 11 and seen["url"].startswith("magnet:?xt=urn:btih:abc")
    assert seen["plan"]["show"] == "Show" and seen["plan"]["year"] == "2025"
    assert "S01E01" in seen["plan"]["target_name"] and seen["plan"]["target_name"].endswith(".mkv")
    assert r["detail"]["qbt_phase"] == "qbt_meta_timeout"
    assert rows[-1][1] == "done"


def test_dead_magnet_no_fallback_when_xunlei_disabled(monkeypatch):
    monkeypatch.setitem(config.ENV, "XUNLEI_LOCAL_ENABLED", "0")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_local, "run_job", lambda *a, **k: dict(_DEAD_QBT))
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job", _boom("xunlei_local.run_job"))
    r = magnet_download.run_job(12, "magnet:?xt=urn:btih:def", "Show.S01E02.mkv", "欧美剧")
    assert r["ok"] is False and r.get("dead") is True
    assert r["mode"] == "qbt_local"
    assert "qBittorrent" in r["error"]


def test_infra_failure_does_not_fall_back_to_xunlei(monkeypatch):
    monkeypatch.setitem(config.ENV, "XUNLEI_LOCAL_ENABLED", "1")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_local, "run_job", lambda *a, **k: {
        "ok": False, "infra": True, "error": "无法连接本机 qBittorrent（x）：down",
        "detail": {"phase": "qbt_unreachable"}})
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job", _boom("xunlei_local.run_job"))
    r = magnet_download.run_job(13, "magnet:?xt=urn:btih:ghi", "Show.S01E03.mkv", "欧美剧")
    assert r["ok"] is False and r.get("infra") is True
    assert r["mode"] == "qbt_local"


def test_xunlei_quota_failure_combines_errors_and_stays_non_infra(monkeypatch):
    monkeypatch.setitem(config.ENV, "XUNLEI_LOCAL_ENABLED", "1")
    rows = []
    monkeypatch.setattr(magnet_download.db, "update_job",
                        lambda jid, st, msg, det=None: rows.append((jid, st, msg, det)))
    monkeypatch.setattr(magnet_download.qbt_local, "run_job", lambda *a, **k: dict(_DEAD_QBT))
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job", lambda *a, **k: {
        "ok": False, "quota": True, "infra": False,
        "error": "NAS 迅雷今日免费下载任务额度已用完",
        "detail": {"phase": "xunlei_quota"}})
    r = magnet_download.run_job(14, "magnet:?xt=urn:btih:jkl", "Show.S01E04.mkv", "欧美剧")
    assert r["ok"] is False and r.get("dead") is True and r.get("quota") is True
    assert r.get("infra") is False
    assert r["mode"] == "xunlei_local" and r["via"] == "xunlei_fallback"
    assert "NAS 迅雷兜底额度受限" in r["error"]
    assert "qBittorrent 未在 120 秒内获取到磁力元数据" in r["error"]
    assert rows[-1][1] == "fail"


def test_xunlei_unreachable_fallback_does_not_mark_infra(monkeypatch):
    monkeypatch.setitem(config.ENV, "XUNLEI_LOCAL_ENABLED", "1")
    monkeypatch.setattr(magnet_download.db, "update_job", _no_job)
    monkeypatch.setattr(magnet_download.qbt_local, "run_job", lambda *a, **k: dict(_DEAD_QBT))
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job", lambda *a, **k: {
        "ok": False, "infra": True, "error": "无法连接 NAS 迅雷（x）：down",
        "detail": {"phase": "xunlei_unreachable"}})
    r = magnet_download.run_job(15, "magnet:?xt=urn:btih:mno", "Show.S01E05.mkv", "欧美剧")
    assert r["ok"] is False and r.get("dead") is True
    assert r.get("infra") is False
    assert "NAS 迅雷兜底失败" in r["error"]


def test_xunlei_stopped_passthrough(monkeypatch):
    monkeypatch.setitem(config.ENV, "XUNLEI_LOCAL_ENABLED", "1")
    rows = []
    monkeypatch.setattr(magnet_download.db, "update_job",
                        lambda jid, st, msg, det=None: rows.append((jid, st, msg, det)))
    monkeypatch.setattr(magnet_download.qbt_local, "run_job", lambda *a, **k: dict(_DEAD_QBT))
    monkeypatch.setattr(magnet_download.xunlei_local, "run_job", lambda *a, **k: {
        "ok": False, "stopped": True, "msg": "已停止", "detail": {"phase": "xunlei_stopped"}})
    r = magnet_download.run_job(16, "magnet:?xt=urn:btih:pqr", "Show.S01E06.mkv", "欧美剧")
    assert r.get("stopped") is True and r["mode"] == "xunlei_local"
    assert rows[-1][1] == "stopped"

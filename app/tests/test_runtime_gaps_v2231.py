"""v2.23.1 Phase7 运行链路缺口修复（D-04/09/23）单测。

改造后仅保留与「本机 qBittorrent 单后端」仍相关的缺口：
- D-04 停止语义（`_launch` 写 stopped，而非 fail）；
- D-09 strm 可配置超时 / partial；
- D-23 临时目录清理恒可调用（`qbt_local.cleanup_temp_ttl`）。
已删除的迅雷 / CD2 离线 / VPS qBittorrent 链路对应用例随模块一并移除。
"""
import types

import pytest

from core import db
from services import qbt_local, strm
import api.xunlei as xunlei_api


# ---------------- D-04 停止语义 ----------------
def test_launch_writes_stopped_status(fresh_db, monkeypatch):
    class _SyncPool:
        def submit(self, fn):
            fn()
    monkeypatch.setattr(xunlei_api, "_pool", lambda: _SyncPool())
    jid, reused = xunlei_api._launch("magnet", "t", None,
                                     lambda j, ev: {"ok": False, "stopped": True, "msg": "已停止"})
    assert reused is False
    row = db.get_job(jid)
    assert row["status"] == "stopped"


def test_launch_fail_stays_fail(fresh_db, monkeypatch):
    class _SyncPool:
        def submit(self, fn):
            fn()
    monkeypatch.setattr(xunlei_api, "_pool", lambda: _SyncPool())
    jid, _ = xunlei_api._launch("magnet", "t", None,
                                lambda j, ev: {"ok": False, "error": "boom"})
    assert db.get_job(jid)["status"] == "fail"


def test_launch_skipped_is_not_fail(fresh_db, monkeypatch):
    """已在 qBittorrent 队列里 = 幂等跳过，不能污染失败统计。"""
    class _SyncPool:
        def submit(self, fn):
            fn()
    monkeypatch.setattr(xunlei_api, "_pool", lambda: _SyncPool())
    jid, _ = xunlei_api._launch("magnet", "t", None,
                                lambda j, ev: {"ok": False, "skipped": True,
                                               "error": "该磁力已在 qBittorrent 队列，跳过重复提交"})
    row = db.get_job(jid)
    assert row["status"] == "skipped"
    assert "跳过重复提交" in row["message"]


# ---------------- D-09 strm 可配置超时 / partial ----------------
def test_strm_timeout_configurable_and_partial(monkeypatch):
    seen = {}

    def _g(k, d=""):
        seen[k] = d
        return "300" if k == "STRM_WAIT_TIMEOUT" else d
    monkeypatch.setattr(strm.config, "g", _g)
    monkeypatch.setattr(strm, "_strm_count_for", lambda c, n: 0)
    monkeypatch.setattr(strm, "trigger", lambda c, n: {"ok": 1})
    # 假时间：每次 time() 前进 400s，秒过 deadline，避免真实等待
    clock = {"t": 0.0}

    def _time():
        clock["t"] += 400
        return clock["t"]
    monkeypatch.setattr(strm, "time", types.SimpleNamespace(time=_time, sleep=lambda s: None))
    r = strm.trigger_and_wait("电影", "x")
    assert "STRM_WAIT_TIMEOUT" in seen
    assert r["ok"] is False and r.get("partial") is True and r.get("retry") == "strm"


# ---------------- D-23 临时目录清理 ----------------
def test_cleanup_temp_ttl_always_callable(monkeypatch, tmp_path):
    """下载根目录不存在时清理恒可调用且返回 0，不让启动期清理线程崩溃。"""
    monkeypatch.setitem(qbt_local.config.ENV, "QBT_LOCAL_DOWNLOAD_DIR", str(tmp_path / "nope"))
    assert qbt_local.cleanup_temp_ttl() == 0


def test_cleanup_temp_ttl_skips_active_and_removes_orphan(monkeypatch, tmp_path, fresh_db):
    import os
    root = tmp_path / "dl"
    root.mkdir()
    monkeypatch.setitem(qbt_local.config.ENV, "QBT_LOCAL_DOWNLOAD_DIR", str(root))
    jid = db.add_job("magnet", "t", "running", "执行中")
    active, orphan = root / ("job_%d" % jid), root / ("job_%d" % (jid + 100))
    active.mkdir()
    orphan.mkdir()
    for d in (active, orphan):
        os.utime(d, (0, 0))
    assert qbt_local.cleanup_temp_ttl(max_age_hours=1) == 1
    assert active.is_dir(), "运行中任务的临时目录不得被清理"
    assert not orphan.exists(), "过期孤儿目录应被清理"

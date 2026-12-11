"""P2-3 三阶段：Dest123 目标适配器（candidates/save_group/move_group）测试。

覆盖：
  1. registry.dest() 单例且 key=="pan123"；
  2. candidates / save_group / move_group 委托 transfer 三函数命中，实参原样透传、返回 is 同对象；
  3. move_group 关键字参数（needed_bytes/share_hash/source）透传；
  4. 静态调用边：transfer 内相关函数已改走 `.dest()` 且无直接调用残留（def 行除外）。
"""
import inspect

import pytest

from services import transfer
from services.clouds import registry


def test_dest_singleton():
    d1 = registry.dest()
    d2 = registry.dest()
    assert d1 is d2
    assert d1.key == "pan123"
    assert d1.label == "123云盘"
    assert d1.role == "destination"


def test_candidates_delegates(monkeypatch):
    sentinel = [{"title": "候选A"}]
    rec = []

    def fake_candidates(sub):
        rec.append(sub)
        return sentinel

    monkeypatch.setattr(transfer, "_candidates", fake_candidates)
    sub = {"name": "剧X"}
    got = registry.dest().candidates(sub)
    assert got is sentinel
    assert rec == [sub]


def test_save_group_delegates(monkeypatch):
    sentinel = {"ok": True, "moved": ["e1"]}
    rec = []

    def fake_save(t, picks, category, target_name):
        rec.append((t, picks, category, target_name))
        return sentinel

    monkeypatch.setattr(transfer, "_save_pan123_group", fake_save)
    t = {"via": "123"}
    picks = ["e1"]
    got = registry.dest().save_group(t, picks, "tv", "剧X")
    assert got is sentinel
    assert rec == [(t, picks, "tv", "剧X")]


def test_move_group_delegates_with_keywords(monkeypatch):
    sentinel = {"ok": True, "moved": ["e1", "e2"]}
    rec = {}

    def fake_move(tmp_path, category, target_name, picks, apply,
                  needed_bytes=0, share_hash="", source="cloudsaver"):
        rec.update(dict(tmp_path=tmp_path, category=category, target_name=target_name,
                        picks=picks, apply=apply, needed_bytes=needed_bytes,
                        share_hash=share_hash, source=source))
        return sentinel

    monkeypatch.setattr(transfer, "_move_picks_from_tmp", fake_move)
    got = registry.dest().move_group("/tmp/x", "tv", "剧X", ["e1", "e2"], True,
                                    needed_bytes=12345, share_hash="HASH123", source="pansou")
    assert got is sentinel
    assert rec == {
        "tmp_path": "/tmp/x", "category": "tv", "target_name": "剧X",
        "picks": ["e1", "e2"], "apply": True,
        "needed_bytes": 12345, "share_hash": "HASH123", "source": "pansou",
    }


def test_move_group_defaults_passthrough(monkeypatch):
    """未显式传关键字时，move_group 以默认值转发（needed_bytes=0/share_hash=""/source="cloudsaver"）。"""
    rec = {}

    def fake_move(tmp_path, category, target_name, picks, apply,
                  needed_bytes=0, share_hash="", source="cloudsaver"):
        rec.update(needed_bytes=needed_bytes, share_hash=share_hash, source=source)
        return {"ok": True, "moved": []}

    monkeypatch.setattr(transfer, "_move_picks_from_tmp", fake_move)
    registry.dest().move_group("/tmp/x", "tv", "剧X", ["e1"], True)
    assert rec == {"needed_bytes": 0, "share_hash": "", "source": "cloudsaver"}


def test_call_edges_migrated_to_dest():
    """静态校验：相关函数已改走 registry.dest()，无直接调用残留（def 行除外）。"""
    ab = inspect.getsource(transfer._apply_best)
    assert ".save_group(" in ab
    assert ".move_group(" in ab
    assert ".dest().candidates(" in ab
    # 无直接调用残留（赋值形式）
    assert "= _save_pan123_group(" not in ab
    assert "= _move_picks_from_tmp(" not in ab
    assert "= _candidates(" not in ab

    ts = inspect.getsource(transfer._transfer_share)
    assert ".save_group(" in ts
    assert "= _save_pan123_group(" not in ts

    st = inspect.getsource(transfer._selective_transfer)
    assert ".save_group(" in st
    assert "= _save_pan123_group(" not in st

    pc = inspect.getsource(transfer._plan_compute)
    assert ".dest().candidates(" in pc
    assert "= _candidates(" not in pc

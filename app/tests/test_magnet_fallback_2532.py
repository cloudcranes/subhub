# -*- coding: utf-8 -*-
"""v2.55.0：订阅磁力补全已删除。

订阅补全只保留 123 分享链路（及既有夸克/迅雷/阿里适配器），不再在无源时
搜索教父/nyaa/bt4g 等磁力站点或创建 magnet/skip 子任务。本文件守护删除结果：
  - services.sub_magnet 模块、transfer 的 _magnet_plan/_magnet_apply 均已移除；
  - db 的 magnet_ledger 台账接口已移除；
  - _plan_compute / _apply_best 在 123 无候选时直接返回夸克兜底或源异常结果。
"""
import importlib.util

from core import db
from services import transfer as T


def _sub(**kw):
    base = {"id": 284, "name": "第一序列", "keyword": "第一序列",
            "category": "国漫", "media_type": "tv", "season": 2}
    base.update(kw)
    return base


def _quark_no_reuse():
    return {
        "ok": False, "dry": True, "target_name": "第一序列",
        "no_reuse": True, "probe_ok": True,
        "moved": [], "moved_count": 0,
        "still_missing": ["S02E01", "S02E02"],
        "msg": "夸克网盘源（仅秒传）· 已有 0 集；候选覆盖 2 集，但没有可秒传的 123 哈希",
        "via": "quark",
    }


class _Payload:
    def __init__(self, ret):
        self.ret = ret

    def plan_payload(self, *a, **k):
        return dict(self.ret) if isinstance(self.ret, dict) else self.ret


class _Dest:
    def __init__(self, cands):
        self._cands = cands

    def candidates(self, sub):
        return list(self._cands)


class _Clouds:
    def __init__(self, cands, quark_ret):
        self._dest = _Dest(cands)
        self._quark = _Payload(quark_ret)
        self._ali = _Payload({})

    def dest(self):
        return self._dest

    def get(self, name):
        if name == "quark":
            return self._quark
        if name == "aliyun":
            return self._ali
        return _Payload({})


class _SubStat:
    def describe(self, sub):
        return {"completion": {}}


def _patch_plan_common(monkeypatch):
    monkeypatch.setattr(T, "_quark_primary", lambda: False)
    monkeypatch.setattr(T, "_xl_stage_trees", lambda *a, **k: ([], []))
    monkeypatch.setattr(T, "_source_advice", lambda kw: ("", {}))
    monkeypatch.setattr(T, "_chan_report", lambda *a, **k: {})
    monkeypatch.setattr(T, "_flush_info_errors", lambda *a, **k: None)


def _patch_apply_common(monkeypatch):
    monkeypatch.setattr(T, "_substat", _SubStat())
    monkeypatch.setattr(T, "_quark_primary", lambda: False)
    monkeypatch.setattr(T, "_quark_enabled", lambda: False)
    monkeypatch.setattr(T, "_xl_enabled", lambda: False)
    monkeypatch.setattr(T, "_ali_enabled", lambda: False)
    monkeypatch.setattr(T, "is_cancelled", lambda *a, **k: False)
    monkeypatch.setattr(T, "_source_advice", lambda kw: ("", {}))
    monkeypatch.setattr(T, "_chan_report", lambda *a, **k: {})
    monkeypatch.setattr(T, "_mark_non_episode_trees", lambda trees, rp, mt: trees)


def test_sub_magnet_module_and_hooks_removed():
    assert importlib.util.find_spec("services.sub_magnet") is None
    assert not hasattr(T, "_magnet_plan")
    assert not hasattr(T, "_magnet_apply")
    for name in ("magnet_mark", "magnet_seen", "magnet_stats"):
        assert not hasattr(db, name), name


def test_plan_no_candidates_returns_quark_fallback(monkeypatch):
    _patch_plan_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds([], _quark_no_reuse()))
    out = T._plan_compute(_sub(), apply=False)
    assert out.get("ok") is False and out.get("no_reuse") is True
    assert "没有可秒传的 123 哈希" in out.get("msg", "")


def test_apply_no_candidates_returns_quark_fallback(monkeypatch):
    _patch_apply_common(monkeypatch)
    qr = _quark_no_reuse()
    monkeypatch.setattr(T, "_clouds", _Clouds([], qr))
    monkeypatch.setattr(T, "_try_cloud_fallbacks",
                        lambda sub, tn, rp, qr0: (None, qr))
    out = T._apply_best(_sub(), job_id=171)
    assert out.get("ok") is False and out.get("no_reuse") is True
    assert "没有可秒传的 123 哈希" in out.get("msg", "")

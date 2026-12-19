# -*- coding: utf-8 -*-
"""v2.53.2：夸克无 123 哈希兜底不得阻断磁力补集。

订阅补全在「123 无候选 / 无有效源 / 预览无可用树」三条早退路径上，
原先遇到夸克 no_reuse 兜底就提前 return，导致后面的 magnet plan/apply 永远
不会执行（线上《第一序列》S2 因此长期停在 noreuse）。本文件覆盖：
  - 预览 _plan_compute 三条分支均先尝试磁力，再回落夸克兜底；
  - 执行 _apply_best 三条分支均先尝试磁力，再回落夸克兜底；
  - 磁力无结果时仍保留原夸克兜底结果。
"""
import pytest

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
        self.calls = 0

    def plan_payload(self, *a, **k):
        self.calls += 1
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


def _patch_apply_common(monkeypatch, qr=None):
    monkeypatch.setattr(T, "_substat", _SubStat())
    monkeypatch.setattr(T, "_quark_primary", lambda: False)
    monkeypatch.setattr(T, "_quark_enabled", lambda: False)
    monkeypatch.setattr(T, "_xl_enabled", lambda: False)
    monkeypatch.setattr(T, "_ali_enabled", lambda: False)
    monkeypatch.setattr(T, "is_cancelled", lambda *a, **k: False)
    monkeypatch.setattr(T, "_source_advice", lambda kw: ("", {}))
    monkeypatch.setattr(T, "_chan_report", lambda *a, **k: {})
    monkeypatch.setattr(T, "_mark_non_episode_trees",
                        lambda trees, rp, mt: trees)


# ── 预览：_plan_compute ────────────────────────────────────────────────────

def test_plan_no_candidates_tries_magnet_before_quark_no_reuse(monkeypatch):
    _patch_plan_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds([], _quark_no_reuse()))
    sentinel = {"ok": True, "via": "magnet", "msg": "磁力源 · nyaa · 可补 2 集"}
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or sentinel)
    out = T._plan_compute(_sub(), apply=False)
    assert out is sentinel and len(calls) == 1


def test_plan_no_valid_tries_magnet_before_quark_no_reuse(monkeypatch):
    import services.ranking as RK
    _patch_plan_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        _quark_no_reuse()))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([], [{"shareCode": "s1", "err": "dead"}]))
    sentinel = {"ok": True, "via": "magnet", "msg": "磁力源 · nyaa · 可补 2 集"}
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or sentinel)
    out = T._plan_compute(_sub(), apply=False)
    assert out is sentinel and len(calls) == 1


def test_plan_no_trees_tries_magnet_before_quark_no_reuse(monkeypatch):
    import services.ranking as RK
    _patch_plan_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        _quark_no_reuse()))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([{"shareCode": "s1", "title": "第一序列"}],
                                         [{"shareCode": "s1"}]))
    monkeypatch.setattr(T, "_preview_candidate",
                        lambda c, keep=False: ({"success": False}, "123"))
    sentinel = {"ok": True, "via": "magnet", "msg": "磁力源 · nyaa · 可补 2 集"}
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or sentinel)
    out = T._plan_compute(_sub(), apply=False)
    assert out is sentinel and len(calls) == 1


def test_plan_falls_back_to_quark_when_magnet_empty(monkeypatch):
    _patch_plan_common(monkeypatch)
    qr = _quark_no_reuse()
    monkeypatch.setattr(T, "_clouds", _Clouds([], qr))
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or None)
    out = T._plan_compute(_sub(), apply=False)
    assert len(calls) == 1
    assert out.get("ok") is False and out.get("no_reuse") is True
    assert "没有可秒传的 123 哈希" in out.get("msg", "")


def test_plan_no_valid_quark_ok_zero_missing_still_tries_magnet(monkeypatch):
    import services.ranking as RK
    qr = {"ok": True, "dry": True, "target_name": "第一序列", "missing_count": 0,
          "missing": [], "still_missing": ["S02E01", "S02E02"],
          "msg": "夸克网盘源（仅秒传）· 已有 0 集；无新增可补", "via": "quark"}
    _patch_plan_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        qr))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([], [{"shareCode": "s1", "err": "dead"}]))
    sentinel = {"ok": True, "via": "magnet", "msg": "磁力源 · nyaa · 可补 2 集"}
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or sentinel)
    out = T._plan_compute(_sub(), apply=False)
    assert out is sentinel and len(calls) == 1


def test_plan_no_valid_quark_ok_zero_missing_falls_back_when_magnet_empty(monkeypatch):
    import services.ranking as RK
    qr = {"ok": True, "dry": True, "target_name": "第一序列", "missing_count": 0,
          "missing": [], "still_missing": ["S02E01", "S02E02"],
          "msg": "夸克网盘源（仅秒传）· 已有 0 集；无新增可补", "via": "quark"}
    _patch_plan_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        qr))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([], [{"shareCode": "s1", "err": "dead"}]))
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or None)
    out = T._plan_compute(_sub(), apply=False)
    assert len(calls) == 1
    assert out.get("ok") is True and out.get("missing_count") == 0
    assert out.get("still_missing") == ["S02E01", "S02E02"]


def test_plan_no_valid_falls_back_to_quark_when_magnet_empty(monkeypatch):
    import services.ranking as RK
    _patch_plan_common(monkeypatch)
    qr = _quark_no_reuse()
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        qr))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([], [{"shareCode": "s1", "err": "dead"}]))
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or None)
    out = T._plan_compute(_sub(), apply=False)
    assert len(calls) == 1 and out.get("no_reuse") is True


def test_plan_no_trees_falls_back_to_quark_when_magnet_empty(monkeypatch):
    import services.ranking as RK
    _patch_plan_common(monkeypatch)
    qr = _quark_no_reuse()
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        qr))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([{"shareCode": "s1", "title": "第一序列"}],
                                         [{"shareCode": "s1"}]))
    monkeypatch.setattr(T, "_preview_candidate",
                        lambda c, keep=False: ({"success": False}, "123"))
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or None)
    out = T._plan_compute(_sub(), apply=False)
    assert len(calls) == 1 and out.get("no_reuse") is True


# ── 执行：_apply_best ──────────────────────────────────────────────────────

def test_apply_no_candidates_tries_magnet_before_quark_no_reuse(monkeypatch):
    _patch_apply_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds([], _quark_no_reuse()))
    monkeypatch.setattr(T, "_try_cloud_fallbacks",
                        lambda sub, tn, rp, qr: (None, _quark_no_reuse()))
    sentinel = {"ok": True, "via": "magnet", "moved": ["S02E01"], "moved_count": 1}
    calls = []
    monkeypatch.setattr(T, "_magnet_apply",
                        lambda sub, jid: calls.append((sub, jid)) or sentinel)
    out = T._apply_best(_sub(), job_id=168)
    assert out is sentinel and len(calls) == 1 and calls[0][1] == 168


def test_apply_no_valid_tries_magnet_before_quark_no_reuse(monkeypatch):
    import services.ranking as RK
    _patch_apply_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        _quark_no_reuse()))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([], [{"shareCode": "s1", "err": "dead"}]))
    monkeypatch.setattr(T, "_try_cloud_fallbacks",
                        lambda sub, tn, rp, qr: (None, _quark_no_reuse()))
    sentinel = {"ok": True, "via": "magnet", "moved": ["S02E01"], "moved_count": 1}
    calls = []
    monkeypatch.setattr(T, "_magnet_apply",
                        lambda sub, jid: calls.append((sub, jid)) or sentinel)
    out = T._apply_best(_sub(), job_id=169)
    assert out is sentinel and len(calls) == 1 and calls[0][1] == 169


def test_apply_no_trees_tries_magnet_before_quark_no_reuse(monkeypatch):
    import services.ranking as RK
    _patch_apply_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        _quark_no_reuse()))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([{"shareCode": "s1", "title": "第一序列"}],
                                         [{"shareCode": "s1"}]))
    monkeypatch.setattr(T, "_preview_candidate",
                        lambda c, keep=True: ({"success": False}, "123"))
    monkeypatch.setattr(T, "_try_cloud_fallbacks",
                        lambda sub, tn, rp, qr: (None, _quark_no_reuse()))
    sentinel = {"ok": True, "via": "magnet", "moved": ["S02E01"], "moved_count": 1}
    calls = []
    monkeypatch.setattr(T, "_magnet_apply",
                        lambda sub, jid: calls.append((sub, jid)) or sentinel)
    out = T._apply_best(_sub(), job_id=170)
    assert out is sentinel and len(calls) == 1 and calls[0][1] == 170


def test_apply_falls_back_to_quark_when_magnet_empty(monkeypatch):
    _patch_apply_common(monkeypatch)
    monkeypatch.setattr(T, "_clouds", _Clouds([], _quark_no_reuse()))
    qr = _quark_no_reuse()
    monkeypatch.setattr(T, "_try_cloud_fallbacks",
                        lambda sub, tn, rp, qr0: (None, qr))
    calls = []
    monkeypatch.setattr(T, "_magnet_apply",
                        lambda sub, jid: calls.append((sub, jid)) or None)
    out = T._apply_best(_sub(), job_id=171)
    assert len(calls) == 1 and calls[0][1] == 171
    assert out.get("ok") is False and out.get("no_reuse") is True
    assert "没有可秒传的 123 哈希" in out.get("msg", "")


def test_apply_no_valid_falls_back_to_quark_when_magnet_empty(monkeypatch):
    import services.ranking as RK
    _patch_apply_common(monkeypatch)
    qr = _quark_no_reuse()
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        qr))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([], [{"shareCode": "s1", "err": "dead"}]))
    monkeypatch.setattr(T, "_try_cloud_fallbacks",
                        lambda sub, tn, rp, qr0: (None, qr))
    calls = []
    monkeypatch.setattr(T, "_magnet_apply",
                        lambda sub, jid: calls.append((sub, jid)) or None)
    out = T._apply_best(_sub(), job_id=172)
    assert len(calls) == 1 and calls[0][1] == 172
    assert out.get("no_reuse") is True and "channels" in out


def test_apply_no_trees_falls_back_to_quark_when_magnet_empty(monkeypatch):
    import services.ranking as RK
    _patch_apply_common(monkeypatch)
    monkeypatch.setattr(T, "_chan_report", lambda *a, **k: {"123": 0})
    qr = _quark_no_reuse()
    monkeypatch.setattr(T, "_clouds", _Clouds(
        [{"shareCode": "s1", "title": "第一序列", "quality": "2160p", "channel": "123"}],
        qr))
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda *a, **k: ([{"shareCode": "s1", "title": "第一序列"}],
                                         [{"shareCode": "s1"}]))
    monkeypatch.setattr(T, "_preview_candidate",
                        lambda c, keep=True: ({"success": False}, "123"))
    monkeypatch.setattr(T, "_try_cloud_fallbacks",
                        lambda sub, tn, rp, qr0: (None, qr))
    calls = []
    monkeypatch.setattr(T, "_magnet_apply",
                        lambda sub, jid: calls.append((sub, jid)) or None)
    out = T._apply_best(_sub(), job_id=173)
    assert len(calls) == 1 and calls[0][1] == 173
    assert out.get("no_reuse") is True
    assert out.get("channels") == {"123": 0}

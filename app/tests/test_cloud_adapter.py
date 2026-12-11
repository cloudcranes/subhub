"""P2-3 CloudAdapter 抽象（Phase A 包 + Phase B _try_cloud_fallbacks 去重）测试。

覆盖：
  1. 注册表 key 集合与 fallback 顺序；
  2. enabled / apply / candidates 委托 transfer 对应函数；
  3. 不支持候选的迅雷 adapter.candidates 返回 [];
  4. _try_cloud_fallbacks 与旧内联链逐字段等价（msg/via/ranking/still_missing）；
  5. 阿里云适配器在 fallback 中不门控（_ali_enabled 为假时仍被调用）。
"""
import pytest

from services import transfer
from services.clouds import registry, CloudAdapter


def test_registry_keys_and_order():
    assert set(registry.ADAPTERS.keys()) == {"quark", "aliyun", "xunlei"}
    assert len(registry.all()) == 3
    assert [a.key for a in registry.fallback_adapters()] == ["quark", "xunlei", "aliyun"]


def test_enabled_delegates_quark(monkeypatch):
    monkeypatch.setattr(transfer, "_quark_enabled", lambda: True)
    assert registry.get("quark").enabled() is True
    monkeypatch.setattr(transfer, "_quark_enabled", lambda: False)
    assert registry.get("quark").enabled() is False


def test_apply_delegates_quark(monkeypatch):
    sentinel = {"ok": True, "moved": ["e1"]}
    monkeypatch.setattr(transfer, "_apply_quark", lambda sub, tn, nl=None: sentinel)
    got = registry.get("quark").apply({"name": "x"}, "tn")
    assert got is sentinel


def test_candidates_limit_passthrough(monkeypatch):
    rec = []

    def fake_cand(sub, limit):
        rec.append(limit)
        return []

    monkeypatch.setattr(transfer, "_quark_candidates", fake_cand)
    ad = registry.get("quark")
    ad.candidates({"name": "x"}, 3)
    ad.candidates({"name": "x"})
    ad.candidates({"name": "x"}, None)
    assert rec == [3, 6, 6]


def test_xunlei_no_candidates():
    assert registry.get("xunlei").candidates({"name": "x"}) == []
    assert registry.get("xunlei").supports_candidates is False


def test_base_defaults():
    base = CloudAdapter()
    assert base.primary() is False
    assert base.candidates({"name": "x"}) == []
    assert base.stage_trees({"name": "x"}, "tn") == []


def test_try_cloud_fallbacks_equivalence(monkeypatch):
    """把三个适配器 apply 设为不同返回，断言 helper 返回与旧内联链逐字段一致。"""
    ranking_pub = [{"title": "候选A", "score": 9}]
    quark_ret = {"ok": False, "moved": [], "no_reuse": 1, "no_reuse_flag": True,
                 "skipped_count": 2, "still_missing": ["S01E01"], "strm_failed": []}
    xl_ret = {"ok": True, "moved": [], "skipped_count": 0, "still_missing": []}
    ali_ret = {"ok": True, "moved": ["e1", "e2"], "skipped_count": 1,
               "still_missing": ["S01E03"], "strm_failed": ["x"], "msg": "阿里云盘补 2 集"}

    monkeypatch.setattr(transfer, "_quark_enabled", lambda: True)
    monkeypatch.setattr(transfer, "_xl_enabled", lambda: True)
    monkeypatch.setattr(transfer, "_ali_enabled", lambda: True)
    monkeypatch.setattr(transfer, "_apply_quark", lambda sub, tn, nl=None: quark_ret)
    monkeypatch.setattr(transfer, "_apply_xl", lambda sub, tn, nl=None: xl_ret)
    monkeypatch.setattr(transfer, "_apply_ali", lambda sub, tn, nl=None: ali_ret)

    res, qr_fb = transfer._try_cloud_fallbacks({"name": "测试剧", "category": "tv"}, "测试剧", ranking_pub, None)

    assert res == {
        "ok": True, "moved": ["e1", "e2"], "moved_count": 2, "skipped_count": 1,
        "missing_count": 2, "existing_count": None, "still_missing": ["S01E03"],
        "ranking": ranking_pub, "strm_failed": ["x"],
        "msg": "阿里云盘转存：移动 2 集", "via": "aliyun",
    }
    # 夸克无复用兜底：moved_count 默认 0、保留 skipped_count、附 ranking
    assert qr_fb is not None
    assert qr_fb["moved_count"] == 0
    assert qr_fb["skipped_count"] == 2
    assert qr_fb["ranking"] == ranking_pub
    assert qr_fb["no_reuse_flag"] is True
    # 原返回对象未被就地修改（helper 做了 dict 拷贝）
    assert "moved_count" not in quark_ret
    assert "ranking" not in quark_ret


def test_aliyun_not_gated_in_fallback(monkeypatch):
    """旧内联链中 _apply_ali 无条件调用；helper 必须保持（quark/xunlei 关闭时仍走阿里）。"""
    called = {"ali": 0}

    def fake_ali(sub, tn, nl=None):
        called["ali"] += 1
        return {"ok": True, "moved": ["a1"], "skipped_count": 0, "still_missing": []}

    monkeypatch.setattr(transfer, "_quark_enabled", lambda: False)
    monkeypatch.setattr(transfer, "_xl_enabled", lambda: False)
    monkeypatch.setattr(transfer, "_ali_enabled", lambda: False)
    monkeypatch.setattr(transfer, "_apply_ali", fake_ali)

    res, _ = transfer._try_cloud_fallbacks({"name": "剧", "category": "tv"}, "剧", [], None)
    assert called["ali"] == 1
    assert res is not None
    assert res["via"] == "aliyun"
    assert res["msg"] == "阿里云盘转存：移动 1 集"


# ─────────────────────────────────────────────────────────────────────────────
# P2-3 二阶段：完整生命周期协议（plan_payload / find_target / copy_group）
# 与调用边迁移（transfer._apply_* / _plan_compute / _apply_best 统一走 registry）
# ─────────────────────────────────────────────────────────────────────────────

def test_plan_payload_delegates(monkeypatch):
    sentinel = {"ok": True, "trees": ["t1"]}
    rec = []

    def fake_q(sub, tn, apply, ranking_pub):
        rec.append(("q", sub["name"], tn, apply, ranking_pub))
        return sentinel

    def fake_a(sub, tn, apply, ranking_pub):
        rec.append(("a", sub["name"], tn, apply, ranking_pub))
        return {"ok": True, "trees": ["a1"]}

    monkeypatch.setattr(transfer, "_quark_plan_payload", fake_q)
    monkeypatch.setattr(transfer, "_ali_plan_payload", fake_a)

    assert registry.get("quark").plan_payload({"name": "剧"}, "剧", False, []) is sentinel
    got = registry.get("aliyun").plan_payload({"name": "剧2"}, "剧2", True, ["r"])
    assert got == {"ok": True, "trees": ["a1"]}
    assert rec[0] == ("q", "剧", "剧", False, [])
    assert rec[1] == ("a", "剧2", "剧2", True, ["r"])


def test_find_target_delegates(monkeypatch):
    monkeypatch.setattr(transfer, "_quark_find_target", lambda cat, tn: ("Q名", "folder-q"))
    monkeypatch.setattr(transfer, "_ali_find_target", lambda cat, tn: ("A名", "folder-a"))
    assert registry.get("quark").find_target("tv", "剧") == ("Q名", "folder-q")
    assert registry.get("aliyun").find_target("tv", "剧") == ("A名", "folder-a")


def test_copy_group_delegates_and_passes_through(monkeypatch):
    sentinel = {"ok": True, "moved": ["e1", "e2"]}
    calls = []
    monkeypatch.setattr(transfer, "_copy_quark_group",
                        lambda t, picks, cat, tn: (calls.append(("q", picks, cat, tn)), sentinel)[1])
    monkeypatch.setattr(transfer, "_copy_ali_group",
                        lambda t, picks, cat, tn: {"ok": True, "moved": []})
    monkeypatch.setattr(transfer, "_copy_xl_group",
                        lambda t, picks, cat, tn: {"ok": True, "moved": ["x"]})

    assert registry.get("quark").copy_group(object(), ["e1", "e2"], "tv", "剧") is sentinel
    assert calls == [("q", ["e1", "e2"], "tv", "剧")]
    assert registry.get("aliyun").copy_group(object(), ["e1"], "tv", "剧") == {"ok": True, "moved": []}
    assert registry.get("xunlei").copy_group(object(), ["e1"], "tv", "剧") == {"ok": True, "moved": ["x"]}


def test_base_lifecycle_defaults_raise():
    base = CloudAdapter()
    for call in (
        lambda: base.plan_payload({"name": "x"}, "tn", False, []),
        lambda: base.find_target("cat", "tn"),
        lambda: base.copy_group(None, [], "cat", "tn"),
    ):
        with pytest.raises(NotImplementedError):
            call()


def test_xunlei_plan_find_unsupported():
    xl = registry.get("xunlei")
    with pytest.raises(NotImplementedError):
        xl.plan_payload({"name": "x"}, "tn", False, [])
    with pytest.raises(NotImplementedError):
        xl.find_target("cat", "tn")


def test_call_edges_migrated_to_registry():
    """静态校验：transfer 内部调用边已改走 registry，无残留直接跨层调用。"""
    import inspect
    # _apply_* 的 copy_group 调用走 adapter
    for fn, direct in (
        (transfer._apply_quark, "_copy_quark_group("),
        (transfer._apply_ali, "_copy_ali_group("),
        (transfer._apply_xl, "_copy_xl_group("),
    ):
        src = inspect.getsource(fn)
        assert ".copy_group(" in src, fn.__name__
        assert direct not in src, fn.__name__
    # _plan_compute 的 plan_payload 调用走 adapter
    pc = inspect.getsource(transfer._plan_compute)
    assert ".plan_payload(" in pc
    assert "_quark_plan_payload(" not in pc and "_ali_plan_payload(" not in pc
    # _apply_best 的 apply 调用走 adapter（不再直接调 _apply_*）
    ab = inspect.getsource(transfer._apply_best)
    assert '.apply(' in ab
    for direct in ("_apply_quark(", "_apply_ali(", "_apply_xl("):
        assert direct not in ab, direct


def test_apply_adapters_exist_for_all_three():
    for key in ("quark", "aliyun", "xunlei"):
        ad = registry.get(key)
        assert hasattr(ad, "plan_payload")
        assert hasattr(ad, "find_target")
        assert hasattr(ad, "copy_group")
        assert hasattr(ad, "apply")

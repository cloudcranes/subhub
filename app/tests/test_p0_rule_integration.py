"""P0-2 集成测试：规则集 filter_expr 影子接入 _candidates + 缓存隔离 + metrics/rule。

全部本地、无网络：monkeypatch 掉 pan.cs_search_links / jiaofu.search_links / btnull。
断言：
  a) 影子默认（PAN_RULE_SHADOW=1）：filter_expr="4K" 时数量不变、每条带 _rule_ok、不匹配者仍在；
  b) 严格（PAN_RULE_SHADOW=0）：filter_expr="4K" 时非 4K 候选被剔除；
  c) 非法 filter_expr="4K &"：原样返回候选（不抛、不删）；
  d) 缓存隔离：_CAND_CACHE 只存原始副本，subA(2160p,4K,严格) 与 subB(1080p,无规则,影子) 互不污染；
  e) /api/metrics 含 rule 段，且 _rule_stats 反映计数器。
"""
from core import config, metrics
from services import transfer


def _wire(monkeypatch, cands, **env):
    """伪造搜索源 + 关闭 jiaofu/btnnull 外部 IO + 强制开关值。"""
    transfer._CAND_CACHE.clear()
    monkeypatch.setattr(transfer.pan, "cs_search_links",
                        lambda kw, chan_budget=1.8: [dict(c) for c in cands])
    monkeypatch.setattr(transfer.jiaofu, "search_links", lambda *a, **k: [])
    monkeypatch.setattr(transfer.btnull, "enabled", lambda: False)
    # config.g 先读 ENV，再读 os.environ，最后默认；直接改 ENV 最稳
    monkeypatch.setitem(config.ENV, "PAN_SOURCES", "")
    monkeypatch.setitem(config.ENV, "JIAOFU_ENABLED", "0")
    # 默认隔离 match 层，使 _rule_filter 行为独立可观察；测试可按需覆盖。
    monkeypatch.setitem(config.ENV, "PAN_MATCH_ENABLED", "0")
    monkeypatch.setitem(config.ENV, "PAN_RULE_SHADOW", "1")
    for k, v in env.items():
        monkeypatch.setitem(config.ENV, k, v)


def _cands():
    return [
        {"title": "遮天 2160p WEB-DL 中字", "shareCode": "a", "url": "u1",
         "pwd": "", "note": "", "channel": "src"},
        {"title": "遮天 1080p 中字", "shareCode": "b", "url": "u2",
         "pwd": "", "note": "", "channel": "src"},
    ]


def _sub(**kw):
    d = {"name": "遮天", "keyword": "遮天", "quality": "2160p", "filter_expr": ""}
    d.update(kw)
    return d


# a) 影子默认：只注解不改数量
def test_shadow_rule_annotates_without_changing_count(monkeypatch):
    _wire(monkeypatch, _cands(), PAN_MATCH_ENABLED="0", PAN_RULE_SHADOW="1")
    base = metrics.get("rule_pass")
    out = transfer._candidates(_sub(filter_expr="4K"))
    assert len(out) == 2, "影子模式不得改变候选数量"
    for c in out:
        assert "_rule_ok" in c and isinstance(c["_rule_ok"], bool)
    ok = {c["shareCode"]: c["_rule_ok"] for c in out}
    assert ok["a"] is True, "2160p 命中 4K"
    assert ok["b"] is False, "1080p 不命中 4K，但影子下仍保留"
    assert metrics.get("rule_pass") >= base + 1


# b) 严格：剔除不匹配
def test_strict_rule_drops_non_matching(monkeypatch):
    _wire(monkeypatch, _cands(), PAN_MATCH_ENABLED="0", PAN_RULE_SHADOW="0")
    out = transfer._candidates(_sub(filter_expr="4K"))
    assert len(out) == 1, "严格模式应剔除不含 4K 的 1080p 候选"
    assert out[0]["shareCode"] == "a"
    assert out[0]["_rule_ok"] is True


# c) 非法表达式：原样返回
def test_bad_rule_expr_returns_unchanged(monkeypatch):
    _wire(monkeypatch, _cands(), PAN_MATCH_ENABLED="0", PAN_RULE_SHADOW="0")
    base = metrics.get("rule_expr_error")
    out = transfer._candidates(_sub(filter_expr="4K &"))
    assert len(out) == 2, "非法表达式应原样返回候选（不抛、不删）"
    for c in out:
        assert "_rule_ok" not in c
    assert metrics.get("rule_expr_error") >= base + 1


# d) 缓存隔离：只存原始副本，跨订阅不污染
def test_cache_stores_raw_and_isolates_between_subs(monkeypatch):
    _wire(monkeypatch, _cands(),
          PAN_MATCH_ENABLED="1", PAN_MATCH_SHADOW="1", PAN_MATCH_STRICT="0",
          PAN_MATCH_DROP="0", PAN_MATCH_MIN_SCORE="0.0", PAN_REQUIRE_CNSUB="0",
          PAN_RULE_SHADOW="0")
    # subA：严格 4K → 仅 2160p 一条
    outA = transfer._candidates(_sub(quality="2160p", filter_expr="4K"))
    assert len(outA) == 1, "subA(严格 4K)应仅保留 2160p"
    assert outA[0]["shareCode"] == "a"
    # 缓存必须只存「未注解、未过滤」的原始候选副本
    entries = list(transfer._CAND_CACHE.values())
    assert len(entries) == 1, "同一 keyword 只应有一条缓存"
    cached = entries[0][1]
    assert len(cached) == 2, "缓存应保留完整原始候选（未被 subA 过滤）"
    for c in cached:
        assert "_score" not in c and "_rule_ok" not in c and "_match" not in c, \
            "缓存不得写入注解/过滤键（旧实现把 annotate 结果写进缓存）"

    # 切换影子，subB(1080p，无规则) 命中同一缓存
    monkeypatch.setitem(config.ENV, "PAN_RULE_SHADOW", "1")
    outB = transfer._candidates(_sub(quality="1080p", filter_expr=""))
    assert len(outB) == 2, "subB 不得因 subA 的严格过滤而减少"
    for c in outB:
        assert "_rule_ok" not in c, "subB 无规则不应带 _rule_ok"
        assert "_score" in c, "subB 应按自身 quality 重新注解"
    b = next(c for c in outB if c["shareCode"] == "b")
    assert b["_match"]["pix_ok"] is True, "1080p 候选相对 subB(1080p) 应 pix_ok（非 subA 的旧注解）"


# e) /api/metrics 含 rule 段
def test_metrics_has_rule_section(fresh_db, monkeypatch):
    from api import dashboard
    monkeypatch.setitem(config.ENV, "PAN_RULE_SHADOW", "0")
    captured = {}

    class H:
        def _json(self, code, payload):
            captured["code"] = code
            captured["payload"] = payload
            return True

    assert dashboard.handle(H(), "/api/metrics", "GET", {}, None) is True
    assert captured["code"] == 200
    p = captured["payload"]
    assert "rule" in p, "missing rule section"
    r = p["rule"]
    for k in ("pass", "fail", "expr_error", "shadow"):
        assert k in r, "missing rule." + k
    assert isinstance(r["shadow"], bool)
    assert r["shadow"] is False, "PAN_RULE_SHADOW=0 时 shadow 应为 False"


def test_rule_stats_reflects_counters(fresh_db):
    from api import dashboard
    base_pass = metrics.get("rule_pass")
    base_fail = metrics.get("rule_fail")
    base_err = metrics.get("rule_expr_error")
    metrics.inc("rule_pass")
    metrics.inc("rule_pass")
    metrics.inc("rule_fail")
    metrics.inc("rule_expr_error")
    st = dashboard._rule_stats(metrics.snapshot())
    assert st["pass"] == base_pass + 2
    assert st["fail"] == base_fail + 1
    assert st["expr_error"] == base_err + 1
    assert isinstance(st["shadow"], bool)

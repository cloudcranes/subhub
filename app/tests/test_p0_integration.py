"""P0-1 集成测试：match 影子接入 _candidates + metrics + /api/metrics。

全部本地、无网络：monkeypatch 掉 pan.cs_search_links / jiaofu.search_links，
断言：
  1. 默认影子下候选数量不变且带 _score/_mi；
  2. STRICT+DROP 时低分（未通过）候选被剔除；
  3. match 层抛异常时原样返回候选；
  4. /api/metrics 含 match 段。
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
    for k, v in env.items():
        monkeypatch.setitem(config.ENV, k, v)


def _cands():
    return [
        {"title": "遮天 2160p WEB-DL 中字", "shareCode": "a", "url": "u1",
         "pwd": "", "note": "", "channel": "src"},
        {"title": "遮天 1080p 中字", "shareCode": "b", "url": "u2",
         "pwd": "", "note": "", "channel": "src"},
    ]


def _sub():
    return {"name": "遮天", "keyword": "遮天", "quality": "2160p"}


def test_shadow_annotates_without_changing_count(monkeypatch):
    _wire(monkeypatch, _cands(),
          PAN_MATCH_ENABLED="1", PAN_MATCH_SHADOW="1", PAN_MATCH_STRICT="0",
          PAN_MATCH_DROP="0", PAN_MATCH_MIN_SCORE="0.0", PAN_REQUIRE_CNSUB="0")
    base = metrics.get("match_annotate")
    out = transfer._candidates(_sub())
    assert len(out) == 2, "影子模式不得改变候选数量"
    for c in out:
        assert "_score" in c and "_mi" in c and "_match" in c
        assert isinstance(c["_score"], float)
        assert "_passed" in c and "_reasons" in c
    # 每条候选注解一次
    assert metrics.get("match_annotate") >= base + 2


def test_strict_drop_removes_low_score(monkeypatch):
    _wire(monkeypatch, _cands(),
          PAN_MATCH_ENABLED="1", PAN_MATCH_SHADOW="0", PAN_MATCH_STRICT="1",
          PAN_MATCH_DROP="1", PAN_MATCH_MIN_SCORE="0.0", PAN_REQUIRE_CNSUB="0")
    out = transfer._candidates(_sub())
    assert len(out) == 1, "STRICT+DROP 应剔除 1080p（未通过）候选"
    assert out[0]["_passed"] is True
    assert "2160" in (out[0]["_mi"].get("raw") or "") or out[0]["_mi"].get("pix") == "2160p"


def test_match_exception_returns_candidates_unchanged(monkeypatch):
    _wire(monkeypatch, _cands(),
          PAN_MATCH_ENABLED="1", PAN_MATCH_SHADOW="1", PAN_MATCH_STRICT="0",
          PAN_MATCH_DROP="0", PAN_MATCH_MIN_SCORE="0.0", PAN_REQUIRE_CNSUB="0")

    def boom(*a, **k):
        raise RuntimeError("match boom")

    monkeypatch.setattr("services.match.score_candidate", boom)
    out = transfer._candidates(_sub())
    assert len(out) == 2, "匹配层异常时原样返回候选"
    for c in out:
        assert "_score" not in c and "_mi" not in c


def test_metrics_has_match_section(fresh_db):
    from api import dashboard
    captured = {}

    class H:
        def _json(self, code, payload):
            captured["code"] = code
            captured["payload"] = payload
            return True

    assert dashboard.handle(H(), "/api/metrics", "GET", {}, None) is True
    assert captured["code"] == 200
    p = captured["payload"]
    assert "match" in p, "missing match section"
    for k in ("annotate", "pass", "fail", "shadow"):
        assert k in p["match"], "missing match." + k
    assert isinstance(p["match"]["shadow"], bool)


def test_match_stats_reflects_counters(fresh_db):
    from api import dashboard
    snap = {"counters": {"match_annotate": 7, "match_pass": 5, "match_fail": 2}}
    st = dashboard._match_stats(snap)
    assert st["annotate"] == 7 and st["pass"] == 5 and st["fail"] == 2
    assert st["shadow"] in (True, False)

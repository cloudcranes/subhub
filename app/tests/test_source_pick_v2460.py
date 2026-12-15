"""v2.46.0 片源智能优选回归测试（不触网）。"""
import time

import pytest

from api import source_pick as sp_api
from integrations import pan, pan123
from services import ranking, source_pick


@pytest.fixture(autouse=True)
def _isolated_health(tmp_path, monkeypatch):
    monkeypatch.setattr(source_pick, "HEALTH_FILE", str(tmp_path / "source_health.json"))
    source_pick._MEM["path"] = None
    source_pick._MEM["data"] = None
    yield
    source_pick._MEM["path"] = None
    source_pick._MEM["data"] = None


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _call(path, method="GET", body=None):
    h = _H()
    sp_api.handle(h, path, method, {}, body or {})
    return h


def test_parse_attrs_extracts_profile_and_three_state_subtitle():
    a = source_pick.parse_attrs("剧名 2160p HEVC HDR10+ BluRay Atmos 中字")
    assert a["res"] == "2160p"
    assert a["codec"] == "hevc"
    assert a["hdr"] == "hdr"
    assert a["src_type"] == "bluray"
    assert a["audio"] == "atmos"
    assert a["cnsub"] is True

    b = source_pick.parse_attrs("剧名 1080p x264 WEB-DL 无中字")
    assert b["res"] == "1080p"
    assert b["codec"] == "h264"
    assert b["src_type"] == "webdl"
    assert b["cnsub"] is False

    c = source_pick.parse_attrs("剧名 1080p")
    assert c["cnsub"] is None
    assert c["codec"] == ""


def test_score_share_prefers_hevc_hdr_cnsub_and_penalizes_sample():
    settings = dict(source_pick.DEFAULT_SETTINGS)
    good = source_pick.score_share(
        {"shareCode": "good", "channel": "pansou"},
        {"attrs": source_pick.parse_attrs("剧 2160p HEVC DV REMUX 中字"),
         "total_size": 8 * 1024 ** 3, "episodes": 8},
        settings=settings, now=1000)
    bad = source_pick.score_share(
        {"shareCode": "bad", "channel": "pansou"},
        {"attrs": source_pick.parse_attrs("剧 2160p H264 WEBRIP 无中字 SAMPLE"),
         "total_size": 100 * 1024 ** 2, "episodes": 8},
        settings=settings, now=1000)
    assert good["adjust"] > bad["adjust"]
    assert any("杜比视界" in r for r in good["reasons"])
    assert any("明确无中字" in r for r in bad["reasons"])
    assert bad["parts"]["size"] < 0


def test_health_failure_blocks_candidate_then_recovers_after_cooldown():
    now = 10_000
    source_pick.record_share("s1", "pansou", False, "分享已失效", source="transfer", now=now)
    h = source_pick.candidate_health("s1", kind="share", now=now + 10, settings=source_pick.get_settings())
    assert h["blocked"] is True
    assert h["fail"] == 1
    adj, reasons, _ = source_pick.health_adjust(
        "s1", "pansou", kind="share", settings=source_pick.get_settings(), now=now + 10)
    assert adj < -100
    assert any("近期失败" in r for r in reasons)

    # 冷却期过后不再标记 blocked
    h2 = source_pick.candidate_health(
        "s1", kind="share", now=now + 25 * 3600, settings=source_pick.get_settings())
    assert h2["blocked"] is False

    # 成功后恢复
    source_pick.record_share("s1", "pansou", True, now=now + 26 * 3600)
    h3 = source_pick.candidate_health(
        "s1", kind="share", now=now + 26 * 3600 + 1, settings=source_pick.get_settings())
    assert h3["ok"] == 1 and h3["blocked"] is False


def test_channel_health_and_reset():
    source_pick.record_share("a", "jiaofu", True, now=1000)
    source_pick.record_share("b", "jiaofu", True, now=1001)
    source_pick.record_share("c", "jiaofu", False, "timeout", now=1002)
    ch = source_pick.list_channels(now=2000)
    row = next(x for x in ch if x["channel"] == "jiaofu")
    assert row["ok"] == 2 and row["fail"] == 1
    assert row["success_rate"] > 0.6

    summary = source_pick.reset_health()
    assert summary["total"] == 0
    assert source_pick.list_channels(now=2000) == []
    # 偏好不随健康记录清空
    assert source_pick.get_settings()["prefer_codec"] == "hevc"


def test_settings_validation_and_persistence():
    st, err = source_pick.save_settings({"prefer_codec": "av1", "min_seeders": 5,
                                         "fail_cooldown_hours": 12, "skip_failed": True})
    assert err == ""
    assert st["prefer_codec"] == "av1" and st["min_seeders"] == 5
    assert st["skip_failed"] is True

    _, err = source_pick.save_settings({"prefer_codec": "vp9"})
    assert err and "prefer_codec" in err
    _, err = source_pick.save_settings({"fail_cooldown_hours": 0})
    assert err and "fail_cooldown_hours" in err


def test_score_magnet_prefers_quality_and_filters_seeders():
    sub = {"name": "剧", "quality": "2160p"}
    st = dict(source_pick.DEFAULT_SETTINGS)
    good = source_pick.score_magnet(
        {"title": "剧 S01E01 2160p HEVC HDR 中字", "source": "nyaa",
         "seeders": 30, "info_hash": "h1", "size_bytes": 2 * 1024 ** 3},
        sub, settings=st, now=1000)
    low = source_pick.score_magnet(
        {"title": "剧 S01E01 1080p x264", "source": "nyaa",
         "seeders": 0, "info_hash": "h2", "size_bytes": 1 * 1024 ** 3},
        sub, settings=st, now=1000)
    assert good["score"] > low["score"]
    assert good["parts"]["quality"] > 0
    assert low["parts"]["quality"] < 0
    assert low["parts"]["seeders"] < 0

    st2 = dict(st, min_seeders=5)
    allowed, why = source_pick.magnet_allowed(
        {"seeders": 0}, low, settings=st2)
    assert allowed is False and "低于阈值" in why
    # jiaofu 不提供做种数，不应被 min_seeders 误杀
    jf = source_pick.score_magnet(
        {"title": "剧 S01E01 2160p", "source": "jiaofu", "seeders": 0,
         "info_hash": "h3"}, sub, settings=st2, now=1000)
    allowed2, _ = source_pick.magnet_allowed({"seeders": 0}, jf, settings=st2)
    assert allowed2 is True


def test_rank_candidates_includes_profile_and_records_failure(monkeypatch):
    def fake_share_info(sc, rc):
        if sc == "dead":
            raise RuntimeError("HTTP 500")
        return {"data": {"list": [
            {"fileName": "剧 S01E01 2160p HEVC DV REMUX 中字.mkv", "fileSize": 4 * 1024 ** 3},
            {"fileName": "剧 S01E02 2160p HEVC DV REMUX 中字.mkv", "fileSize": 4 * 1024 ** 3},
        ]}}

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda *a, **k: {"tree": []})
    cands = [
        {"shareCode": "good", "title": "剧 2160p 中字", "channel": "pansou"},
        {"shareCode": "dead", "title": "剧 2160p 中字", "channel": "pansou"},
    ]
    valid, scored = ranking.rank_candidates(cands, topk=8, prefer_quality="2160p", query="剧")
    assert len(valid) == 1 and valid[0]["shareCode"] == "good"
    assert valid[0]["attrs"]["res"] == "2160p"
    assert valid[0]["attrs"]["codec"] == "hevc"
    assert any("杜比视界" in r for r in valid[0]["reasons"])
    dead = next(x for x in scored if x["shareCode"] == "dead")
    assert dead["valid"] is False
    failures = source_pick.list_failures(limit=10)
    assert any(f["key"] == "dead" and f["fail"] == 1 for f in failures)


def test_rank_candidates_skip_failed_when_configured(monkeypatch):
    source_pick.save_settings({"skip_failed": True})
    now = int(time.time())
    source_pick.record_share("bad", "pansou", False, "boom", now=now)
    monkeypatch.setattr(pan, "cs_share_info", lambda sc, rc: {"data": {"list": [
        {"fileName": "剧 S01E01 2160p.mkv", "fileSize": 1024 ** 3}]}})
    cands = [
        {"shareCode": "bad", "title": "剧 2160p", "channel": "pansou"},
        {"shareCode": "good", "title": "剧 2160p", "channel": "pansou"},
    ]
    valid, _ = ranking.rank_candidates(cands, topk=8, prefer_quality="2160p", query="剧")
    assert [x["shareCode"] for x in valid] == ["good"]


def test_api_routes_get_settings_and_reset():
    r = _call("/api/source_pick", "GET")
    assert r.code == 200 and r.obj["ok"] is True
    assert "settings" in r.obj and "channels" in r.obj

    r = _call("/api/source_pick/settings", "POST", {"prefer_cnsub": False, "min_seeders": 2})
    assert r.code == 200 and r.obj["settings"]["prefer_cnsub"] is False
    assert r.obj["settings"]["min_seeders"] == 2

    r = _call("/api/source_pick/settings", "POST", {"prefer_codec": "nope"})
    assert r.code == 400 and "prefer_codec" in r.obj["error"]

    source_pick.record_share("x", "pansou", True, now=1000)
    r = _call("/api/source_pick/reset", "POST", {})
    assert r.code == 400
    r = _call("/api/source_pick/reset", "POST", {"confirm": True})
    assert r.code == 200 and r.obj["summary"]["total"] == 0

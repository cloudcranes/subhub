"""分享失效与上游异常分类回归测试（不触网）。

CloudSaver /pan123/share-info 对失效分享也会返回 HTTP 500；123 直连预览给出
权威业务原因（分享不存在/提取码错误/分享为空/分享已过期）。这类候选失效
必须按 no_source 处理，不能记成 shareinfo 上游故障（sourceerror）。
"""
import pytest

from integrations import pan, pan123
from services import ranking, source_pick, transfer


@pytest.fixture(autouse=True)
def _isolated_health(tmp_path, monkeypatch):
    monkeypatch.setattr(source_pick, "HEALTH_FILE", str(tmp_path / "source_health.json"))
    source_pick._MEM["path"] = None
    source_pick._MEM["data"] = None
    yield
    source_pick._MEM["path"] = None
    source_pick._MEM["data"] = None


def test_pan123_helper_returns_error_pair(monkeypatch):
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": "分享列表失败：此分享不存在", "tree": []})
    lst, err, biz = ranking._pan123_lst("sc", "")
    assert lst is None
    assert err == "分享列表失败：此分享不存在"
    assert biz is True
    assert ranking.info_errors() == []

    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": True, "tree": [{"name": "剧 S01E01.mkv", "size": 100, "isDir": False}]})
    lst, err, biz = ranking._pan123_lst("sc", "")
    assert lst == [{"fileName": "剧 S01E01.mkv", "fileSize": 100, "isFolder": False}]
    assert err == "" and biz is False

    def _boom(sc, rc):
        raise TimeoutError("timed out")

    monkeypatch.setattr(pan123, "preview_share", _boom)
    ranking.clear_info_errors()
    lst, err, biz = ranking._pan123_lst("sc", "")
    assert lst is None and err == "timed out"
    assert biz is False
    assert ranking.info_errors() == []


@pytest.mark.parametrize("direct_reason", [
    "分享列表失败：此分享不存在",
    "分享列表失败：提取码错误",
    "分享为空（0 文件）",
    "分享已过期",
])
def test_cs_500_dead_share_is_not_upstream(monkeypatch, direct_reason):
    def fake_share_info(sc, rc):
        raise RuntimeError("HTTP Error 500: Internal Server Error")

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": direct_reason, "tree": []})
    calls = []
    monkeypatch.setattr(source_pick, "record_share",
                        lambda *a, **k: calls.append((a, k)) or {})
    valid, scored = ranking.rank_candidates([
        {"shareCode": "dead", "receiveCode": "", "title": "大主宰", "channel": "123"},
    ], query="")
    assert valid == []
    assert scored[0]["valid"] is False
    assert scored[0]["err"] == direct_reason
    assert ranking.info_errors() == []
    assert calls and calls[0][0][0] == "dead" and calls[0][0][2] is False
    assert calls[0][0][3] == direct_reason


def test_cs_empty_list_uses_direct_reason_not_no_list(monkeypatch):
    monkeypatch.setattr(pan, "cs_share_info", lambda sc, rc: {"data": {"list": []}})
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": "分享为空（0 文件）", "tree": []})
    monkeypatch.setattr(source_pick, "record_share", lambda *a, **k: None)
    valid, scored = ranking.rank_candidates([
        {"shareCode": "empty", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert valid == []
    assert scored[0]["err"] == "分享为空（0 文件）"
    assert ranking.info_errors() == []

    # 123 直连沉默（无 error 键）：仍退回旧文案「无 list」，不记上游异常
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {"tree": []})
    valid, scored = ranking.rank_candidates([
        {"shareCode": "silent", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert valid == []
    assert scored[0]["err"] == "无 list"
    assert ranking.info_errors() == []


def test_real_upstream_error_recorded_once_with_direct_text(monkeypatch):
    def fake_share_info(sc, rc):
        raise RuntimeError("HTTP Error 500: Internal Server Error")

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": "分享列表失败：HTTP 502 Bad Gateway", "tree": []})
    monkeypatch.setattr(source_pick, "record_share", lambda *a, **k: None)
    valid, scored = ranking.rank_candidates([
        {"shareCode": "x", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert valid == []
    assert scored[0]["err"] == "分享列表失败：HTTP 502 Bad Gateway"
    errs = ranking.info_errors()
    assert len(errs) == 1
    assert "502" in errs[0]

    # 123 直连抛超时异常：按直连文案记一次上游异常
    monkeypatch.setattr(pan, "cs_share_info", lambda sc, rc: {"data": {"list": []}})

    def _timeout(sc, rc):
        raise TimeoutError("timed out")

    monkeypatch.setattr(pan123, "preview_share", _timeout)
    valid, scored = ranking.rank_candidates([
        {"shareCode": "y", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert scored[0]["err"] == "timed out"
    assert ranking.info_errors() == ["timed out"]


def test_cs_500_valid_123_fallback_no_info_error(monkeypatch):
    def fake_share_info(sc, rc):
        raise RuntimeError("HTTP Error 500: Internal Server Error")

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": True, "tree": [{"name": "剧 S01E01.mkv", "size": 100, "isDir": False}]})
    monkeypatch.setattr(source_pick, "record_share", lambda *a, **k: None)
    valid, scored = ranking.rank_candidates([
        {"shareCode": "ok", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert len(valid) == 1 and valid[0]["shareCode"] == "ok"
    assert valid[0]["via"] == "123"
    assert ranking.info_errors() == []


def test_flush_info_errors_dead_share_stays_no_source(monkeypatch):
    def fake_share_info(sc, rc):
        raise RuntimeError("HTTP Error 500: Internal Server Error")

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": "分享列表失败：此分享不存在", "tree": []})
    monkeypatch.setattr(source_pick, "record_share", lambda *a, **k: None)
    transfer._src_reset()
    transfer._src_ok("cloudsaver", 1)
    ranking.rank_candidates([
        {"shareCode": "dead", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    transfer._flush_info_errors("shareinfo")
    res = transfer.source_error_result({"msg": "123 无可用源"})
    assert res["no_source"] is True
    assert res["source_error"] is False
    assert transfer.last_source_status()["errors"] == []

    # 对照：123 直连报真实上游故障 → sourceerror
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": "分享列表失败：HTTP 502 Bad Gateway", "tree": []})
    transfer._src_reset()
    transfer._src_ok("cloudsaver", 1)
    ranking.rank_candidates([
        {"shareCode": "x", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    transfer._flush_info_errors("shareinfo")
    res = transfer.source_error_result({"msg": "123 无可用源"})
    assert res["source_error"] is True
    assert res["no_source"] is False
    assert any("502" in e for e in res["errors"])


def test_cs_only_error_fallback_preserved_when_123_silent(monkeypatch):
    def fake_share_info(sc, rc):
        raise RuntimeError("HTTP Error 500: Internal Server Error")

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {"tree": []})
    monkeypatch.setattr(source_pick, "record_share", lambda *a, **k: None)
    valid, scored = ranking.rank_candidates([
        {"shareCode": "x", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert valid == []
    assert scored[0]["err"] == "HTTP Error 500: Internal Server Error"
    assert len(ranking.info_errors()) == 1


def test_cs_500_with_business_direct_error_still_records_upstream(monkeypatch):
    def fake_share_info(sc, rc):
        raise RuntimeError("HTTP Error 500: Internal Server Error")

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": "分享列表失败：未登录", "tree": []})
    monkeypatch.setattr(source_pick, "record_share", lambda *a, **k: None)
    valid, scored = ranking.rank_candidates([
        {"shareCode": "x", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert valid == []
    assert scored[0]["err"] == "分享列表失败：未登录"
    errs = ranking.info_errors()
    assert errs == ["分享列表失败：未登录"]


def test_direct_rate_limit_text_is_upstream(monkeypatch):
    def fake_share_info(sc, rc):
        raise RuntimeError("HTTP Error 500: Internal Server Error")

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": "分享列表失败：请勿频繁操作，请稍后再试", "tree": []})
    monkeypatch.setattr(source_pick, "record_share", lambda *a, **k: None)
    valid, scored = ranking.rank_candidates([
        {"shareCode": "x", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert scored[0]["err"] == "分享列表失败：请勿频繁操作，请稍后再试"
    errs = ranking.info_errors()
    assert len(errs) == 1 and "频繁" in errs[0]


def test_transfer_dead_candidate_message_marks():
    assert transfer._has_dead_candidate(["分享为空（0 文件）"]) is True
    assert transfer._has_dead_candidate(["无 list"]) is True
    assert transfer._has_dead_candidate(["分享列表失败：此分享不存在"]) is True
    assert transfer._has_dead_candidate(["分享列表失败：HTTP 500"]) is False
    assert transfer._has_dead_candidate([]) is False


@pytest.mark.parametrize("direct_reason", [
    "分享列表失败：分享已失效",
    "分享列表失败：文件不存在",
    "分享列表失败：此分享已被删除",
])
def test_cs_500_other_business_dead_share_is_not_upstream(monkeypatch, direct_reason):
    """123 结构化业务失败（非上游/限流/鉴权文案）一律按候选失效处理，不依赖固定文案表。"""
    def fake_share_info(sc, rc):
        raise RuntimeError("HTTP Error 500: Internal Server Error")

    monkeypatch.setattr(pan, "cs_share_info", fake_share_info)
    monkeypatch.setattr(pan123, "preview_share", lambda sc, rc: {
        "success": False, "error": direct_reason, "tree": []})
    monkeypatch.setattr(source_pick, "record_share", lambda *a, **k: None)
    valid, scored = ranking.rank_candidates([
        {"shareCode": "dead", "receiveCode": "", "title": "剧", "channel": "123"},
    ], query="")
    assert valid == []
    assert scored[0]["err"] == direct_reason
    assert ranking.info_errors() == []

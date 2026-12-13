"""来源白名单：默认只允许 123（迅雷云盘链路已废弃，空值回退不再放开 xunlei）。"""
from core import config
from services import transfer
from api import search as search_api
from api import downloads as downloads_api


def test_default_transfer_sources_only_123(monkeypatch):
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES", "")
    # D2-P2-5：空值回退为仅 123，不再默认放开已废弃的 xunlei。
    assert transfer._transfer_sources() == ["123"]


def test_search_filter_allows_only_123_and_xunlei():
    assert search_api._allowed_link({"channel": "123网盘(112233)"}) is True
    assert search_api._allowed_link({"channel": "迅雷云盘"}) is True
    assert search_api._allowed_link({"channel": "夸克网盘"}) is False
    assert search_api._allowed_link({"channel": "阿里云盘"}) is False


def test_quark_download_source_is_disabled(monkeypatch):
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES", "123,xunlei")
    assert downloads_api._download_source_allowed("quark") is False
    assert downloads_api._download_source_allowed("123") is True


def test_source_advice_only_lists_allowed_sources(monkeypatch):
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES", "quark,123")
    monkeypatch.setattr(transfer.pan, "link_type_stats",
                        lambda kw: {"123": 0, "quark": 239, "baidu": 162, "xunlei": 57})
    adv, st = transfer._source_advice("某剧")
    assert adv == "123云盘 0条、夸克 239条"
    assert st["baidu"] == 162
    assert "百度" not in adv and "迅雷" not in adv


def test_source_advice_silent_when_only_123_allowed(monkeypatch):
    monkeypatch.setitem(config.ENV, "PAN_TRANSFER_SOURCES", "123")
    monkeypatch.setattr(transfer.pan, "link_type_stats",
                        lambda kw: {"123": 0, "quark": 239})
    assert transfer._source_advice("某剧")[0] == ""

from services import metainfo


def test_zhetian_4k_cnsub_webdl():
    mi = metainfo.parse({"title": "遮天 4K/2160P 简体字幕 WEB-DL"})
    assert mi["pix"] == "2160p"
    assert "CNSUB" in mi["sub"]
    assert mi["codec"] == ""
    assert mi["is_pack"] is False


def test_zhetian_nianfan3_dolby():
    mi = metainfo.parse({"title": "遮天 年番3 (2025) WEB-4k-臻彩-杜比音效"})
    assert mi["season"] == 3
    assert "杜比" in mi["edition"]


def test_x265_1080p_pack_range():
    mi = metainfo.parse({"title": "x265 1080p 中字 合集 01-12"})
    assert mi["codec"] == "H265"
    assert mi["pix"] == "1080p"
    assert mi["is_pack"] is True
    assert mi["episodes"] == list(range(1, 13))


def test_garbage_and_empty_no_raise():
    for bad in [None, {}, "garbage!!!", {"title": None}, 12345, []]:
        mi = metainfo.parse(bad)
        assert isinstance(mi, dict)
        assert mi["episodes"] == []
        assert mi["pix"] == "unknown"
        assert mi["season"] == 0

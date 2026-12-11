from services import normalize


def test_num_cn_and_digits():
    assert normalize._num("二十") == 20
    assert normalize._num("十二") == 12
    assert normalize._num("二十三") == 23
    assert normalize._num("10") == 10


def test_parse_season_quality():
    assert normalize._parse_season("第二季") == 2
    assert normalize._parse_season("Show S02") == 2
    assert normalize._parse_season("名侦探柯南") == 1
    assert normalize._parse_quality("1080P") == "1080p"
    assert normalize._parse_quality("4K") == "2160p"


def test_parse_episode():
    assert normalize._parse_episode("Show.S01E05.1080p.mkv") == 5
    assert normalize._parse_episode("[ANi] 01 [1080P].mkv") == 1
    assert normalize._parse_episode("第12集.mp4") == 12
    # 年份与分辨率不能被当成集号
    assert normalize._parse_episode("Movie.2019.1080p.mkv") is None

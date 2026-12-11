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


def test_fp1_subdir_season_inherits_parent():
    """F-P2-1：Season 2/Extras/ 这类无季标记子目录应继承父目录季号（2），
    而非因 _parse_season 恒非 None 被误判为第 1 季。"""
    from services import normalize
    # Extras 无季标记 → _season_or_none 返回 None → 走 folder_season 继承分支
    assert normalize._season_or_none("Extras") is None
    # 父目录 Season 2 解析为 2
    assert normalize._parse_season("Season 2") == 2
    # 反例：旧的 _parse_season("Extras") 恒为 1（这正是缺陷来源）
    assert normalize._parse_season("Extras") == 1

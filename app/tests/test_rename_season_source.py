# -*- coding: utf-8 -*-
"""季号来源回归：来源路径里的季号不能被搬家/改名丢掉。

`Show/Season 3/01.mkv` 这类只有裸集号的文件，季号只存在于相对路径；
只看文件名会兜底 S01，把 S3 集数写成 S01Exx。
"""
from services import transfer, transfer_backends


def test_season_for_reads_source_relative_path():
    assert transfer._season_for("Show", "01.mkv", "Show/Season 3/01.mkv") == 3
    assert transfer._season_for("Show", "01.mkv", "Show/S03/01.mkv") == 3


def test_season_for_keeps_season_zero_and_default():
    # 特别篇 S00 不能被 `or 1` 吞掉
    assert transfer._season_for("Show", "01.mkv", "Show/S00/01.mkv") == 0
    # 文件名与路径都没有季号时，订阅自带的季号优先于兜底 1
    assert transfer._season_for("Show", "01.mkv", None, 3) == 3
    # 订阅 season=0 表示不限季/全季，不能写成 S00
    assert transfer._season_for("Show", "01.mkv", None, 0) == 1
    # 剧名自身带显式季号时仍以剧名为准
    assert transfer._season_for("Show 第二季", "01.mkv", None, 3) == 2


def test_want_name_for_carries_rel_season():
    name = transfer._want_name_for("Show", "01.mp4", "Show/Season 3/01.mp4")
    assert name and "S03E01" in name


def test_copy_scan_passes_rel_to_want_name():
    rel = "Show/Season 3/01.mp4"
    todo, skipped = transfer_backends._copy_scan_existing(
        [rel], {rel: {"size": 1, "url": "u"}}, "Show", set(), set(), set(), "url")
    assert not skipped
    assert len(todo) == 1
    assert "S03E01" in (todo[0][2] or "")

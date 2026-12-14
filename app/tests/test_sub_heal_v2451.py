"""v2.45.1 自愈检查：限定季订阅忽略其他季文件（other_season 不报越界）。"""
from services import sub_heal


def _detail(counts):
    return {"media_type": "tv", "seasons": [
        {"season_number": sn, "episode_count": cnt, "air_date": "2020-01-01"}
        for sn, cnt in sorted(counts.items())
    ]}


def _files(*rows):
    out = []
    for i, row in enumerate(rows):
        name, size, season = row
        out.append({
            "file_id": "f%d" % (i + 1), "parent_id": "p1",
            "dir_name": "Season %d" % season, "name": name,
            "size": size, "depth": 1,
        })
    return out


def test_plan_limited_season_ignores_other_season_files():
    sub = {"id": 5, "name": "限定季", "category": "日番", "media_type": "tv",
           "season": 2}
    files = _files(
        *[("限定季 (2024) - S01E%02d [1080p].mp4" % e, 100, 1) for e in range(1, 13)],
        *[("限定季 (2024) - S02E%02d [1080p].mp4" % e, 100, 2) for e in range(1, 11)],
    )
    p = sub_heal.build_plan_from(sub, files, detail=_detail({1: 12, 2: 10}),
                                 folder_id="d5", folder_name="限定季 (2024)",
                                 today="2026-12-14")
    assert p["counts"]["out_of_range"] == 0
    assert p["counts"]["wrong_episode"] == 0
    assert p["counts"]["missing_episode"] == 0
    assert p["out_of_range"] == []
    assert not any(a["type"] == "manual" for a in p["actions"])
    assert p["needs_attention"] is False
    assert p["ok"] is True


def test_plan_limited_season_keeps_real_out_of_range():
    sub = {"id": 6, "name": "限定季", "category": "日番", "media_type": "tv",
           "season": 2}
    files = _files(
        ("限定季 (2024) - S01E01 [1080p].mp4", 100, 1),
        ("限定季 (2024) - S02E01 [1080p].mp4", 100, 2),
        ("限定季 (2024) - S02E99 [1080p].mp4", 100, 2),
    )
    p = sub_heal.build_plan_from(sub, files, detail=_detail({1: 12, 2: 10}),
                                 folder_id="d6", folder_name="限定季 (2024)",
                                 today="2026-12-14")
    assert p["counts"]["out_of_range"] == 1
    assert [x["raw_episode"] for x in p["out_of_range"]] == [99]
    assert p["out_of_range"][0]["reason"] == "out_of_range"
    manual = next(a for a in p["actions"] if a["type"] == "manual")
    assert len(manual["out_of_range"]) == 1
    assert manual["out_of_range"][0]["raw_episode"] == 99

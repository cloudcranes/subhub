from services import substat


def test_single_tmdb_season_maps_multi_season_library(monkeypatch):
    sub = {"id": 990001, "name": "合并季测试", "category": "日番",
           "media_type": "tv", "season": 0, "tmdb_id": 1}
    detail = {"media_type": "tv", "seasons": [{
        "season_number": 1, "episode_count": 4, "air_date": "2020-01-01",
        "_season_total": 4, "name": "第 1 季",
    }]}
    monkeypatch.setattr(substat.tmdb, "details", lambda *a, **k: detail)
    monkeypatch.setattr(substat, "_strm_existing", lambda *a, **k: None)
    monkeypatch.setattr(substat, "_existing_set", lambda *a, **k: {
        (1, 1), (1, 2), (2, 1), (2, 2),
    })
    substat._CACHE.clear()
    out = substat._describe(sub)
    c = out["completion"]
    assert c["expected"] == 4
    assert c["existing"] == 4
    assert c["missing"] == 0
    assert c["complete"] is True


def test_library_scan_no_indexerror_on_chinese_season_no_digits(monkeypatch, tmp_path):
    """F-P2-15：文件名仅含中文季标记（如「第二季」）而无 ASCII 数字时，
    library.scan 的兜底分支不得 IndexError（原会 500）。"""
    from services import library
    from core import config
    root = tmp_path / "strm"
    show = root / "日番" / "测试剧"
    show.mkdir(parents=True)
    # 含季标记（第二季）但无 ASCII 数字的 strm 文件名
    (show / "剧名 第二季.strm").write_text("http://x", encoding="utf-8")
    # 正常的 S01E02
    (show / "剧名 S01E02.strm").write_text("http://x", encoding="utf-8")
    monkeypatch.setitem(config.ENV, "STRM_ROOT", str(root))
    r = library.scan("测试剧", root=str(root))
    assert r["found"] is True
    # S01E02 正常解析进第 1 季
    assert 2 in r["seasons"].get(1, [])

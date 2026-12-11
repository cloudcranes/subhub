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


def test_fp214_movie_present_recurses_one_level(monkeypatch):
    """F-P2-14：电影文件落在 123 剧目录的子目录里时，_movie_present 应递归一层识别为已入库。"""
    from services import substat
    import os as _os
    # 本地 STRM 目录为空 → 走 123 兜底
    monkeypatch.setattr(substat.os, "listdir", lambda p: [])
    monkeypatch.setattr(substat.episodes, "resolve_show_dir_multi",
                        lambda cat, names: ("FID_ROOT", "剧名"))
    from integrations import pan123
    calls = {}

    def _list_dir(pid):
        calls.setdefault(pid, 0)
        calls[pid] += 1
        if pid == "FID_ROOT":
            return [{"FileName": "SubDir", "FileId": "FID_SUB", "Type": 1}]
        if pid == "FID_SUB":
            return [{"FileName": "电影 2020.mkv", "FileId": "F_FILE", "Type": 0}]
        return []

    monkeypatch.setattr(pan123, "_list_dir", _list_dir)
    present, src = substat._movie_present({"name": "电影名", "keyword": "电影名", "category": "华语电影"}, {"title": "电影名"})
    assert present is True and src == "drive"

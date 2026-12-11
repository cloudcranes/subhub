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

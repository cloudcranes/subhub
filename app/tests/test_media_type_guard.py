from services import episodes, transfer


def _movie_tree():
    return [
        {"isDir": False, "name": "名侦探柯南：百万美元的五棱星 (2024) .mkv", "rel": "合集/2024.mkv"},
        {"isDir": False, "name": "fanart.jpg", "rel": "合集/fanart.jpg"},
    ]


def _tv_tree():
    return [
        {"isDir": False, "name": "名侦探柯南 S01E01.mp4", "rel": "剧集/名侦探柯南 S01E01.mp4"},
        {"isDir": False, "name": "名侦探柯南 S01E02.mp4", "rel": "剧集/名侦探柯南 S01E02.mp4"},
    ]


def test_tree_has_episode_ignores_movie_collection():
    assert episodes.tree_has_episode(_movie_tree()) is False


def test_tree_has_episode_accepts_episode_files():
    assert episodes.tree_has_episode(_tv_tree()) is True


def test_tv_media_rejects_non_episode_tree_and_marks_ranking():
    ranking = [{"shareCode": "MOV", "title": "名侦探柯南", "valid": True, "title_match": 1.0}]
    out = transfer._mark_non_episode_trees(
        [{"shareCode": "MOV", "tree": _movie_tree()}], ranking, "tv")
    assert out == []
    assert ranking[0]["valid"] is False
    assert "非剧集资源" in ranking[0]["err"]


def test_missing_media_type_defaults_to_tv():
    ranking = [{"shareCode": "MOV", "title": "名侦探柯南", "valid": True}]
    out = transfer._mark_non_episode_trees(
        [{"shareCode": "MOV", "tree": _movie_tree()}], ranking, None)
    assert out == []
    assert ranking[0]["valid"] is False


def test_movie_media_keeps_movie_tree():
    ranking = [{"shareCode": "MOV", "title": "名侦探柯南：独眼的残像", "valid": True}]
    trees = [{"shareCode": "MOV", "tree": _movie_tree()}]
    out = transfer._mark_non_episode_trees(trees, ranking, "movie")
    assert out == trees
    assert ranking[0]["valid"] is True


def test_plan_store_caches_no_source(tmp_path, monkeypatch):
    monkeypatch.setattr(transfer, "_PLAN_CACHE", {})
    monkeypatch.setattr(transfer, "_PLAN_DISK", {})
    monkeypatch.setattr(transfer, "_PLAN_FILE", str(tmp_path / "plan_cache.json"))
    transfer._plan_store("key", {"ok": False, "no_source": True, "msg": "无源"})
    got = transfer._plan_cache_get("key")
    assert got and got[1]["no_source"] is True

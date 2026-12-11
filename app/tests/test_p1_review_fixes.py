import pytest

from services import episodes, metainfo, ranking, library_apply


def test_existing_episodes_raises_when_both_scans_fail(monkeypatch):
    monkeypatch.setattr(episodes, "resolve_show_dir", lambda c, n: ("123", "x"))

    def boom(fid):
        raise RuntimeError("123 限流")

    monkeypatch.setattr(episodes, "_scan_eps_strict", boom)
    with pytest.raises(episodes.EpisodeScanError):
        episodes.existing_episodes("日番", "x")


def test_scan_eps_strict_recurses_nested_season_dirs(monkeypatch):
    tree = {
        "1": [{"FileName": "Season 1", "Type": "1", "FileId": "2"}],
        "2": [{"FileName": "Extras", "Type": "1", "FileId": "3"}],
        "3": [{"FileName": "Show.S01E05.mkv", "Type": "0", "FileId": "4"}],
    }
    monkeypatch.setattr(episodes.pan123, "_list_dir", lambda fid: tree[str(fid)])
    assert episodes._scan_eps_strict("1") == {(1, 5)}


def test_negative_cnsub_is_not_subtitle():
    assert "CNSUB" not in metainfo._parse_sub("剧名 无中字 2160p")
    assert "CNSUB" in metainfo._parse_sub("剧名 中字 2160p")


def test_unknown_quality_is_neutral_not_below_720p():
    assert ranking._qs("") == 3
    assert ranking._qs("") > ranking._qs("720p")


def test_manifest_id_rejects_path_traversal(tmp_path, monkeypatch):
    monkeypatch.setattr(library_apply, "MANIFEST_DIR", str(tmp_path))
    with pytest.raises(ValueError):
        library_apply._manifest_path("../../etc/passwd")


def test_fp27_features_counts_by_season_episode():
    """F-P2-7：S01E01 与 S02E01 应计为 2 集（按 (季,集) 去重），而非塌成集号 1。"""
    from services import ranking
    lst = [{"fileName": "剧名 S01E01.mkv", "fileSize": 1},
           {"fileName": "剧名 S02E01.mkv", "fileSize": 1},
           {"fileName": "剧名 S01E02.mkv", "fileSize": 1}]
    link = {"title": "剧名", "link": ""}
    f = ranking.features(link, lst)
    assert f["episodes"] == 3


def test_fp27_tree_features_counts_by_season_episode():
    from services import ranking
    tree = [{"name": "剧名 S01E01.mkv", "isDir": False},
            {"name": "剧名 S02E01.mkv", "isDir": False}]
    f = ranking.tree_features(tree)
    assert f["episodes"] == 2

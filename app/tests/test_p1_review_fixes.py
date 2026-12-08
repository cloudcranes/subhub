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

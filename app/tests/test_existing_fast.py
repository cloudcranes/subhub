"""existing_fast：本地 strm 快照优先、与 123 一致则省扫描、不一致回源并告警。"""
from services import episodes


def test_eps_from_filename_range():
    assert episodes.eps_from_filename("Show S01E01.mkv") == [(1, 1)]
    assert episodes.eps_from_filename("Show S03E21-E22.strm") == [(3, 21), (3, 22)]


def test_consistent_uses_strm_no_rescan(monkeypatch):
    monkeypatch.setattr(episodes, "local_strm_existing", lambda c, n: {(1, 1), (1, 2)})
    def boom(c, t):
        raise AssertionError("不应回源扫描")
    monkeypatch.setattr(episodes, "existing_episodes", boom)
    r = episodes.existing_fast("cat", "show", file_names=["a S01E01.mkv", "a S01E02.mkv"])
    assert r == {(1, 1), (1, 2)}


def test_mismatch_falls_back_to_authoritative(monkeypatch):
    monkeypatch.setattr(episodes, "local_strm_existing", lambda c, n: {(1, 1)})
    calls = []
    monkeypatch.setattr(episodes, "existing_episodes", lambda c, t: (calls.append(1) or {(1, 1), (1, 2)}))
    r = episodes.existing_fast("cat", "show", file_names=["a S01E01.mkv", "a S01E02.mkv"])
    assert r == {(1, 1), (1, 2)} and calls


def test_no_strm_uses_drive_files(monkeypatch):
    monkeypatch.setattr(episodes, "local_strm_existing", lambda c, n: None)
    def boom(c, t):
        raise AssertionError("123 文件名已知时不应回源")
    monkeypatch.setattr(episodes, "existing_episodes", boom)
    r = episodes.existing_fast("cat", "show", file_names=["a S01E01.mkv"])
    assert r == {(1, 1)}


def test_no_strm_no_files_scans(monkeypatch):
    monkeypatch.setattr(episodes, "local_strm_existing", lambda c, n: None)
    monkeypatch.setattr(episodes, "existing_episodes", lambda c, t: {(2, 5)})
    r = episodes.existing_fast("cat", "show", file_names=None)
    assert r == {(2, 5)}


def test_local_strm_existing_parses_non_sxxexx(tmp_path, monkeypatch):
    """D2-P2-9：SmartStrm 沿用视频名（不含 SxxExx）的 strm 也要算作已存在集，
    与 substat._strm_existing 口径一致，避免 existing_fast 信任快照时漏判已存在集重复转存。"""
    from core import config
    d = tmp_path / "电视剧" / "剧A" / "Season 1"
    d.mkdir(parents=True)
    (d / "剧A S01E03 1080p.strm").write_text("")
    # SmartStrm 风格：直接沿用视频名，没有 SxxExx
    (d / "剧A E05 2160p.Panda.(mp4).strm").write_text("")
    monkeypatch.setitem(config.ENV, "STRM_ROOT", str(tmp_path))
    r = episodes.local_strm_existing("电视剧", ["剧A"])
    assert r == {(1, 3), (1, 5)}

# -*- coding: utf-8 -*-
"""2.35.1 回归：strm 空壳目录与 substat 真实目录名（磁力下载链路已删除，仅保留通用用例）。"""
from services import strm, substat


# ── strm 空壳目录 ─────────────────────────────────────────────────────────

def test_strm_dir_prefers_directory_with_strm(tmp_path, monkeypatch):
    root = tmp_path / "strm"
    cat = root / "日番"
    shell = cat / "剧"
    real = cat / "剧 (2026)"
    (real / "Season 1").mkdir(parents=True)
    shell.mkdir()
    (real / "Season 1" / "剧 - S01E01.strm").write_text("x", encoding="utf-8")
    monkeypatch.setattr(strm.config, "g",
                        lambda k, d="": str(root) if k == "STRM_ROOT" else d)
    assert strm._strm_dir_for("日番", "剧") == str(real)


# ── substat 真实目录名 ────────────────────────────────────────────────────

def test_existing_set_reports_resolved_folder(monkeypatch):
    monkeypatch.setattr(substat.episodes, "resolve_show_dir_multi",
                        lambda category, names: ("fid-1", "剧 (2026)"))
    monkeypatch.setattr(substat.episodes, "_scan_eps_strict",
                        lambda folder: {("S01", 1)})
    out = {}
    got = substat._existing_set({"name": "剧", "category": "日番"}, None, out=out)
    assert got == {("S01", 1)}
    assert out["folder"] == "剧 (2026)"


def test_movie_completion_carries_strm_ok(monkeypatch):
    monkeypatch.setattr(substat, "_movie_present", lambda sub, detail: (True, "strm"))
    out = substat._describe_movie({"name": "电影"}, {})
    assert out["completion"]["strm_ok"] is True

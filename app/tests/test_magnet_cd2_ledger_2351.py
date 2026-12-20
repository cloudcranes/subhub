# -*- coding: utf-8 -*-
"""2.35.1 回归：转移目录分层、取消与通知口径。

覆盖同一链路的前置修复：
- 转移目录按分类/剧名分层，并保留 123 已有 show_dir 原文；
- 整季包内未进 name_map 的字幕等文件随包移走；
- 空壳 strm 目录不能遮蔽真实目录；
- 磁力下载环境类错误分类。
"""
import os

import pytest

from services import magnet_download, qbt_local, strm, substat


# ── 转移目录分层 ──────────────────────────────────────────────────────────

def test_dest_dir_prefers_show_dir_verbatim(tmp_path):
    dest = qbt_local._dest_dir(
        str(tmp_path), "日番",
        {"show_dir": "剧名（2026）", "show": "剧名", "year": "2026", "season": 1})
    assert dest == os.path.join(str(tmp_path), "日番", "剧名（2026）", "Season 1")


def test_dest_dir_falls_back_to_show_year(tmp_path):
    dest = qbt_local._dest_dir(
        str(tmp_path), "日番", {"show": "某剧", "year": "2024", "season": 2})
    assert dest == os.path.join(str(tmp_path), "日番", "某剧 (2024)", "Season 2")


def test_pack_moves_leftover_files_with_subdirs(tmp_path):
    host = tmp_path / "job"
    (host / "Show.S01" / "Subs").mkdir(parents=True)
    (host / "Show.S01" / "E01.mkv").write_bytes(b"video")
    (host / "Show.S01" / "Subs" / "E01.ass").write_bytes(b"sub")
    files = [{"name": "Show.S01/E01.mkv", "progress": 1},
             {"name": "Show.S01/Subs/E01.ass", "progress": 1}]
    items, failed = qbt_local._plan_moves(
        files, str(host), str(tmp_path / "dest"), {},
        [{"src": "E01.mkv", "dst": "剧 - S01E01.mkv", "label": "S01E01"}], True)
    assert failed == []
    got = {rel: dst for rel, _src, dst, _label in items}
    assert got["Show.S01/E01.mkv"] == "剧 - S01E01.mkv"
    # 种子公共根目录去掉，包内子目录保留。
    assert got["Show.S01/Subs/E01.ass"].replace("\\", "/") == "Subs/E01.ass"


def test_pack_skips_incomplete_leftover(tmp_path):
    host = tmp_path / "job"
    host.mkdir()
    (host / "E01.mkv").write_bytes(b"video")
    (host / "E02.mkv.part").write_bytes(b"partial")
    files = [{"name": "E01.mkv", "progress": 1},
             {"name": "E02.mkv.part", "progress": 0.4}]
    items, _failed = qbt_local._plan_moves(
        files, str(host), str(tmp_path / "dest"), {}, [], True)
    assert [rel for rel, _s, _d, _l in items] == ["E01.mkv"]


# ── show_dir 原文与单文件重命名 ───────────────────────────────────────────

def test_override_plan_keeps_show_dir_and_recomputes_target():
    plan = magnet_download._magnet_plan("大理寺日志3 S01E05 1080p.mkv", "日番")
    assert plan["target_name"].startswith("大理寺日志3")
    p2 = magnet_download._recompute_target(
        magnet_download._override_plan(plan, show_dir="大理寺日志（2020）",
                                       season=1, episode=5))
    assert p2["show"] == "大理寺日志" and p2["year"] == "2020"
    assert p2["show_dir"] == "大理寺日志（2020）"
    assert p2["target_name"] == "大理寺日志 (2020) - S01E05 [1080p].mkv"


@pytest.mark.parametrize("msg", [
    "qBittorrent 连接失败（http://192.168.1.170:8079）：[Errno 111] Connection refused",
    "OSError: [Errno 28] No space left on device",
    "QBT_LOCAL_DOWNLOAD_DIR 未配置，无法定位 qB 下载文件",
    "qBittorrent 登录失败：Fails.",
    "qBittorrent HTTP 403：/api/v2/torrents/add",
])
def test_infra_error_patterns(msg):
    assert magnet_download._infra_error(msg) is True


def test_content_error_not_infra():
    assert magnet_download._infra_error("qBittorrent 下载失败（state=error）") is False
    assert magnet_download._infra_error("") is False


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

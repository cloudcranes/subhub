"""task-84 / v2.28.0：磁力链路前端文案改为 教父 + aria2-pro 的静态断言。

仅做前端源码断言与 node --check，不依赖后端/浏览器。
"""
import os
import shutil
import subprocess

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_STATIC = os.path.join(_ROOT, "static")
_PAGES = os.path.join(_STATIC, "js", "pages")


def _read_abs(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _index():
    return _read_abs(os.path.join(_STATIC, "index.html"))


def _search():
    return _read_abs(os.path.join(_PAGES, "search.js"))


def _settings():
    return _read_abs(os.path.join(_PAGES, "settings.js"))


# ---------------- index.html ----------------
def test_index_uses_jiaofu_and_aria2():
    s = _index()
    assert "教父" in s
    assert "aria2-pro" in s
    # 旧的 BT4G / Nyaa 源名不再出现在用户可见文案
    assert "BT4G" not in s
    assert "Nyaa" not in s
    assert "磁力搜索：片名 / 关键词（教父）" in s
    assert "magnet / ed2k：VPS aria2-pro 下载" in s


# ---------------- search.js ----------------
def test_search_empty_state_jiaofu():
    assert "没有找到教父磁力结果。换个关键词，或直接在教父站内检索。" in _search()


def test_search_source_head_aria2():
    s = _search()
    assert "磁力 → VPS aria2-pro（优先）" in s
    # 源头部不再出现 qBittorrent / BT4G / Nyaa
    head = [ln for ln in s.splitlines() if "源健康" in ln][0]
    assert "qBittorrent" not in head and "BT4G" not in head and "Nyaa" not in head


def test_search_no_legacy_terms():
    s = _search()
    assert "qBittorrent" not in s
    assert "BT4G" not in s
    assert "Nyaa" not in s


def test_search_download_dialog_aria2():
    s = _search()
    assert "磁力下载（VPS aria2-pro）" in s
    assert "在 VPS 上用 aria2-pro 下载 magnet" in s
    assert "仍要提交到 aria2-pro 下载" in s
    assert "VPS aria2-pro → 123 自动入库" in s


# ---------------- settings.js ----------------
def test_settings_magnet_sources_desc_jiaofu():
    s = _settings()
    line = [ln for ln in s.splitlines() if "MAGNET_SEARCH_SOURCES" in ln][0]
    assert "教父" in line
    assert "仅使用教父站内磁力搜索；逗号分隔留空表示默认教父" in line
    assert "jiaofu" in line
    # 旧值不应残留
    assert "solidtorrents,bt4g,nyaa" not in line


def test_settings_xunlei_desc_aria2_and_qbt_legacy():
    s = _settings()
    xl = [ln for ln in s.splitlines() if "XUNLEI_LOCAL_DOWNLOAD_ENABLED" in ln][0]
    assert "aria2-pro（优先）" in xl
    # QBT 设置区保留但标注旧分支
    assert "旧分支" in s
    assert "VPS aria2-pro 磁力下载（优先）" in s


# ---------------- node --check ----------------
@pytest.mark.parametrize("name", ["search.js", "settings.js"])
def test_node_check_pages(name):
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过 node --check")
    path = os.path.join(_PAGES, name)
    r = subprocess.run([node, "--check", path], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


def test_node_check_index_inline_ok():
    # index.html 无独立 JS 文件，仅做存在性/文案校验（node --check 三个 JS 见上）
    assert "<script" in _index()

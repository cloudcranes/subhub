"""task-86 / v2.29.0 PanSou 源可见性与排除（前端）静态断言 + node --check。"""
import os
import shutil
import subprocess

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_PAGES = os.path.join(_ROOT, "static", "js", "pages")


def _read(name):
    with open(os.path.join(_PAGES, name), encoding="utf-8") as f:
        return f.read()


# ---------------- search.js ----------------
def test_search_srcnote_element_and_render():
    s = _read("search.js")
    assert "searchSrcNote" in s                    # 提示元素 id
    assert "searchSrcNoteHtml" in s                # 渲染函数
    # renderSearch 内引用该渲染逻辑
    i = s.index("function renderSearch")
    seg = s[i:i + 600]
    assert "searchSrcNoteHtml" in seg


def test_search_source_error_and_partial_toasts():
    s = _read("search.js")
    assert "源站异常" in s
    assert "部分源异常" in s
    assert "source_error" in s
    # 未找到结果（源站异常）空态
    assert "未找到结果（源站异常）" in s


def test_search_saves_src_state_and_excluded_and_plugins():
    s = _read("search.js")
    assert "SEARCH_SRC = {" in s
    assert "pansou" in s
    assert "excluded" in s
    assert "已排除源" in s
    assert "plugin_failing" in s
    assert "PanSou 异常插件" in s


# ---------------- settings.js ----------------
def test_settings_meta_pansou_keys():
    s = _read("settings.js")
    meta_i = s.index("const SET_META")
    meta_end = s.index("const COMMON_ACCOUNT")
    meta = s[meta_i:meta_end]
    assert "PANSOU_EXCLUDE_SOURCES" in meta
    assert "PanSou 排除源" in meta
    assert "dy4k,kkv" in meta
    assert "PANSOU_HEALTH_TTL" in meta
    assert "PanSou 健康度缓存（秒）" in meta


def test_settings_adv_connect_has_pansou_keys():
    s = _read("settings.js")
    adv = [ln for ln in s.splitlines() if ln.startswith("const ADV_CONNECT")][0]
    assert "PANSOU_EXCLUDE_SOURCES" in adv
    assert "PANSOU_HEALTH_TTL" in adv


# ---------------- node --check ----------------
@pytest.mark.parametrize("name", ["search.js", "settings.js"])
def test_node_check(name):
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过 node --check")
    r = subprocess.run([node, "--check", os.path.join(_PAGES, name)],
                       capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

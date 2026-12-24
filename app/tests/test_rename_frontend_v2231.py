"""task-70 / v2.26.0 P1：123 重命名预览与失败可见 前端静态断言。

只做前端源码断言与 node --check，不依赖后端/浏览器。
"""
import os
import shutil
import subprocess

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_JS = os.path.join(_ROOT, "static", "js", "pages")


def _read(name):
    with open(os.path.join(_JS, name), encoding="utf-8") as f:
        return f.read()


def _read_subs():
    return "\n".join(_read(n) for n in ("subs.js", "subs_ops.js", "subs_plan.js", "subs_form.js"))


def test_subs_rename_preview_markers():
    s = _read_subs()
    assert "rename_preview" in s
    assert "命名预览" in s
    assert "subRenamePreview" in s
    # task-71 约定：三个参数始终发送（显式空串=清空）
    assert "params.set('ep_template'" in s
    assert "params.set('rename_regex'" in s
    assert "params.set('rename_repl'" in s
    # 未保存/新建提示与 50 条上限
    assert "请先保存订阅后再预览" in s
    assert "仅显示前 50 条" in s
    # task-73：模板 placeholder / hint 同步
    assert "留空默认：剧名 (年份) - SxxExx - 标题 [清晰度].ext" in s
    assert "{show}/{year}/{season}/{episode}/{title}/{quality}/{ext}" in s
    assert "模板键：{show}/{year}/{season}/{episode}/{title}/{quality}/{ext}" in s
    assert "S{season:02d}E{episode:02d}" not in s
    # 只读：不得把预览结果写回 #pet/#prgx/#prp
    fn = s.split("async function subRenamePreview", 1)[1].split("\n}", 1)[0]
    assert "$('#pet').value =" not in fn
    assert "$('#prgx').value =" not in fn
    assert "$('#prp').value =" not in fn


def test_tasks_rename_failed_marker():
    s = _read("tasks.js")
    assert "rename_failed" in s
    assert "命名待修复" in s
    assert "slice(0, 2)" in s  # 前 2 条原因


def test_media_strm_failed_toast():
    s = _read("media.js")
    assert "strm === 'failed'" in s or 'strm === "failed"' in s
    assert "strm 刷新失败，稍后会自动重试" in s


@pytest.mark.parametrize("name", ["subs.js", "subs_ops.js", "subs_plan.js", "subs_form.js", "tasks.js", "media.js"])
def test_node_check(name):
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过 node --check")
    path = os.path.join(_JS, name)
    r = subprocess.run([node, "--check", path], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr

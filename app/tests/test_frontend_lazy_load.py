"""前端页面脚本懒加载（index.html 只直载核心 + 仪表盘，其余由 boot.js 按需加载）回归。

  1. 静态：index.html 直载清单、PAGE_SCRIPTS 覆盖所有页面脚本与 PAGE_IDS；
  2. node vm：_loadPageScripts 顺序加载、并发 single-flight、失败可重试、whenPageReady 语义。
"""
import json
import os
import re
import shutil
import subprocess
import tempfile

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ST = os.path.join(_ROOT, "static")
_JS = os.path.join(_ST, "js", "pages")
_BOOT = os.path.join(_ST, "js", "boot.js")
_SUBS_FILES = ["js/pages/subs.js", "js/pages/subs_ops.js", "js/pages/subs_plan.js", "js/pages/subs_form.js"]


def _read(path):
    with open(path, encoding="utf-8") as f:
        return f.read()


def _page_scripts_map():
    boot = _read(_BOOT)
    m = re.search(r"const PAGE_SCRIPTS = \{(.*?)\n\};", boot, re.S)
    assert m, "boot.js 缺少 PAGE_SCRIPTS"
    mapping = {}
    for k, v in re.findall(r"(\w+): \[([^\]]*)\]", m.group(1)):
        mapping[k] = re.findall(r"'([^']+)'", v)
    return boot, mapping


def test_index_html_only_eager_core_and_dash():
    idx = _read(os.path.join(_ST, "index.html"))
    m = re.search(r"\[([^\]]*)\]\.forEach\(function\(s\)", idx)
    assert m, "index.html 缺少启动脚本清单"
    eager = re.findall(r"'([^']+)'", m.group(1))
    assert eager == ["js/cache.js", "js/api.js", "js/ui.js", "js/pages/dash.js", "js/boot.js"]


def test_page_scripts_cover_all_pages_and_files():
    boot, mapping = _page_scripts_map()
    ids = re.findall(r"'([^']+)'", re.search(r"const PAGE_IDS = \[([^\]]*)\]", boot).group(1))
    assert set(ids) <= set(mapping), "PAGE_IDS 有页面未在 PAGE_SCRIPTS 登记"
    listed = set()
    for files in mapping.values():
        for rel in files:
            assert os.path.exists(os.path.join(_ST, rel)), "PAGE_SCRIPTS 指向不存在的文件：%s" % rel
            listed.add(os.path.basename(rel))
    on_disk = set(os.listdir(_JS))
    # dash.js 由 index.html 首屏直载；其余页面脚本必须都可由懒加载清单到达
    assert on_disk - {"dash.js"} <= listed, "存在未登记懒加载的页面脚本：%s" % sorted(on_disk - {"dash.js"} - listed)
    assert mapping["subs"] == _SUBS_FILES
    assert mapping["discover"] == ["js/pages/search.js"]


_HARNESS = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const bootPath = process.argv[2];
const noop = () => {};
const cls = { toggle: noop, add: noop, remove: noop, contains: () => false };
function mkEl() {
  return { classList: cls, style: {}, dataset: {}, setAttribute: noop, removeAttribute: noop,
           getAttribute: () => null, addEventListener: noop, querySelector: () => null,
           querySelectorAll: () => [], focus: noop, contains: () => false, appendChild: noop };
}
const scripts = [];
const ctx = vm.createContext({
  document: {
    addEventListener: noop, querySelector: () => null, querySelectorAll: () => [],
    getElementById: () => null, documentElement: mkEl(),
    createElement: tag => { const s = mkEl(); s.tag = tag; s.src = ''; s.async = true; scripts.push(s); return s; },
    body: { classList: cls, style: {}, appendChild: s => { s._appended = true; } },
  },
  localStorage: { getItem: () => null, setItem: noop },
  window: { matchMedia: () => ({ matches: false, addEventListener: noop }), addEventListener: noop, scrollTo: noop },
  location: { hash: '#/dash', pathname: '/' },
  console, setTimeout: () => 0, clearTimeout: noop, setInterval: () => 0, clearInterval: noop,
  requestAnimationFrame: () => 0, AbortController: class { constructor() { this.signal = {}; } abort() {} },
  fetch: async () => ({ ok: false, json: async () => ({}) }),
  PAGETITLE: {}, PAGESUB: {}, LOADERS: { dash: () => {} },
  $: () => null, $$: () => [], esc: v => String(v == null ? '' : v), attr: v => String(v == null ? '' : v),
  int: v => parseInt(v, 10) || 0, api: async () => ({}), Cache: { get: () => null, set: noop },
  toast: noop, setAppInert: noop, focusables: () => [], trapFocus: noop, __done: [],
});
const run = code => vm.runInContext(code, ctx);
vm.runInContext(fs.readFileSync(bootPath, 'utf8'), ctx, { filename: bootPath });
scripts.length = 0;
run("window.__P=''; window.V='2.57.0';");
run("_loadPageScripts('subs', function(){ __done.push('a'); }); _loadPageScripts('subs', function(){ __done.push('b'); });");
const srcs = [];
let guard = 0;
while (scripts.some(s => !s._fired) && guard++ < 20) {
  const s = scripts.find(x => !x._fired);
  s._fired = true;
  assert.ok(s._appended, '脚本必须 appendChild 到 body');
  assert.strictEqual(s.async, false, '动态脚本需按序执行');
  srcs.push(s.src);
  s.onload();
}
assert.deepStrictEqual(srcs, [
  '/static/js/pages/subs.js?v=2.57.0',
  '/static/js/pages/subs_ops.js?v=2.57.0',
  '/static/js/pages/subs_plan.js?v=2.57.0',
  '/static/js/pages/subs_form.js?v=2.57.0',
], '并发调用应 single-flight 顺序加载一次');
assert.deepStrictEqual(ctx.__done, ['a', 'b'], '就绪后按注册顺序回调');
run("whenPageReady('subs', function(){ __done.push('c'); });");
assert.deepStrictEqual(ctx.__done, ['a', 'b', 'c'], '已就绪页面同步回调');
// 失败路径：onerror 后状态复位，下次进入可重试
run("whenPageReady('tasks', function(){ __done.push('t1'); });");
const t1 = scripts[scripts.length - 1];
assert.ok(t1.src.indexOf('/static/js/pages/tasks.js?v=2.57.0') >= 0, t1.src);
t1.onerror();
assert.deepStrictEqual(ctx.__done, ['a', 'b', 'c', 't1']);
const before = scripts.length;
run("whenPageReady('tasks', function(){ __done.push('t2'); });");
assert.strictEqual(scripts.length, before + 1, '失败后应可重新发起加载');
scripts[scripts.length - 1].onload();
assert.deepStrictEqual(ctx.__done, ['a', 'b', 'c', 't1', 't2']);
// 带 __P 前缀的 URL
run("window.__P='/app'; window.V='9.9.9';");
run("whenPageReady('reap', function(){});");
assert.strictEqual(scripts[scripts.length - 1].src, '/app/static/js/pages/reap.js?v=9.9.9');
console.log(JSON.stringify({lazy: 'ok'}));
"""


def test_lazy_loader_node_behavior():
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过懒加载逻辑断言")
    fd, path = tempfile.mkstemp(suffix=".js", prefix="subhub_lazy_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_HARNESS)
        r = subprocess.run([node, path, _BOOT], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout.strip().splitlines()[-1]) == {"lazy": "ok"}
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

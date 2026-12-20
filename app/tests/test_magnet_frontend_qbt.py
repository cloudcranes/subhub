# -*- coding: utf-8 -*-
"""H 组：前端新行为 —— magnet kind、重试/停止、设置页与文案改为本机 qBittorrent。

对应规格第 7 节 H1–H8。
"""
import os
import shutil
import subprocess
import tempfile

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ST = os.path.join(_ROOT, "static")
_JS = os.path.join(_ST, "js", "pages")


def _read(rel):
    with open(os.path.join(_ST, rel), encoding="utf-8") as f:
        return f.read()


_PRELUDE = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const [stDir, pagesDir] = process.argv.slice(2);
function mkctx() {
  const S = { q: () => null, views: [], calls: [], toasts: [] };
  const cls = { toggle(){}, add(){}, remove(){}, contains(){ return false; } };
  function el() { return { addEventListener(){}, querySelector(){ return null; },
    querySelectorAll(){ return []; }, classList: cls, style: {},
    setAttribute(){}, removeAttribute(){}, getAttribute(){ return null; },
    insertAdjacentHTML(){}, dataset: {}, focus(){}, contains(){ return false; },
    hidden: false, textContent: '', innerHTML: '' }; }
  return vm.createContext({
    document: {
      addEventListener(){},
      querySelector(sel){ return S.q(sel); },
      querySelectorAll(){ return []; },
      createElement: el,
      getElementById(){ return null; },
      documentElement: { classList: cls, style: { setProperty(){} } },
      body: { classList: cls, style: {}, contains(){ return true; } }
    },
    localStorage: { getItem(){ return null; }, setItem(){}, removeItem(){}, length: 0, key(){ return null; } },
    window: { matchMedia(){ return { matches: false }; }, addEventListener(){}, scrollTo(){} },
    location: { hash: '', pathname: '/' },
    console,
    fetch: async () => ({ ok: false, status: 0, text: async () => '', json: async () => ({}) }),
    setTimeout: () => 0, clearTimeout(){}, setInterval: () => 0, clearInterval(){},
    requestAnimationFrame: () => 0,
    AbortController: class { constructor(){ this.signal = {}; } abort(){} },
    stateView(n, o){ S.views.push(o || {}); },
    confirmDialog: async () => true,
    promptDialog: async () => '欧美剧',
    closeDrawer(){}, goPage(){}, openDrawer(){},
    _currentPage: 'tasks',
    __S: S
  });
}
function load(ctx, p) { vm.runInContext(fs.readFileSync(p, 'utf8'), ctx, { filename: p }); }
function run(ctx, code) { return vm.runInContext(code, ctx); }
const J = x => JSON.parse(JSON.stringify(x));
function tasksCtx() {
  const c = mkctx();
  load(c, stDir + '/js/api.js');
  load(c, pagesDir + '/tasks.js');
  return c;
}
"""


def _node(body):
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过前端逻辑断言")
    script = _PRELUDE + "\n(async () => {\n" + body + "\n})().catch(e => { console.error(e && e.stack || e); process.exit(1); });\n"
    fd, path = tempfile.mkstemp(suffix=".js", prefix="subhub_magnet_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(script)
        r = subprocess.run([node, path, _ST, _JS], capture_output=True,
                           text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert r.stdout.strip().splitlines()[-1] == "OK"
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# ---------------------------------------------------------------- H1
def test_magnet_kind_meta():
    _node(r"""
const c = tasksCtx();
assert.ok(run(c, "Object.prototype.hasOwnProperty.call(TASK_KIND_META, 'magnet')"));
assert.ok(run(c, "Object.prototype.hasOwnProperty.call(TASK_KIND_META, 'magnet_dl')"));
const sub = J(run(c, "taskKindMeta('magnet')"));
assert.strictEqual(sub.label, '磁力补集');
const dl = J(run(c, "taskKindMeta('magnet_dl')"));
assert.strictEqual(dl.label, '磁力下载');
assert.strictEqual(dl.icon, '⇊');
assert.strictEqual(dl.color, '#22d3ee');
console.log('OK');
""")


# ---------------------------------------------------------------- H2
def test_magnet_retry_posts_magnet_route():
    _node(r"""
const c = tasksCtx();
run(c, "TASKS = [{id: 11, kind: 'magnet_dl', status: 'fail', message: 'x', ts: 0, target: 'Show', sid: 0, detail: {url: 'magnet:?xt=urn:btih:abc', name: 'Show', category: '欧美剧'}}];");
run(c, "api = async function(path, opt){ __S.calls.push([path, opt && opt.body ? JSON.parse(opt.body) : null]); return {ok: true, job_id: 12}; };");
run(c, "loadTasks = async function(){};");
const footer = run(c, "jobDrawerParts(TASKS[0]).footer");
assert.ok(footer.indexOf('jobMagnetRetry(11)') >= 0, footer);
await run(c, "jobMagnetRetry(11)");
const call = c.__S.calls[0];
assert.ok(call, '应发起重试请求');
assert.strictEqual(call[0], '/api/xunlei/magnet');
assert.strictEqual(call[1].url, 'magnet:?xt=urn:btih:abc');
assert.strictEqual(call[1].name, 'Show');
assert.strictEqual(call[1].category, '欧美剧');
console.log('OK');
""")


# ---------------------------------------------------------------- H3
def test_magnet_stop_posts_stop_route():
    _node(r"""
const c = tasksCtx();
run(c, "TASKS = [{id: 5, kind: 'magnet_dl', status: 'running', message: 'm', ts: 0, target: 'Show', sid: 0, detail: {url: 'magnet:?xt=urn:btih:a', phase: 'qbt_download', progress: 42}}];");
run(c, "api = async function(path, opt){ __S.calls.push([path, opt && opt.body ? JSON.parse(opt.body) : null]); return {ok: true}; };");
run(c, "loadTasks = async function(){};");
const footer = run(c, "jobDrawerParts(TASKS[0]).footer");
assert.ok(footer.indexOf('jobMagnetStop(5)') >= 0, footer);
await run(c, "jobMagnetStop(5)");
const call = c.__S.calls[0];
assert.ok(call, '应发起停止请求');
assert.strictEqual(call[0], '/api/xunlei/stop');
assert.deepStrictEqual(J(call[1]), {job_id: 5});
assert.strictEqual(run(c, "TASKS[0].status"), 'stopping');
console.log('OK');
""")


# ---------------------------------------------------------------- H4
def test_settings_shows_only_qbt_local():
    s = _read("js/pages/settings.js")
    for key in ("QBT_LOCAL_ENABLED", "QBT_LOCAL_URL", "QBT_LOCAL_USER",
                "QBT_LOCAL_PASS", "QBT_LOCAL_SAVE_DIR", "QBT_LOCAL_DOWNLOAD_DIR",
                "QBT_LOCAL_TRANSFER_DIR", "QBT_LOCAL_TIMEOUT", "QBT_LOCAL_STALL",
                "QBT_LOCAL_POLL"):
        assert key in s, "设置页缺少 %s" % key
    for tok in ("XUNLEI_", "ARIA2_", "QBT_VPS_", "CD2_OFFLINE_", "迅雷回收站"):
        assert tok not in s, "设置页仍含 %s" % tok


# ---------------------------------------------------------------- H5
def test_search_copy_qbt_local():
    s = _read("js/pages/search.js")
    assert "本机 qBittorrent" in s
    assert "转移专用目录" in s
    assert "CD2" in s
    assert "下载(qB)" in s
    for tok in ("aria2", "VPS aria2-pro", "CD2 离线", "迅雷云盘"):
        assert tok not in s, "搜索页仍含 %s" % tok


# ---------------------------------------------------------------- H6
def test_index_copy_qbt_local():
    s = _read("index.html")
    assert "本机 qBittorrent" in s
    assert "CD2" in s
    for tok in ("aria2", "VPS", "迅雷云盘"):
        assert tok not in s, "首页仍含 %s" % tok


# ---------------------------------------------------------------- H7
def test_subs_has_no_magnet_fallback_copy():
    s = _read("js/pages/subs.js")
    assert "来源：教父磁力（本机 qBittorrent → 转移目录 → CD2 → 123）" not in s
    assert "磁力候选" not in s
    assert "VPS aria2-pro" not in s


# ---------------------------------------------------------------- H8
def test_magnet_task_visual():
    _node(r"""
const c = tasksCtx();
const v = J(run(c, "taskVisual({id: 1, kind: 'magnet', status: 'running', message: '', ts: 0, target: '/t/x', sid: 0, detail: {url: 'magnet:?xt=urn:btih:a', phase: 'qbt_download', progress: 42, file_count: 3, target: '/t/x'}})"));
assert.ok(v.note.indexOf('magnet:?xt=urn:btih:a') >= 0, v.note);
assert.ok(v.note.indexOf('/t/x') >= 0, v.note);
const labels = v.metrics.map(x => x.label);
assert.ok(labels.indexOf('阶段') >= 0, labels);
assert.ok(labels.indexOf('进度') >= 0, labels);
assert.ok(labels.indexOf('文件数') >= 0, labels);
console.log('OK');
""")

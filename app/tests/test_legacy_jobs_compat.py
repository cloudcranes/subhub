# -*- coding: utf-8 -*-
"""G 组：历史任务兼容 —— 已删除 kind/status 的兜底显示，页面不报错。

对应规格第 7 节 G1–G6。前端逻辑用 node vm 载入 api.js + tasks.js 实测。
"""
import os
import shutil
import subprocess
import tempfile

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ST = os.path.join(_ROOT, "static")
_JS = os.path.join(_ST, "js", "pages")

_PRELUDE = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const [stDir, pagesDir] = process.argv.slice(2);
function mkctx() {
  const S = { q: () => null, views: [], calls: [] };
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
    fd, path = tempfile.mkstemp(suffix=".js", prefix="subhub_legacy_")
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


# ---------------------------------------------------------------- G1
def test_task_kind_meta_fallback():
    _node(r"""
const c = tasksCtx();
const meta = run(c, 'TASK_KIND_META');
assert.ok(!Object.prototype.hasOwnProperty.call(meta, 'xunlei_dl'), 'xunlei_dl 元信息仍存在');
assert.ok(!Object.prototype.hasOwnProperty.call(meta, 'xunlei_trash_clean'));
const m1 = J(run(c, "taskKindMeta('xunlei_dl')"));
const m2 = J(run(c, "taskKindMeta('unknown_kind')"));
for (const m of [m1, m2]) {
  assert.strictEqual(m.label, '其他任务');
  assert.strictEqual(m.icon, '•');
  assert.strictEqual(m.color, '#93a1b6');
}
console.log('OK');
""")


# ---------------------------------------------------------------- G2
def test_task_status_key_fallback():
    _node(r"""
const c = tasksCtx();
assert.strictEqual(run(c, "taskStatusKey('legacy_status')"), 'other');
assert.strictEqual(run(c, "taskStatusKey('orphaned')"), 'other');
const lbl = run(c, "statusLabel('legacy_status')");
assert.ok(lbl === 'legacy_status' || lbl === '未知', lbl);
const lbl2 = run(c, "statusLabel('orphaned')");
assert.ok(lbl2 === 'orphaned' || lbl2 === '未知', lbl2);
console.log('OK');
""")


# ---------------------------------------------------------------- G3
def test_legacy_job_drawer_no_throw():
    _node(r"""
const c = tasksCtx();
const parts = run(c, "jobDrawerParts({id: 3, kind: 'xunlei_magnet', status: 'running', message: '', ts: '2026-01-01 00:00:00', target: 't', sid: 0, detail: {url: 'magnet:?xt=urn:btih:a', phase: 'download', progress: 42}})");
const v = J(parts.v);
assert.strictEqual(v.kindLabel, '其他任务');
assert.ok(parts.body.indexOf('magnet:?xt=urn:btih:a') >= 0, '详情应渲染 URL');
assert.ok(parts.body.indexOf('download') >= 0, '详情应渲染阶段');
assert.ok(parts.body.indexOf('42') >= 0, '详情应渲染进度');
console.log('OK');
""")


# ---------------------------------------------------------------- G4
def test_legacy_jobs_render():
    _node(r"""
const c = tasksCtx();
const box = { innerHTML: '' };
c.__S.q = sel => (sel === '#joblist' ? box : null);
run(c, `TASKS = [
  {id: 1, kind: 'xunlei_dl', status: 'done', message: 'm', ts: 0, target: 'a', sid: 0},
  {id: 2, kind: 'xunlei_import', status: 'done', message: 'm', ts: 0, target: 'b', sid: 0},
  {id: 3, kind: 'xunlei_offline', status: 'done', message: 'm', ts: 0, target: 'c', sid: 0},
  {id: 4, kind: 'xunlei_trash_clean', status: 'done', message: 'm', ts: 0, target: 'd', sid: 0},
  {id: 5, kind: 'xunlei_magnet', status: 'done', message: 'm', ts: 0, target: 'e', sid: 0}
]; renderTasks();`);
const rows = (box.innerHTML.match(/class="jobrow/g) || []).length;
assert.strictEqual(rows, 5, '五条历史任务都应渲染');
assert.ok(box.innerHTML.indexOf('其他任务') >= 0, '未知 kind 应兜底为其他任务');
assert.strictEqual(run(c, 'TASKFILTER'), 'all');
console.log('OK');
""")


# ---------------------------------------------------------------- G5
def test_tasks_summary_unknown_values():
    from api.tasks import _summary
    jobs = [
        {"kind": "xunlei_dl", "status": "legacy_status", "detail": "{}"},
        {"kind": "unknown_kind", "status": "done", "detail": "{}"},
        {"kind": "magnet", "status": "running", "detail": "{}"},
    ]
    s = _summary(jobs)
    assert s["by_kind"].get("xunlei_dl") == 1
    assert s["by_kind"].get("unknown_kind") == 1
    assert s["total"] == 3
    assert s["done"] == 1 and s["running"] == 1


# ---------------------------------------------------------------- G6
def test_legacy_xunlei_job_has_no_removed_retry():
    _node(r"""
const c = tasksCtx();
const parts = run(c, "jobDrawerParts({id: 6, kind: 'xunlei_dl', status: 'fail', message: '失败', ts: 0, target: 'magnet:?xt=urn:btih:a', sid: 0, detail: {url: 'magnet:?xt=urn:btih:a'}})");
assert.ok(parts.footer.indexOf('jobXunleiRetry') < 0, parts.footer);
assert.ok(parts.footer.indexOf('jobMagnetRetry') < 0, parts.footer);
assert.ok(parts.footer.indexOf('/api/xunlei/') < 0, parts.footer);
assert.ok(parts.footer.indexOf('重试') < 0, parts.footer);
assert.ok(parts.footer.indexOf('回任务列表') >= 0, parts.footer);
console.log('OK');
""")

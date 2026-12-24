"""UI/UX 审查 P1 前端修复的回归：任务行可访问名称、任务筛选下推、订阅页增量刷新。

前端无构建/无框架，这里做两类检查：
  1. 源码静态断言（关键接线不被人改回去）；
  2. 用 node vm 载入 tasks.js / subs.js，对纯逻辑函数做真实调用断言（无 node 时跳过）。
"""
import json
import os
import shutil
import subprocess
import tempfile

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_JS = os.path.join(_ROOT, "static", "js", "pages")


def _read(name):
    with open(os.path.join(_JS, name), encoding="utf-8") as f:
        return f.read()


# ───────────────────────────── 静态断言 ─────────────────────────────
def test_tasks_row_accessible_name_has_target_status_error():
    s = _read("tasks.js")
    # 旧写法只念「查看任务详情 #id」，读屏听不到目标/状态/失败原因
    assert 'aria-label="查看任务详情 #' not in s
    assert 'aria-label="${esc(ariaTxt)}"' in s
    assert "' · ' + statusLabel(j.status)" in s
    assert "' · 失败：' + clip(v.error, 60)" in s
    assert "' · 命名待修复 '" in s
    assert "' · 待复核'" in s


def test_tasks_filter_is_pushed_to_server():
    s = _read("tasks.js")
    assert "function taskListUrl()" in s
    assert "api(taskListUrl(), {signal: TASK_CTRL.signal" in s      # 首屏
    assert "let url = taskListUrl();" in s                           # 加载更多
    assert "TASK_COUNTS = (r && r.counts) || null;" in s
    # 筛选切换不再只做本地过滤
    fn = s.split("function setTaskFilter(", 1)[1].split("\n}", 1)[0]
    assert "loadTasks();" in fn
    # 缓存只存「全部」首屏，避免带筛选的子集污染缓存
    assert "if (TASKFILTER === 'all') Cache.set('tasks', fresh);" in s


def test_subs_meta_chunks_patch_instead_of_full_rerender():
    s = _read("subs.js")
    assert "const SUB_META_CHUNK = 100;" in s
    assert "const CHUNK = 8;" not in s and "const CHUNK = 16;" not in s
    assert "function patchSubCards(ids)" in s
    # meta 分块与重拉都走增量替换，不再每块 renderSubs()
    assert s.count("patchSubCards(m.ids);") == 2
    assert "patchSubCards(Object.keys(byId));" in s
    assert "_applyMetaChunk(full)) _computingOffsets.push(off);" not in s
    # 整表渲染记录容器 / 可见序列 / 卡片 HTML；骨架屏、错误态与表格视图作废记录
    assert "SUB_DOM_SIG = subDomSig(list);" in s
    assert s.count("subInvalidatePaint();") == 3


@pytest.mark.parametrize("name", ["subs.js", "tasks.js"])
def test_node_check(name):
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过 node --check")
    r = subprocess.run([node, "--check", os.path.join(_JS, name)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ───────────────────────────── node vm 逻辑断言 ─────────────────────────────
_HARNESS = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const [tasksPath, subsPath] = process.argv.slice(2);
const noop = () => {};
function mkctx() {
  const cls = { toggle: noop, add: noop, remove: noop, contains: () => false };
  const el = { addEventListener: noop, querySelector: () => null, querySelectorAll: () => [],
               classList: cls, style: {}, setAttribute: noop, removeAttribute: noop,
               getAttribute: () => null, insertAdjacentHTML: noop, dataset: {} };
  return vm.createContext({
    document: { addEventListener: noop, querySelector: () => null, querySelectorAll: () => [],
                createElement: () => Object.assign({}, el), body: { classList: cls, style: {} } },
    localStorage: { getItem: () => null, setItem: noop },
    window: {}, console, setTimeout: noop, clearTimeout: noop, requestAnimationFrame: () => 0,
    int: v => parseInt(v, 10) || 0, $: () => null, $$: () => []
  });
}
function load(path, extra) { const c = mkctx(); if (extra) Object.assign(c, extra); vm.runInContext(fs.readFileSync(path, 'utf8'), c, { filename: path }); return c; }
const run = (ctx, code) => vm.runInContext(code, ctx);
const eq = (a, b, msg) => assert.deepStrictEqual(JSON.parse(JSON.stringify(a === undefined ? null : a)),
                                               JSON.parse(JSON.stringify(b === undefined ? null : b)), msg);
const out = {};

/* 极简卡片容器：只实现 renderSubs / patchSubCards 用到的那几个 DOM 能力 */
function mkCards() {
  const parse = html => { const re = /<div class="subcard[^"]*" data-id="(\d+)"/g, out = []; let m;
    while ((m = re.exec(html))) out.push({ id: m[1], html: html.slice(m.index), replaced: 0,
      get outerHTML() { return this.html; }, set outerHTML(v) { this.html = v; this.replaced++; } });
    return out; };
  const box = { style: {}, items: [], html: '',
    classList: { toggle: () => {} },
    set innerHTML(v) { box.html = v; box.items = parse(v); },
    get innerHTML() { return box.html; },
    insertAdjacentHTML(pos, html) { box.items.push.apply(box.items, parse(html)); },
    querySelector(sel) {
      const m = /^\.subcard\[data-id="(\d+)"\]$/.exec(sel);
      return m ? (box.items.find(i => i.id === m[1]) || null) : null;
    } };
  return box;
}

/* ---- tasks.js ---- */
const t = load(tasksPath);
eq(run(t, "['queued','pending','running','stopping','fail','error','timeout','interrupted','done','ok','uptodate','partial','stopped','cancelled','skip','skipped','nosource','weird','','constructor','__proto__'].map(taskStatusKey)"),
   ['queued','queued','running','running','fail','fail','fail','fail','done','done','done','partial','stopped','stopped','skip','skip','skip','other','other','other','other'], 'status group map');
eq(run(t, "taskCountsSummary({by_status: {done: 40, ok: 5, fail: 3, error: 2, running: 1, stopping: 1, weird: 2}, review: 5})"),
   {total: 54, running: 2, queued: 0, fail: 5, done: 45, pending: 2, skipped: 0, stopped: 0, partial: 0, review: 5}, 'counts -> chips');
eq(run(t, "taskCountsSummary(null)"), null, 'no counts -> null');
eq(run(t, "taskSummary([{status:'done',review:0},{status:'ok',review:1},{status:'weird',review:0},{status:'interrupted',review:0}])"),
   {total: 4, running: 0, queued: 0, fail: 1, done: 2, pending: 1, skipped: 0, stopped: 0, partial: 0, review: 1}, 'local summary parity');
eq(run(t, "TASKFILTER='all'; taskListUrl()"), '/api/tasks?limit=50&summary=0', 'url all');
eq(run(t, "TASKFILTER='fail'; taskListUrl()"), '/api/tasks?limit=50&summary=0&status=fail,error,timeout,interrupted', 'url fail');
eq(run(t, "TASKFILTER='queued'; taskListUrl()"), '/api/tasks?limit=50&summary=0&status=queued,pending', 'url queued');
eq(run(t, "TASKFILTER='review'; taskListUrl()"), '/api/tasks?limit=50&summary=0&review=1', 'url review');
eq(run(t, "TASKFILTER='fail'; [{id:1,status:'fail',review:0},{id:2,status:'done',review:0}].filter(taskFilterMatch).map(function(j){return j.id;})"), [1], 'local filter fail');
eq(run(t, "TASKFILTER='review'; [{id:1,status:'done',review:1},{id:2,status:'done',review:0}].filter(taskFilterMatch).map(function(j){return j.id;})"), [1], 'local filter review');
out.tasks = 'ok';

/* ---- subs.js ---- */
const s = load(subsPath);
eq(run(s, "SUB_META_CHUNK"), 100, 'meta chunk size');
eq(run(s, "(function(){ var list=[{id:1,category:'日番'},{id:2,category:'国漫'},{id:3,category:'日番'}];"
        + " var flat=subDomSig(list); SUBCATGROUP=true; var grouped=subDomSig(list); COLLAPSE.add('日番');"
        + " return {flat:flat, grouped:grouped, collapsed:subDomSig(list)}; })()"),
   {flat: '1,2,3', grouped: '2,1,3', collapsed: '2'}, 'dom signature');
eq(run(s, "(function(){ SUBS=[{id:1,name:'a',_metaPending:true},{id:2,name:'b',_metaPending:true},{id:3,name:'c',_metaPending:true}];"
        + " var r=_applyMetaChunk([{id:1,completion:{expected:10,existing:10,missing:0}},{id:2,computing:true}]);"
        + " return {ids:r.ids, computing:r.computing, s1:SUBS[0].completion.expected, p1:SUBS[0]._metaPending,"
        + " c2:SUBS[1].computing, p2:SUBS[1]._metaPending, untouched:!!(SUBS[2]._metaPending && !SUBS[2].completion)}; })()"),
   {ids: ['1', '2'], computing: true, s1: 10, p1: false, c2: true, p2: false, untouched: true}, 'apply meta chunk');
// 页面未挂载（$ 返回 null）时 patch 回退整表渲染且不抛错
eq(run(s, "typeof patchSubCards(['1'])"), 'undefined', 'patch without DOM is a no-op');

/* ---- subs.js：增量替换只动有变化的卡片 ---- */
const box = mkCards();
const d = load(subsPath, { __box: box, $: sel => (sel === '#subcards' ? box : null),
  esc: v => String(v), attr: v => String(v), attrJS: v => String(v), clip: (v, n) => String(v).slice(0, n),
  normStatus: v => String(v == null ? '' : v).trim(), fmtTime: v => String(v || ''), ago: v => String(v || '') });
const SEED = "SUBS=[1,2,3].map(function(i){return {id:i,name:'S'+i,category:(i===2?'国漫':'日番'),enabled:1,last_status:'done',_metaPending:true};});"
           + "SUBARCH=[];SUBFILTER='all';SUBVIEW='card';SUBCATGROUP=false;SUBSORT='default';COLLAPSE.clear();";
eq(run(d, "(function(){" + SEED + " renderSubs(); var items=__box.items, before=items.map(function(i){return i.html;});"
        + " var r=_applyMetaChunk([{id:2,completion:{expected:10,existing:10,missing:0,complete:true}}]); patchSubCards(r.ids);"
        + " var a=__box.items;"
        + " return {n:a.length, sameObjects:a[0]===items[0]&&a[1]===items[1]&&a[2]===items[2],"
        + " replaced:a.map(function(i){return i.replaced;}), changed:a[1].html!==before[1],"
        + " othersSame:a[0].html===before[0]&&a[2].html===before[2], sig:SUB_DOM_SIG, painting:SUB_PAINTING}; })()"),
   {n: 3, sameObjects: true, replaced: [0, 1, 0], changed: true, othersSame: true, sig: '1,2,3', painting: false},
   'patch replaces only the changed card');
eq(run(d, "(function(){ var c={expected:5,existing:5,missing:0,complete:true};"
        + " patchSubCards(_applyMetaChunk([{id:1,completion:c}]).ids);"      // 内容变了 → 替换
        + " patchSubCards(_applyMetaChunk([{id:1,completion:c}]).ids);"      // 内容没变 → 不动 DOM
        + " return __box.items.map(function(i){return i.replaced;}); })()"),
   [1, 1, 0], 'unchanged card is not touched');
eq(run(d, "(function(){ SUBCATGROUP=true; patchSubCards(['1']);"           // 可见顺序变了 → 回退整表
        + " return {ids:__box.items.map(function(i){return i.id;}), sig:SUB_DOM_SIG}; })()"),
   {ids: ['2', '1', '3'], sig: '2,1,3'}, 'structural change falls back to full render');
eq(run(d, "(function(){ SUBCATGROUP=false; SUBS=[]; for (var i=1;i<=30;i++) SUBS.push({id:i,name:'S'+i,category:'日番',enabled:1,last_status:'done',_metaPending:true});"
        + " renderSubs(); var first=__box.items[0]; patchSubCards(['5']);"   // 分帧绘制未完成 → 回退整表
        + " return {n:__box.items.length, fresh:__box.items[0]!==first, painting:SUB_PAINTING}; })()"),
   {n: 24, fresh: true, painting: true}, 'no patch while the chunked paint is in flight');
out.subs = 'ok';
console.log(JSON.stringify(out));
"""


def test_frontend_pure_logic_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过前端逻辑断言")
    fd, path = tempfile.mkstemp(suffix=".js", prefix="subhub_ui_p1_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_HARNESS)
        r = subprocess.run([node, path, os.path.join(_JS, "tasks.js"), os.path.join(_JS, "subs.js")],
                           capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout.strip().splitlines()[-1]) == {"tasks": "ok", "subs": "ok"}
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

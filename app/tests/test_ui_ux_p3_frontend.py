"""UI/UX 审查 P3（报告 40–59 共 20 项）的回归。

  1. 源码静态断言：每项修复的关键接线不被改回去；
  2. node vm 载入页面脚本，对纯逻辑做真实调用断言（无 node 时跳过）。
"""
import json
import os
import shutil
import subprocess
import tempfile

import pytest

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_ST = os.path.join(_ROOT, "static")
_JS = os.path.join(_ST, "js", "pages")


def _read(rel):
    with open(os.path.join(_ROOT, rel), encoding="utf-8") as f:
        return f.read()


# ───────────────────────────── 静态断言 ─────────────────────────────
# (报告编号, 文件, 必须存在的片段)
_WIRING = [
    # 40 任务类型图标不再用 emoji（无 emoji 字体的系统会显示豆腐块）
    ("#40", "static/js/pages/tasks.js", "magnet:       { label: '磁力补集', icon: '⇊'"),
    ("#40", "static/js/pages/tasks.js", "cloud_delete: { label: '云删除',   icon: '⌦'"),
    ("#40", "static/js/pages/tasks.js", "category_paths:{ label: '分类路径', icon: '▤'"),
    # 41 同一状态同色
    ("#41", "static/css/app.css", ".mstat.ok .mlabel{color:var(--ok)}"),
    ("#41", "static/css/app.css", ".notif-item.warn .ni-dot{background:var(--warn)}"),
    ("#41", "static/css/app.css", ".mtag.movie{background:rgba(244,199,104,.16);color:var(--warn)"),
    # 42 库整理 KPI 标签在上、主列加粗
    ("#42", "static/js/pages/organize.js",
     '<div class="kpi"><div class="kl">${esc(k)}</div><div class="kv">${Number(v)}</div></div>'),
    ("#42", "static/css/app.css", ".strong{font-weight:700}"),
    # 43 最近运行用中文徽标
    ("#43", "static/js/pages/subs_form.js", "`<div class=\"detail-job\"><span class=\"jt\">${esc(fmtTime(j.ts) || '')}"
     "</span><span>${badge(j.status)}"),
    # 44 详情轮询只替换本行
    ("#44", "static/js/pages/tasks.js", "function jobRowHTML(j)"),
    ("#44", "static/js/pages/tasks.js", "function taskPatchRow(id)"),
    ("#44", "static/js/pages/tasks.js", "if (el.outerHTML !== html) el.outerHTML = html;"),
    ("#44", "static/js/pages/tasks.js", "renderTaskStats(taskStatsNow()); taskPatchRow(id);"),
    # 45 任务行 / 订阅卡焦点环
    ("#45", "static/css/app.css", ".jobs-table .job-row:focus-visible,.jobrow:focus-visible"),
    ("#45", "static/css/app.css", ".mpcard:focus-visible{outline:2px solid var(--gold)"),
    # 46 必填校验绑定字段
    ("#46", "static/js/pages/subs_form.js", "function _subValidateRequired()"),
    ("#46", "static/js/pages/subs_form.js", 'aria-describedby="pnErr"'),
    ("#46", "static/js/pages/subs_form.js", 'aria-describedby="pkErr"'),
    ("#46", "static/js/pages/subs_form.js", "el.setAttribute('aria-invalid', 'true')"),
    ("#46", "static/css/app.css", ".field-err{color:var(--err)"),
    # 47 移动端菜单 aria-expanded 跟 .sidebar.open
    ("#47", "static/js/boot.js", "mt.setAttribute('aria-label', open ? '关闭菜单' : '打开菜单');"),
    ("#47", "static/js/boot.js", "if (isMobileNav()) { sb.classList.toggle('open'); syncSideToggle(); }"),
    # 48 表格行保留 row 语义
    ("#48", "static/js/api.js", 'title="按 Enter 查看任务详情"'),
    # 49 去订阅直达具体订阅
    ("#49", "static/js/pages/tasks.js", "whenPageReady('subs',function(){detailSub(${sid});})"),
    # 50 后退关抽屉
    ("#50", "static/js/boot.js", "if (typeof closeDrawer === 'function' && $('#drawerMask'))"),
    # 51 桌面 aria-current + 导航后焦点到标题
    ("#51", "static/js/boot.js", "x.setAttribute('aria-current', on ? 'page' : 'false');"),
    ("#51", "static/js/boot.js", "title.focus({preventScroll: true})"),
    ("#51", "static/index.html", 'id="pagetitle" tabindex="-1"'),
    # 52 非订阅页不遍历卡片
    ("#52", "static/js/pages/subs_ops.js",
     "if (typeof _currentPage !== 'undefined' && _currentPage !== 'subs') return;"),
    # 53 缓存写入移到空闲回调
    ("#53", "static/js/pages/subs.js", "function _persistSubsCache()"),
    ("#53", "static/js/pages/subs.js", "requestIdleCallback(go, {timeout: 1500})"),
    # 54 任务页加载态 / 静默失败提示
    ("#54", "static/js/pages/tasks.js", "function taskNote(t)"),
    ("#54", "static/js/pages/tasks.js", "stateView('#joblist', {loading: true, text: '正在加载任务…'})"),
    ("#54", "static/js/pages/tasks.js", "taskNote('刷新失败，显示上次数据：' + e.message)"),
    ("#54", "static/index.html", 'id="tasknote"'),
    # 55 运行中禁用执行 + 英文原因中文化
    ("#55", "static/js/pages/subs.js", "const _runNow = !!(pg && pg.running)"),
    ("#55", "static/js/pages/subs_plan.js", "'该订阅已在运行，请等本次结束'"),
    # 56–59 浅色主题与视觉
    ("#56", "static/css/app.css",
     "html.light button.ghost.on,html.light .vwbtn.on{background:rgba(141,81,249,.18)"),
    ("#57", "static/css/app.css",
     "html.light .mpcard .mpbar,html.light .bar-track,html.light .jobrow .jp-bar,html.light .mpbar"
     "{background:rgba(16,28,45,.12)}"),
    ("#58", "static/css/app.css", ".mpbar{height:6px;border-radius:99px;background:rgba(255,255,255,.1)"),
    ("#58", "static/css/app.css", ".mpbar>i{display:block;height:100%"),
    ("#59", "static/css/app.css", "input::placeholder{color:#7d8ea6}"),
]

# (报告编号, 文件, 必须不存在的片段)
_ABSENT = [
    ("#40", "static/js/pages/tasks.js", "icon: '🧲'"),
    ("#40", "static/js/pages/tasks.js", "icon: '🧹'"),
    ("#40", "static/js/pages/tasks.js", "icon: '🗑'"),
    ("#40", "static/js/pages/tasks.js", "icon: '📁'"),
    ("#41", "static/css/app.css", ".notif-item.warn .ni-dot{background:#8d51f9}"),
    ("#48", "static/js/api.js", 'class="job-row" tabindex="0" role="button"'),
    ("#59", "static/css/app.css", "input::placeholder{color:#53637a}"),
]


@pytest.mark.parametrize("item", _WIRING, ids=lambda x: "%s-%s" % (x[0], os.path.basename(x[1])))
def test_p3_wiring_present(item):
    _no, rel, needle = item
    assert needle in _read(rel), "%s 缺少：%s" % (rel, needle)


@pytest.mark.parametrize("item", _ABSENT, ids=lambda x: "%s-%s" % (x[0], os.path.basename(x[1])))
def test_p3_old_code_gone(item):
    _no, rel, needle = item
    assert needle not in _read(rel), "%s 仍含旧写法：%s" % (rel, needle)


@pytest.mark.parametrize("name", ["boot.js", "ui.js", "api.js", "pages/subs.js", "pages/subs_ops.js",
                                  "pages/subs_plan.js", "pages/subs_form.js", "pages/tasks.js",
                                  "pages/organize.js"])
def test_node_check(name):
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过 node --check")
    r = subprocess.run([node, "--check", os.path.join(_ST, "js", name)], capture_output=True, text=True)
    assert r.returncode == 0, r.stderr


# ───────────────────────────── node vm 逻辑断言 ─────────────────────────────
_HARNESS = r"""
const fs = require('fs'), vm = require('vm'), assert = require('assert');
const [st, js] = process.argv.slice(2);
const noop = () => {};
function mkctx() {
  const S = { now: 1000000, handlers: {}, timers: [], toasts: [], views: [], pages: [], qsa: 0 };
  const cls = { toggle: noop, add: noop, remove: noop, contains: () => false };
  const el = () => ({ addEventListener: noop, querySelector: () => null, querySelectorAll: () => [],
               classList: cls, style: {}, setAttribute: noop, removeAttribute: noop,
               getAttribute: () => null, insertAdjacentHTML: noop, dataset: {}, focus: noop,
               contains: () => false, hidden: false, textContent: '', innerHTML: '' });
  return vm.createContext({
    document: { addEventListener: (t, f) => { S.handlers[t] = f; },
                querySelector: () => null,
                querySelectorAll: () => { S.qsa++; return []; },
                createElement: () => el(), getElementById: () => null,
                documentElement: { classList: cls, style: { setProperty: noop } },
                body: { classList: cls, style: {}, contains: () => true } },
    localStorage: { getItem: () => null, setItem: noop, removeItem: noop, length: 0, key: () => null },
    window: { matchMedia: () => ({ matches: false }), addEventListener: noop, scrollTo: noop },
    location: { hash: '', pathname: '/' }, console,
    PAGETITLE: {}, PAGESUB: {}, LOADERS: {},
    fetch: async () => ({ ok: false, status: 0, text: async () => '', json: async () => ({}) }),
    Date: { now: () => S.now },
    setTimeout: (fn, ms) => { S.timers.push({ fn, at: S.now + (ms || 0) }); return S.timers.length; },
    clearTimeout: id => { if (id) S.timers[id - 1] = null; },
    setInterval: noop, clearInterval: noop, requestAnimationFrame: () => 0,
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    int: v => parseInt(v, 10) || 0, $: () => null, $$: () => [],
    esc: v => String(v == null ? '' : v), attr: v => String(v == null ? '' : v),
    attrJS: v => String(v == null ? '' : v),
    clip: (v, n) => String(v == null ? '' : v).slice(0, n),
    fmtTime: s => String(s == null ? '' : s), fmtSize: n => String(n == null ? 0 : n),
    ago: () => '—', normStatus: s => String(s == null ? '' : s),
    statusLabel: s => String(s == null ? '' : s), statusClass: () => '',
    badge: s => '<span class="badge">' + String(s == null ? '' : s) + '</span>',
    toast: (m, k) => { S.toasts.push([String(m), k || '']); },
    stateView: (node, o) => { S.views.push(o || {}); },
    __S: S,
  });
}
function load(ctx, path) { vm.runInContext(fs.readFileSync(path, 'utf8'), ctx, { filename: path }); return ctx; }
const run = (ctx, code) => vm.runInContext(code, ctx);
const SUBS_FILES = ['subs.js', 'subs_ops.js', 'subs_plan.js', 'subs_form.js'];
function loadSubs(ctx) { SUBS_FILES.forEach(f => load(ctx, js + '/' + f)); return ctx; }
const J = x => JSON.parse(JSON.stringify(x));
const out = {};

(async () => {
  /* ---- tasks.js #40：任务类型图标全部是普通字符，不含 emoji ---- */
  const t = mkctx(); load(t, js + '/tasks.js');
  const icons = run(t, "Object.keys(TASK_KIND_META).map(function(k){return TASK_KIND_META[k].icon;})");
  assert.ok(icons.every(i => !/[\u{1F000}-\u{1FAFF}]/u.test(i)), '仍有彩色 emoji：' + icons.join(''));
  assert.ok(['🧲', '🧹', '🗑', '📁'].every(e => icons.indexOf(e) < 0));
  assert.deepStrictEqual(J(run(t, "[TASK_KIND_META.magnet.icon, TASK_KIND_META.cloud_delete.icon,"
                                 + " TASK_KIND_META.category_paths.icon]")), ['⇊', '⌦', '▤']);
  out.icons = 'ok';

  /* ---- tasks.js #44：详情轮询只替换本行；行不满足筛选时退回整表 ---- */
  const p = mkctx(); load(p, js + '/tasks.js');
  const PS = p.__S;
  run(p, "renderTasks = function () { __S.rows = (__S.rows || 0) + 1; };"
       + "renderTaskStats = function () {}; taskFilterMatch = function () { return true; };"
       + "TASKS = [{id: 7, kind: 'pan_run', status: 'running', message: 'm', ts: 0, target: 't', sid: 0, review: 0}];");
  const rowEl = { outerHTML: '<div class="jobrow" data-job-id="7">old</div>' };
  p.document.querySelector = sel => (sel === '.jobrow[data-job-id="7"]' ? rowEl : null);
  run(p, "taskPatchRow(7)");
  assert.ok(rowEl.outerHTML.indexOf('data-job-id="7"') >= 0 && rowEl.outerHTML !== '<div class="jobrow" data-job-id="7">old</div>');
  assert.strictEqual(PS.rows || 0, 0, '命中本行时不整表重绘');
  run(p, "taskFilterMatch = function () { return false; }; taskPatchRow(7)");
  assert.strictEqual(PS.rows, 1, '行不满足筛选时退回整表');
  out.patchRow = 'ok';

  /* ---- tasks.js #49：pan_run 的「去订阅」带 sid 直达详情 ---- */
  const parts = run(p, "jobDrawerParts({id: 7, kind: 'pan_run', status: 'done', message: '', ts: 0,"
                      + " target: 't', sid: 42, review: 0}).footer");
  assert.ok(parts.indexOf("detailSub(42)") >= 0, parts);
  out.goSub = 'ok';

  /* ---- tasks.js #54：静默失败只在页面内提示；首次加载给加载态 ---- */
  const n = mkctx(); load(n, js + '/tasks.js');
  n.Cache = { get: () => null, set: noop };
  const note = { textContent: '', hidden: true };
  n.$ = sel => (sel === '#tasknote' ? note : null);
  run(n, "renderTaskStats = function () {}; renderTasks = function () {};"
       + "TASKS = [{id: 1, kind: 'pan_run', status: 'done', message: '', ts: 0, target: 't', sid: 0, review: 0}];");
  n.api = async () => { throw new Error('net down'); };
  await run(n, "loadTasks(true)");
  assert.strictEqual(note.hidden, false, '静默刷新失败应在页面内提示');
  assert.strictEqual(note.textContent, '刷新失败，显示上次数据：net down');
  const n2 = mkctx(); load(n2, js + '/tasks.js');
  n2.Cache = { get: () => null, set: noop };
  n2.api = async () => { throw new Error('boom'); };
  await run(n2, "loadTasks()");
  const views = J(n2.__S.views);
  assert.ok(views.some(v => v.loading === true && /正在加载任务/.test(v.text || '')),
            '首次加载应先给加载态：' + JSON.stringify(views));
  assert.ok(n2.__S.toasts.length >= 1, '非静默失败仍弹 toast');
  out.note = 'ok';

  /* ---- subs.js #46：必填校验定位到字段 ---- */
  const s = loadSubs(mkctx());
  const fld = (name, v) => ({ value: v, attrs: {},
    setAttribute(k, x) { this.attrs[k] = x; }, removeAttribute(k) { delete this.attrs[k]; },
    focus() { fields.focused = name; } });
  const fields = {
    '#pn': fld('pn', ''), '#pk': fld('pk', ''), '#pc': fld('pc', ''),
    '#pnErr': { textContent: '', hidden: true },
    '#pkErr': { textContent: '', hidden: true },
    '#pcErr': { textContent: '', hidden: true },
  };
  s.$ = sel => fields[sel] || null;
  assert.strictEqual(run(s, "_subValidateRequired()"), false);
  assert.strictEqual(fields.focused, 'pn');
  assert.strictEqual(fields['#pn'].attrs['aria-invalid'], 'true');
  assert.strictEqual(fields['#pnErr'].hidden, false);
  assert.strictEqual(fields['#pnErr'].textContent, '请填写名称');
  fields['#pn'].value = '名称'; run(s, "_subFieldError('pn','')");
  assert.strictEqual(fields['#pnErr'].hidden, true);
  assert.strictEqual(fields['#pn'].attrs['aria-invalid'], undefined);
  fields['#pk'].value = 'kw'; fields['#pc'].value = '日番';
  assert.strictEqual(run(s, "_subValidateRequired()"), true);
  out.require = 'ok';

  /* ---- subs.js #52：非订阅页不遍历卡片 ---- */
  const g = loadSubs(mkctx());
  const GS = g.__S;
  run(g, "renderSubs = function () { __S.rendered = (__S.rendered || 0) + 1; }; _currentPage = 'dash';");
  const q0 = GS.qsa;
  run(g, "_applyProg({1: {running: true}}, true)");
  assert.strictEqual(GS.qsa, q0, '非订阅页不得遍历卡片节点');
  assert.strictEqual(GS.rendered || 0, 0);
  run(g, "_currentPage = 'subs'; _applyProg({1: {running: true}, 2: {running: true}}, true)");
  assert.strictEqual(GS.rendered, 1);
  out.pageGuard = 'ok';

  /* ---- subs.js #53：缓存写入走空闲回调 ---- */
  const c = loadSubs(mkctx());
  let idle = 0; c.requestIdleCallback = fn => { idle++; fn(); };
  let writes = 0; c.Cache = { set: () => { writes++; }, get: () => null };
  run(c, "SUBS = [{id: 1}]; SUBARCH = []; _persistSubsCache();");
  assert.strictEqual(idle, 1); assert.strictEqual(writes, 2);
  out.cache = 'ok';

  /* ---- subs.js #55：卡片运行中禁用执行；英文原因中文化 ---- */
  const card = run(s, "subCardHTML({id: 1, name: 'X', enabled: 1, archived: 0, last_status: 'running',"
                    + " completion: {expected: 12, existing: 3, missing: 9}}).indexOf('运行中…') >= 0");
  assert.strictEqual(card, true);
  const card2 = run(s, "subCardHTML({id: 2, name: 'Y', enabled: 1, archived: 0, last_status: '',"
                     + " completion: {expected: 12, existing: 3, missing: 9}}).indexOf('运行中…') >= 0");
  assert.strictEqual(card2, false);
  out.running = 'ok';

  /* ---- boot.js #47 / #50 / #51：移动端菜单语义、后退关抽屉、导航焦点 ---- */
  const b = mkctx();
  const appEl = { classList: { contains: () => false, add: noop, remove: noop, toggle: noop } };
  const sbEl = { classList: { contains: c => c === 'open', add: noop, remove: noop, toggle: noop } };
  const mtEl = { attrs: {}, setAttribute(k, v) { this.attrs[k] = v; }, title: '', textContent: '' };
  b.document.querySelector = sel => (sel === '.app' ? appEl : (sel === '#sidebar' ? sbEl : (sel === '#menuToggle' ? mtEl : null)));
  b.window.matchMedia = () => ({ matches: true });
  load(b, st + '/js/boot.js');
  b.$ = sel => (sel === '#drawerMask' ? { classList: { contains: () => true } }
              : sel === '#sidebar' ? sbEl : sel === '#menuToggle' ? mtEl : null);
  run(b, "syncSideToggle()");
  assert.strictEqual(mtEl.attrs['aria-expanded'], 'true');
  assert.strictEqual(mtEl.attrs['aria-label'], '关闭菜单');
  let closed = 0;
  b.closeDrawer = () => { closed++; };
  assert.strictEqual(run(b, "_navFocus"), false, '首屏导航不抢焦点');
  assert.strictEqual(run(b, "_routed"), true);
  run(b, "showPage = function (t) { __S.pages.push(t); };");
  b.location.hash = '#/tasks';
  run(b, "routeFromHash()");
  assert.strictEqual(closed, 1, 'hash 变化应关闭抽屉');
  assert.deepStrictEqual(J(b.__S.pages), ['tasks']);
  assert.strictEqual(run(b, "_navFocus"), true, '用户导航后把焦点交给页面标题');
  out.boot = 'ok';

  /* ---- organize.js #42：KPI 标签在上、数值在下 ---- */
  const o = mkctx(); load(o, js + '/organize.js');
  const box = { innerHTML: '' };
  o.$ = sel => (sel === '#orgSummary' ? box : null);
  run(o, "ORG.audit = {summary: {total: 3}, generated_at: 'x'}; orgRenderSummary()");
  assert.ok(box.innerHTML.indexOf('<div class="kl">条目</div><div class="kv">3</div>') >= 0, box.innerHTML);
  out.kpi = 'ok';

  /* ---- api.js #48：任务表格行保留 row 语义 ---- */
  const a = mkctx(); load(a, st + '/js/api.js');
  const html = run(a, "jobsTable([{id: 9, ts: '2026-12-12 00:00:00', kind: 'pan_run', target: 't',"
                    + " status: 'done', message: 'ok'}])");
  assert.ok(html.indexOf('role="button"') < 0, '表格行不应再声明 role=button');
  assert.ok(html.indexOf('tabindex="0"') >= 0);
  out.table = 'ok';

  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def test_p3_frontend_logic_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过前端逻辑断言")
    fd, path = tempfile.mkstemp(suffix=".js", prefix="subhub_ui_p3_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_HARNESS)
        r = subprocess.run([node, path, _ST, _JS], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout.strip().splitlines()[-1]) == {
            "icons": "ok", "patchRow": "ok", "goSub": "ok", "note": "ok", "require": "ok",
            "pageGuard": "ok", "cache": "ok", "running": "ok", "boot": "ok", "kpi": "ok", "table": "ok"}
    finally:
        try:
            os.remove(path)
        except OSError:
            pass

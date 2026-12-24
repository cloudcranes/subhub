"""UI/UX 审查 P2（报告 36 项，#5 与 #12 同题）的回归。

  1. 源码静态断言：每项修复的关键接线不被改回去；
  2. node vm 载入页面脚本，对纯逻辑做真实调用断言（无 node 时跳过）；
  3. app.py 的 gzip / 缓存头（Windows 上 app.py 无法导入，跳过）。
"""
import gzip
import io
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
    # 订阅页
    ("#4", "static/js/pages/subs.js", "const cnt = {all: SUBS.length,"),
    ("#5", "static/js/pages/subs.js",
     "onkeydown=\"if(event.target===event.currentTarget&&(event.key==='Enter'||event.key===' '))"
     "{event.preventDefault();detailSub("),
    ("#7", "static/js/pages/subs.js",
     "if (SUBFILTER === 'archived') return int(x.archived) === 1 && subSearchHit(x);"),
    ("#7", "static/js/pages/subs.js", "function subVisibleList()"),
    ("#8", "static/js/pages/subs_form.js",
     "SUBS.find(s => int(s.id) === int(id)) || SUBARCH.find(s => int(s.id) === int(id)) || null;"),
    ("#9", "static/js/pages/subs_ops.js", "function subPruneSel()"),
    ("#9", "static/js/pages/subs.js", "async function syncMoviePilot(btn)"),
    ("#10", "static/js/pages/subs_ops.js",
     "_subSearchT = setTimeout(() => { subPruneSel(); renderSubs(); }, 200);"),
    ("#11", "static/js/pages/subs.js", '<button type="button" class="grp-card-head" aria-expanded="'),
    ("#11", "static/js/pages/subs.js", '<button type="button" class="grp-row-btn" aria-expanded="'),
    ("#13", "static/js/pages/subs.js", "aria-label=\"${esc('选择 ' + (x.name || '订阅'))}\""),
    ("#15", "static/js/pages/subs_plan.js",
     "role=\"img\" aria-label=\"${esc(e.label)} ${e.existing ? '已有' : '缺失'}\""),
    ("#21", "static/js/pages/subs.js", "'，缺 ' + missN + ' 集'"),
    ("#25", "static/js/pages/subs.js", "function subLeave()"),
    ("#29", "static/js/pages/subs_form.js",
     "const T = $('#drawerTitle'); if (T) T.textContent = '编辑转存设置 · ' + (x.name || '');"),
    ("#31", "static/js/pages/subs.js", "toast('刷新失败，当前显示缓存数据：' + e.message, 'warn');"),
    ("#34", "static/js/pages/subs_ops.js", "x.setAttribute('aria-pressed', on ? 'true' : 'false');"),
    ("#38", "static/js/pages/subs.js", '<span class="mtag off">已停用</span>'),
    # 资源 / 发现页
    ("#12", "static/js/pages/search.js",
     "onkeydown=\"if(event.target===event.currentTarget&&(event.key==='Enter'||event.key===' '))"
     "{event.preventDefault();openDiscDetail("),
    ("#30", "static/js/pages/search.js", "stateView(box, {loading: true, text: '正在搜索 123 分享…'});"),
    ("#30", "static/js/pages/search.js", 'onclick="tmdbSearch123(${i},this)"'),
    ("#34", "static/js/pages/search.js", "pressSync($$('#discTypes .chip'), btn);"),
    ("#34", "static/js/pages/search.js", "pressSync($$('#discTabs .chip'), btn);"),
    # 页面骨架
    ("#6", "static/index.html", 'onclick="loadDiscover()" aria-label="刷新榜单"'),
    ("#14", "static/index.html", 'id="cmdk" class="cmdk hidden" role="dialog" aria-modal="true"'),
    ("#14", "static/index.html", 'role="combobox"'),
    ("#22", "static/index.html", 'aria-controls="notifPanel"'),
    ("#33", "static/index.html", 'id="rpScan"'),
    ("#33", "static/index.html", 'id="rpPreview"'),
    ("#33", "static/index.html", 'id="rpApply"'),
    ("#33", "static/index.html", 'id="rpPurge"'),
    # 全局
    ("#14", "static/js/boot.js", "setAppInert(true);"),
    ("#14", "static/js/boot.js", "role=\"option\" id=\"cmdkOpt'"),
    ("#14", "static/js/boot.js", "aria-activedescendant"),
    ("#22", "static/js/boot.js", "function closeNotif(restore)"),
    ("#22", "static/js/boot.js", "<button type=\"button\" class=\"' + cls + '\" data-ni=\""),
    ("#25", "static/js/boot.js", "typeof subLeave === 'function'"),
    ("#29", "static/js/ui.js", 'aria-labelledby="drawerTitle"'),
    ("#34", "static/js/ui.js", "function pressSync(nodes, onEl)"),
    # 媒体库
    ("#34", "static/js/pages/media.js", "pressSync(_mm, _mm.find(x => x.dataset.mode === MEDIA_MODE));"),
    ("#36", "static/js/pages/media.js", "openFeiniuItem('${attrJS(x.guid)}','${attrJS(name)}')"),
    ("#36", "static/js/pages/media.js", "if (my !== FEINIU_DETAIL_REQ || !_alive()) return;"),
    # 任务页
    ("#23", "static/js/pages/tasks.js", "const TASK_RT_MIN_GAP = 5000;"),
    ("#23", "static/js/pages/tasks.js", "taskPatchProgress();"),
    ("#23", "static/js/pages/tasks.js", "let url = '/api/tasks?limit=' + TASK_PAGE_SIZE + '&summary=0';"),
    ("#31", "static/js/pages/tasks.js", "toast('刷新失败，当前显示缓存数据：' + e.message, 'warn');"),
    ("#34", "static/js/pages/tasks.js", "pressSync($$('#taskfilters .chip'), el);"),
    ("#35", "static/js/pages/tasks.js", "TASKS = fresh.concat(TASKS.filter(j => Number(j.id) < cut));"),
    # 库整理 / 本地清理 / 仪表盘
    ("#10", "static/js/pages/organize.js", "clearTimeout(_orgSearchT);"),
    ("#32", "static/js/pages/organize.js",
     "if (ORG.applying) { toast('整理任务 #' + ORG.applying + ' 仍在运行，请等它结束', 'warn'); return; }"),
    ("#32", "static/js/pages/organize.js", "${ORG.applying ? '执行中…' : '执行选中'}"),
    ("#33", "static/js/pages/reap.js", "function reapLock(kind)"),
    ("#33", "static/js/pages/reap.js", "const REAP_BTN_IDS = ['rpScan', 'rpPreview', 'rpApply', 'rpPurge'];"),
    ("#37", "static/js/pages/dash.js", "box.innerHTML = trendChart(tr, box.clientWidth);"),
    ("#37", "static/js/pages/dash.js", 'font-size="11"'),
    # 样式
    ("#13", "static/css/app.css", ".mpcard>.subsel input{display:block;position:absolute;width:1px"),
    ("#15", "static/css/app.css", ".ep-grid .ep.miss::before{content:'× '}"),
    ("#16", "static/css/app.css",
     "html.light .sub-toolbar .more-menu,html.light .toolbar .more-menu{background:var(--surface-elevated)"),
    ("#17", "static/css/app.css", "html.light .notice.warn{color:#92400e"),
    ("#18", "static/css/app.css", "box-shadow:0 0 0 2px var(--ring)"),
    ("#18", "static/css/tokens.css", "--ring:#a78bfa;"),
    ("#19", "static/css/app.css", ".sr-warn{color:#f5b544"),
    ("#20", "static/css/app.css", "@media (pointer:coarse),(max-width:760px)"),
    ("#22", "static/css/app.css", "button.notif-item{"),
    ("#27", "static/css/app.css", ".mpcard .mcardbar{flex-wrap:wrap"),
    ("#28", "static/css/app.css", ".mpcard .mname .mnametext{display:-webkit-box;-webkit-line-clamp:2"),
    ("#38", "static/css/app.css", ".mpcard.off,.mpcard.off:hover{opacity:1}"),
    ("#39", "static/css/tokens.css", "--ok:#15803d;"),
    # 后端
    ("#26", "app.py", "import gzip\n"),
    ("#26", "app.py", "def _gzip_cached(path, st, raw):"),
    ("#26", "app.py", "public, max-age=31536000, immutable"),
]

# (报告编号, 文件, 必须不存在的片段)
_ABSENT = [
    ("#4", "static/js/pages/subs.js", "all: SUBS.length + SUBARCH.length"),
    ("#19", "static/js/pages/search.js", 'style="opacity:.6"'),
    ("#19", "static/js/pages/search.js", "color:#f5b544"),
    ("#33", "static/js/pages/reap.js", "_reapScanBusy"),
    ("#37", "static/js/pages/dash.js", "const W = 300"),
]


@pytest.mark.parametrize("item", _WIRING, ids=lambda x: "%s-%s" % (x[0], os.path.basename(x[1])))
def test_p2_wiring_present(item):
    _no, rel, needle = item
    assert needle in _read(rel), "%s 缺少：%s" % (rel, needle)


@pytest.mark.parametrize("item", _ABSENT, ids=lambda x: "%s-%s" % (x[0], os.path.basename(x[1])))
def test_p2_old_code_gone(item):
    _no, rel, needle = item
    assert needle not in _read(rel), "%s 仍含旧写法：%s" % (rel, needle)


def test_index_initial_aria_pressed():
    """#34：各筛选 / 视图 / 模式按钮组在 HTML 里就带初始 aria-pressed。"""
    s = _read("static/index.html")
    assert s.count('aria-pressed="true"') >= 6
    assert s.count('aria-pressed="false"') >= 20
    # 「加载更多」仍走追加，刷新才回到第一页
    assert 'onclick="loadDiscover(true)">加载更多' in s


@pytest.mark.parametrize("name", ["boot.js", "ui.js", "pages/subs.js", "pages/subs_ops.js",
                                  "pages/subs_plan.js", "pages/subs_form.js", "pages/search.js", "pages/media.js",
                                  "pages/tasks.js", "pages/organize.js", "pages/reap.js", "pages/dash.js"])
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
  const S = { now: 1000000, handlers: {}, timers: [], toasts: [], views: [] };
  const cls = { toggle: noop, add: noop, remove: noop, contains: () => false };
  const el = { addEventListener: noop, querySelector: () => null, querySelectorAll: () => [],
               classList: cls, style: {}, setAttribute: noop, removeAttribute: noop,
               getAttribute: () => null, insertAdjacentHTML: noop, dataset: {}, focus: noop, contains: () => false };
  return vm.createContext({
    document: { addEventListener: (t, f) => { S.handlers[t] = f; }, querySelector: () => null, querySelectorAll: () => [],
                createElement: () => Object.assign({}, el), getElementById: () => null, body: { classList: cls, style: {} } },
    localStorage: { getItem: () => null, setItem: noop },
    window: {}, console,
    Date: { now: () => S.now },
    setTimeout: (fn, ms) => { S.timers.push({ fn, at: S.now + (ms || 0) }); return S.timers.length; },
    clearTimeout: id => { if (id) S.timers[id - 1] = null; },
    setInterval: noop, clearInterval: noop, requestAnimationFrame: () => 0,
    AbortController: class { constructor() { this.signal = {}; } abort() {} },
    int: v => parseInt(v, 10) || 0, $: () => null, $$: () => [],
    esc: v => String(v == null ? '' : v), attr: v => String(v == null ? '' : v),
    clip: (v, n) => String(v == null ? '' : v).slice(0, n),
    toast: (m, k) => { S.toasts.push([String(m), k || '']); },
    stateView: (node, o) => { S.views.push(o || {}); },
    __S: S,
  });
}
function load(ctx, path) { vm.runInContext(fs.readFileSync(path, 'utf8'), ctx, { filename: path }); return ctx; }
const run = (ctx, code) => vm.runInContext(code, ctx);
const SUBS_FILES = ['subs.js', 'subs_ops.js', 'subs_plan.js', 'subs_form.js'];
function loadSubs(ctx) { SUBS_FILES.forEach(f => load(ctx, js + '/' + f)); return ctx; }
const live = S => S.timers.filter(Boolean);
const last = a => a[a.length - 1];
const J = x => JSON.parse(JSON.stringify(x));   // vm 上下文里的对象原型不同，先转成宿主对象再比
const out = {};

(async () => {
  /* ---- tasks.js #23：运行态重载节流到 5s；只有进度变化时就地打补丁 ---- */
  const t = mkctx(); load(t, js + '/tasks.js');
  const TS = t.__S; TS.loads = []; TS.patches = 0;
  run(t, "_currentPage = 'tasks'; loadTasks = function (s) { __S.loads.push(s); }; taskPatchProgress = function () { __S.patches++; };");
  const ev = (c, j, p) => TS.handlers['subhub:runtime']({ detail: { counts: c, jobs_sig: j, progress_sig: p } });
  ev({ running: 1 }, 'a', 'p1');
  assert.deepStrictEqual(TS.loads, [true]); assert.strictEqual(TS.patches, 1);
  ev({ running: 2 }, 'b', 'p1');            // 5s 内：只排一次尾随刷新，不再立即重载
  ev({ running: 3 }, 'c', 'p1');
  assert.deepStrictEqual(TS.loads, [true]); assert.strictEqual(live(TS).length, 1);
  assert.strictEqual(live(TS)[0].at - TS.now, 5000);
  TS.now += 5000; { const tm = live(TS)[0]; tm.fn(); TS.timers[TS.timers.indexOf(tm)] = null; }   // 尾随刷新触发
  assert.deepStrictEqual(TS.loads, [true, true]);
  ev({ running: 3 }, 'c', 'p2');            // 只有进度变了：只打补丁
  ev({ running: 3 }, 'c', 'p2');
  assert.deepStrictEqual(TS.loads, [true, true]); assert.strictEqual(TS.patches, 2); assert.strictEqual(live(TS).length, 0);
  TS.now += 6000; ev({ running: 4 }, 'd', 'p2');
  assert.deepStrictEqual(TS.loads, [true, true, true]);
  run(t, "_currentPage = 'dash'"); ev({ running: 5 }, 'e', 'p3');
  assert.strictEqual(TS.loads.length, 3);
  out.throttle = 'ok';

  /* ---- tasks.js #35：静默刷新保留「加载更多」的旧页；#31：失败保留已渲染列表 ---- */
  const m = mkctx(); load(m, js + '/tasks.js');
  const MS = m.__S;
  m.Cache = { get: () => null, set: noop };
  run(m, "renderTaskStats = function () {}; renderTasks = function () {};");
  const rows = (from, n) => Array.from({ length: n }, (_, i) => ({ id: from - i, status: 'done', message: 'm', kind: 'pan_run', ts: 0, review: 0 }));
  m.api = async () => ({ jobs: rows(100, 50), counts: { by_status: { done: 50 }, review: 0 } });
  await run(m, "loadTasks()");
  run(m, "TASKS = TASKS.concat(" + JSON.stringify(rows(50, 50)) + "); TASK_CURSOR = 1; TASK_HAS_MORE = false;");
  m.api = async () => ({ jobs: rows(100, 50).map(j => j.id === 100 ? Object.assign({}, j, { status: 'fail' }) : j),
                         counts: { by_status: { done: 49, fail: 1 }, review: 0 } });
  await run(m, "loadTasks(true)");
  assert.deepStrictEqual(J(run(m, "({n: TASKS.length, first: TASKS[0].status, p50: TASKS[49].id, p51: TASKS[50].id,"
                               + " last: TASKS[99].id, cursor: TASK_CURSOR, more: TASK_HAS_MORE})")),
                         { n: 100, first: 'fail', p50: 51, p51: 50, last: 1, cursor: 1, more: true });
  await run(m, "loadTasks()");              // 用户主动刷新：整表换回第一页
  assert.deepStrictEqual(J(run(m, "({n: TASKS.length, cursor: TASK_CURSOR})")), { n: 50, cursor: 51 });
  m.api = async () => { throw new Error('net down'); };
  const v0 = MS.views.length;               // P3-54 起首次空表加载会先记一条加载态
  await run(m, "loadTasks()");              // 同一筛选刷新失败：保留列表，只提示
  assert.deepStrictEqual(last(MS.toasts), ['刷新失败，当前显示缓存数据：net down', 'warn']);
  assert.strictEqual(MS.views.length, v0);
  assert.strictEqual(run(m, "TASKS.length"), 50);
  run(m, "TASKFILTER = 'fail'");
  await run(m, "loadTasks()");              // 换筛选后失败：该筛选没有快照，显示错误面板
  assert.strictEqual(MS.views.length, v0 + 1);
  assert.deepStrictEqual(last(MS.toasts), ['任务加载失败：net down', 'err']);
  out.merge = 'ok';

  /* ---- reap.js #33：四个入口共用一把锁，持锁期间按钮置灰 ---- */
  const r = mkctx(); load(r, js + '/reap.js');
  const RS = r.__S, btns = {}, outEl = { textContent: '' };
  ['rpScan', 'rpPreview', 'rpApply', 'rpPurge'].forEach(id => { btns[id] = { disabled: false }; });
  r.document.getElementById = id => btns[id] || null;
  r.$ = sel => (sel === '#reapout' ? outEl : null);
  let calls = 0, release = null;
  r.api = () => { calls++; return new Promise(res => { release = res; }); };
  const p = run(r, "reapScan()");
  await new Promise(z => setImmediate(z));
  assert.strictEqual(calls, 1);
  assert.ok(Object.keys(btns).every(id => btns[id].disabled), '持锁期间四个按钮置灰');
  await run(r, "reapPreview()");
  assert.strictEqual(calls, 1);
  assert.deepStrictEqual(last(RS.toasts), ['「扫描」进行中，请等它结束', 'warn']);
  release({ ok: false, error: 'boom' });
  await p;
  assert.ok(Object.keys(btns).every(id => !btns[id].disabled), '结束后恢复可点');
  assert.strictEqual(outEl.textContent, '[扫描] 出错：boom');   // 结果区带入口名，归属可辨
  out.reap = 'ok';

  /* ---- organize.js #10：搜索防抖 ---- */
  const o = mkctx(); load(o, js + '/organize.js');
  const OS = o.__S; OS.rows = 0;
  run(o, "orgRenderRows = function () { __S.rows++; };");
  run(o, "orgSearch('a'); orgSearch('ab'); orgSearch('abc');");
  assert.strictEqual(OS.rows, 0); assert.strictEqual(live(OS).length, 1);
  assert.strictEqual(live(OS)[0].at - OS.now, 200);
  live(OS)[0].fn();
  assert.strictEqual(OS.rows, 1); assert.strictEqual(run(o, "ORG.q"), 'abc');
  out.org = 'ok';

  /* ---- dash.js #37：趋势图按容器宽度绘制，标签 11px ---- */
  const d = mkctx(); load(d, js + '/dash.js');
  const svg = run(d, "trendChart([{label:'2026-12-06',moved:3,fail:1},{label:'2026-12-07',moved:5,fail:0}], 1200)");
  assert.ok(svg.includes('viewBox="0 0 1200 80"'), svg.slice(0, 80));
  assert.ok(svg.includes('font-size="11"'));
  const svg2 = run(d, "trendChart([{label:'2026-12-06',moved:3,fail:0}], 0)");
  assert.ok(svg2.includes('viewBox="0 0 300 80"'));
  out.dash = 'ok';

  /* ---- ui.js #34：pressSync 同步 .on 与 aria-pressed ---- */
  const u = mkctx(); load(u, st + '/js/ui.js');
  const mk = () => { const o = { cls: {}, setAttribute(k, v) { o[k] = v; } }; o.classList = { toggle(c, v) { o.cls[c] = v; } }; return o; };
  const A1 = mk(), B1 = mk();
  u.__nodes = [A1, B1];
  run(u, "pressSync(__nodes, __nodes[1])");
  assert.deepStrictEqual([A1['aria-pressed'], B1['aria-pressed'], A1.cls.on, B1.cls.on], ['false', 'true', false, true]);
  out.press = 'ok';

  /* ---- subs.js #7 / #9：归档视图吃搜索词；筛选切换裁剪选择集 ---- */
  const s = loadSubs(mkctx());
  const SEED = "SUBS=[{id:1,name:'Alpha',category:'日番',enabled:1},{id:2,name:'Beta',category:'日番',enabled:1}];"
    + "SUBARCH=[{id:3,name:'Gamma',archived:1,enabled:0},{id:4,name:'Delta',archived:1,enabled:0}];";
  assert.deepStrictEqual(J(run(s, "(function(){" + SEED + " SUBFILTER='archived'; SUBQ='gam';"
                                 + " return subVisibleList().map(function(x){return x.id;}); })()")), [3]);
  assert.deepStrictEqual(J(run(s, "(function(){ SUBQ=''; return subVisibleList().map(function(x){return x.id;}); })()")), [3, 4]);
  assert.deepStrictEqual(J(run(s, "(function(){ SUBFILTER='all'; SUBSEL.clear(); SUBSEL.add(1); SUBSEL.add(3);"
                                 + " subPruneSel(); return [...SUBSEL]; })()")), [1]);
  out.subs = 'ok';

  console.log(JSON.stringify(out));
})().catch(e => { console.error(e && e.stack || e); process.exit(1); });
"""


def test_p2_frontend_logic_in_node():
    node = shutil.which("node")
    if not node:
        pytest.skip("node 不可用，跳过前端逻辑断言")
    fd, path = tempfile.mkstemp(suffix=".js", prefix="subhub_ui_p2_")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            f.write(_HARNESS)
        r = subprocess.run([node, path, _ST, _JS], capture_output=True, text=True, timeout=60)
        assert r.returncode == 0, r.stderr
        assert json.loads(r.stdout.strip().splitlines()[-1]) == {
            "throttle": "ok", "merge": "ok", "reap": "ok", "org": "ok", "dash": "ok", "press": "ok", "subs": "ok"}
    finally:
        try:
            os.remove(path)
        except OSError:
            pass


# ───────────────────────────── app.py：gzip 与缓存头（#26） ─────────────────────────────
def _app_mod():
    try:
        import app as A
        return A
    except Exception as e:   # Windows 无 socketserver.UnixStreamServer，app.py 导不进来
        pytest.skip("app.py 无法在当前平台导入：%s" % e)


def _fake_handler(path="/static/js/boot.js?v=2.34.2", headers=None):
    A = _app_mod()
    h = object.__new__(A.H)
    h._reqid = "t"
    h.path = path
    h.headers = headers or {}
    h.wfile = io.BytesIO()
    h.sent = []
    h.send_response = lambda code, *a, **k: h.sent.append(("status", code))
    h.send_header = lambda k, v: h.sent.append((k, v))
    h.end_headers = lambda: None
    return h


def _hdr(h, name):
    return dict((k, v) for k, v in h.sent if k != "status").get(name)


def _status(h):
    return [v for k, v in h.sent if k == "status"][0]


def test_json_gzip_only_when_accepted_and_large():
    h = _fake_handler(headers={"Accept-Encoding": "gzip, deflate, br"})
    obj = {"items": ["x" * 40 for _ in range(200)]}
    h._json(200, obj)
    assert _status(h) == 200
    assert _hdr(h, "Content-Encoding") == "gzip"
    assert _hdr(h, "Vary") == "Accept-Encoding"
    body = h.wfile.getvalue()
    assert int(_hdr(h, "Content-Length")) == len(body)
    assert json.loads(gzip.decompress(body).decode("utf-8")) == obj
    # 小响应不压
    h2 = _fake_handler(headers={"Accept-Encoding": "gzip"})
    h2._json(200, {"ok": True})
    assert _hdr(h2, "Content-Encoding") is None
    assert json.loads(h2.wfile.getvalue().decode("utf-8")) == {"ok": True}
    # 客户端不支持 gzip 就不压
    h3 = _fake_handler()
    h3._json(200, obj)
    assert _hdr(h3, "Content-Encoding") is None
    assert json.loads(h3.wfile.getvalue().decode("utf-8")) == obj


def test_static_asset_gzip_etag_and_cache():
    A = _app_mod()
    raw = open(os.path.join(_ST, "js", "boot.js"), "rb").read()
    h = _fake_handler(path="/static/js/boot.js?v=2.34.2", headers={"Accept-Encoding": "gzip"})
    h._file("js/boot.js", None)
    assert _status(h) == 200
    assert _hdr(h, "Content-Encoding") == "gzip"
    assert _hdr(h, "Cache-Control") == "public, max-age=31536000, immutable"
    assert _hdr(h, "Vary") == "Accept-Encoding"
    etag = _hdr(h, "ETag")
    assert etag
    assert gzip.decompress(h.wfile.getvalue()) == raw
    # 不带版本号的地址：只协商缓存
    h2 = _fake_handler(path="/static/js/boot.js", headers={"Accept-Encoding": "gzip"})
    h2._file("js/boot.js", None)
    assert _hdr(h2, "Cache-Control") == "no-cache"
    assert _hdr(h2, "ETag") == etag
    # 条件请求命中 → 304，无正文
    h3 = _fake_handler(headers={"If-None-Match": etag})
    h3._file("js/boot.js", None)
    assert _status(h3) == 304
    assert h3.wfile.getvalue() == b""
    # 不支持 gzip 的客户端拿原文件
    h4 = _fake_handler()
    h4._file("js/boot.js", None)
    assert _hdr(h4, "Content-Encoding") is None
    assert h4.wfile.getvalue() == raw
    # 缓存里存的应与实际下发的 gzip 正文字节一致（_gzip_cached 返回压缩后的 bytes）
    assert A._gzip_cached(os.path.join(_ST, "js", "boot.js"), os.stat(os.path.join(_ST, "js", "boot.js")), raw) == \
        h.wfile.getvalue()


def test_index_html_stays_no_store_and_traversal_still_404():
    h = _fake_handler(path="/", headers={"Accept-Encoding": "gzip"})
    h._file("index.html", "text/html")
    assert _status(h) == 200
    assert _hdr(h, "Cache-Control") == "no-cache, no-store, must-revalidate"
    assert _hdr(h, "Content-Encoding") is None
    h2 = _fake_handler()
    h2._file("../app.py", None)
    assert _status(h2) == 404

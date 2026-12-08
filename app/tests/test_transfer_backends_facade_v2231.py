"""A-32 Phase C：transfer 网盘后端层 facade 契约测试（v2.23.1）。

拆分目标：29 个 xl / ali / quark 后端函数迁入 services/transfer_backends.py，
services/transfer.py 仅做显式 re-export。本文件锁住 4 条不可回退的契约：

  1. 两模块同名对象 ``is`` 同一份（facade，而非副本/包装）；
  2. transfer_backends 不持有任何独立可变全局（状态仍只在 transfer 上）；
  3. transfer_backends 顶层不 import services.transfer，每个函数体首行懒加载 ``_T``；
  4. 后端函数之间、以及与 transfer 模块级名字之间的调用全部走 ``_T.<name>``，
     因此 ``monkeypatch.setattr(transfer, ...)`` 的既有语义不变。

第 4 条用「patch transfer 上的名字 → 调 facade 函数 → 观察桩被命中」的方式运行时验证。
"""
import ast
import inspect
import subprocess
import sys
import types
from pathlib import Path

import services.transfer as T
import services.transfer_backends as B

# 迁出的 29 个函数（与 transfer.py facade import 列表一致）
BACKEND_FUNCS = [
    "_xl_enabled", "_want_name_for", "_xl_stage_trees", "_filter_group",
    "_copy_prelude", "_copy_scan_existing", "_copy_rename_one", "_copy_rename_part",
    "_copy_finalize_strm", "_copy_result", "_copy_xl_group", "_apply_xl",
    "_ali_enabled", "_ali_candidates", "_ali_stage_trees", "_ali_find_target",
    "_ali_plan_payload", "_copy_ali_group", "_apply_ali",
    "_quark_enabled", "_quark_primary", "_quark_candidates", "_quark_stage_trees",
    "_quark_find_target", "_quark_reuse_probe", "_quark_plan_payload",
    "_copy_quark_group", "_apply_quark", "_try_cloud_fallbacks",
]

STDLIB_OK = {"os", "re", "time", "urllib"}

# 必须留在 transfer.py 的模块级可变状态（后端层不得各自持有一份）
TRANSFER_STATE = [
    "_ALI_RE", "_QUARK_RE", "_QK_CAND_CACHE", "_QK_TREE_CACHE",
    "_CAND_CACHE", "_PLAN_CACHE", "_ACTIVE_SIDS", "_CUR",
]


def test_facade_reexports_same_objects():
    """29 个名字在 transfer 与 transfer_backends 中是同一对象。"""
    assert len(BACKEND_FUNCS) == 29
    for name in BACKEND_FUNCS:
        assert callable(getattr(T, name)), name
        assert getattr(T, name) is getattr(B, name), name
        assert getattr(B, name).__module__ == "services.transfer_backends", name


def test_backends_module_holds_no_independent_state():
    """后端层只有函数与标准库模块，可变全局一律仍归 transfer 所有。"""
    leaked = [k for k in vars(B)
              if not k.startswith("__") and k not in BACKEND_FUNCS and k not in STDLIB_OK]
    assert leaked == [], "transfer_backends 出现了额外模块级名字：%r" % leaked

    for name in TRANSFER_STATE:
        assert hasattr(T, name), name
        assert not hasattr(B, name), "%s 不应在 transfer_backends 上存在" % name

    # 缓存在两模块间必须仍是同一个 LRU 实例（否则会出现双份缓存）
    assert T._QK_CAND_CACHE is not None
    assert vars(B).get("_QK_CAND_CACHE") is None


def test_backends_top_level_is_transfer_free_and_each_func_lazily_imports_it():
    """顶层不得 import services.transfer；每个函数体第一条语句是 `import services.transfer as _T`。"""
    src = Path(inspect.getsourcefile(B)).read_text(encoding="utf-8")
    tree = ast.parse(src)

    for node in tree.body:
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert not alias.name.startswith("services.transfer"), alias.name
        elif isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            assert not mod.startswith("services.transfer"), mod
            for alias in node.names:
                assert not (mod + "." + alias.name).startswith("services.transfer")

    funcs = {n.name: n for n in tree.body if isinstance(n, ast.FunctionDef)}
    assert set(funcs) == set(BACKEND_FUNCS)

    for name, fn in funcs.items():
        first = fn.body[0]
        assert isinstance(first, ast.Import), "%s 首条语句不是 import" % name
        assert len(first.names) == 1, name
        alias = first.names[0]
        assert alias.name == "services.transfer", name
        assert alias.asname == "_T", name


def test_copy_xl_group_calls_copy_prelude_through_facade(monkeypatch):
    """patch transfer._copy_prelude 必须被 _copy_xl_group 命中（走 _T. 动态查名）。"""
    sentinel = {"ok": False, "msg": "prelude-stub", "moved": [], "skipped": [], "done": True}
    seen = {}

    def fake_prelude(t, picks, category, check=False):
        seen["t"] = t
        seen["picks"] = list(picks)
        seen["category"] = category
        seen["check"] = check
        return sentinel, category, list(picks), {}

    monkeypatch.setattr(T, "_src_allowed", lambda src: True)
    monkeypatch.setattr(T, "_copy_prelude", fake_prelude)

    out = T._copy_xl_group(object(), ["a/b.mkv"], "国漫", "某剧")
    assert out is sentinel
    assert seen["picks"] == ["a/b.mkv"]
    assert seen["category"] == "国漫"
    assert seen["check"] is True


def test_copy_xl_group_calls_copy_result_through_facade(monkeypatch):
    """patch transfer._copy_result 必须被 _copy_xl_group 命中（收尾走 _T._copy_result）。"""
    sentinel = {"ok": True, "msg": "result-stub"}
    monkeypatch.setattr(T, "_src_allowed", lambda src: True)
    monkeypatch.setattr(T, "_copy_prelude",
                        lambda t, picks, cat, check=False:
                        (None, cat, picks, {p: {"fullPath": "/p/" + p} for p in picks}))
    monkeypatch.setattr(T, "categories", types.SimpleNamespace(base=lambda cat: "/云盘/" + cat))
    monkeypatch.setattr(T, "_ensure_cat", lambda cat: None)
    monkeypatch.setattr(T, "_cd2_list_dirs", lambda catpath, retries=1: [])
    monkeypatch.setattr(T.cd2, "create_folder", lambda catpath, name: {"ok": True})
    monkeypatch.setattr(T.cd2, "list_dir", lambda tgt, force=False: {"files": []})
    monkeypatch.setattr(T.guards, "cross_dir_dupes", lambda *a, **k: [])
    monkeypatch.setattr("services.episodes.existing_fast", lambda *a, **k: set())
    monkeypatch.setattr(T, "_copy_scan_existing", lambda *a, **k: ([], []))
    monkeypatch.setattr(T, "_copy_result",
                        lambda *a, **k: sentinel)

    out = T._copy_xl_group(object(), ["a/b.mkv"], "国漫", "某剧")
    assert out is sentinel


def test_apply_best_resolves_fallback_from_module_globals(monkeypatch):
    """_apply_best 留在 transfer，其对 _try_cloud_fallbacks 的引用必须是模块全局查名。"""
    fn = T._apply_best
    assert fn.__globals__ is vars(T)
    assert "_try_cloud_fallbacks" in fn.__code__.co_names

    sentinel = {"ok": True, "via": "stub"}
    monkeypatch.setattr(T, "_try_cloud_fallbacks", lambda *a, **k: sentinel)
    # 模块全局槽位与 facade 导出名必须是同一个被 patch 的对象
    assert fn.__globals__["_try_cloud_fallbacks"] is T._try_cloud_fallbacks
    assert fn.__globals__["_try_cloud_fallbacks"](None, None, None, None) is sentinel


def test_adapter_and_apply_xl_read_facade_enabled(monkeypatch):
    """services.clouds.xunlei 与 _apply_xl 都必须实时读 transfer._xl_enabled。"""
    from services.clouds.xunlei import XlAdapter

    ad = XlAdapter()
    monkeypatch.setattr(T, "_xl_enabled", lambda: False)
    assert ad.enabled() is False
    out = T._apply_xl({"season": 1}, "某剧", {"S01E01"})
    assert out["ok"] is True
    assert out["still_missing"] == ["S01E01"]

    monkeypatch.setattr(T, "_xl_enabled", lambda: True)
    assert ad.enabled() is True
    monkeypatch.setattr(T, "_xl_stage_trees", lambda sub, tn, need: ([], []))
    out2 = T._apply_xl({"season": 1}, "某剧", {"S01E01"})
    assert out2["ok"] is True
    assert out2["msg"] == "迅雷源无可用分享"


def test_backends_importable_before_transfer_without_cycle():
    """先 import transfer_backends 再 import transfer 也不成环。"""
    code = (
        "import services.transfer_backends as B;"
        "assert 'services.transfer' not in B.__dict__;"
        "import services.transfer as T;"
        "assert T._apply_xl is B._apply_xl;"
        "import services.clouds.registry;"
        "print('OK')"
    )
    r = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True,
                       cwd=str(Path(inspect.getsourcefile(B)).resolve().parents[1]))
    assert r.returncode == 0, r.stderr
    assert "OK" in r.stdout

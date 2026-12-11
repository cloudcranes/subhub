"""v2.25.0：夸克秒传成功后的 normalize 整理不再因 `normalize` 未定义而静默失效。

历史缺陷：`_copy_quark_group` 尾部调用 `normalize.reorganize_show(...)` /
`normalize._year_of(...)`，但函数内没有 `from services import normalize`（原
services/transfer.py 同样缺失），运行时 NameError 被紧邻的 `except Exception: pass`
吞掉 → 整理动作从未执行、也没有任何报错。本文件锁住三件事：

  1. moved 非空时 `reorganize_show` 恰好被调用一次，参数为 (cat, picked_name, year, apply=True)；
  2. `reorganize_show` 抛异常仍被吞掉，返回结构与文案不变；
  3. 源码层面 `_copy_quark_group` 内确实存在 `from services import normalize`，
     且位于首次使用之前（防回归）。
"""
import ast
import inspect
from pathlib import Path

import services.normalize as N
import services.transfer as T
import services.transfer_backends as B

PICK = "某剧.S01E01.mkv"
RESULT_KEYS = {"ok", "msg", "moved", "moved_labels", "skipped", "no_reuse",
               "no_reuse_labels", "strm_failed", "strm", "done"}


def _node(name, size=123):
    return {"name": name, "isDir": False, "size": size, "md5": "0" * 32,
            "fullPath": "/云盘/国漫/某剧/" + name, "rel": name}


def _stub(monkeypatch, raise_exc=None):
    """把 _copy_quark_group 的外部依赖全部打桩，只留被测的 normalize 调用路径。"""
    picks = [PICK]
    items = {p: _node(p) for p in picks}
    calls = []

    monkeypatch.setattr(T, "_src_allowed", lambda src: True)
    monkeypatch.setattr(T, "_copy_prelude",
                        lambda t, pk, cat, check=False: (None, cat, pk, items))
    monkeypatch.setattr(T, "_quark_find_target", lambda cat, tn: ("某剧", "folder-1"))
    monkeypatch.setattr(T.pan123, "_list_dir", lambda fid: [])
    monkeypatch.setattr(T.pan123, "decode_md5", lambda s: "a" * 32)
    monkeypatch.setattr(T.pan123, "upload_request",
                        lambda fid, name, size, md5: {"Reuse": True, "Info": {"FileId": "9"}})
    monkeypatch.setattr(T.parallel, "pmap", lambda fn, xs: [(x, True) for x in xs])
    monkeypatch.setattr(T, "is_cancelled", lambda: False)
    monkeypatch.setattr(T._strm, "trigger_and_wait", lambda cat, tn: {"ok": True})
    monkeypatch.setattr("services.episodes.existing_fast", lambda *a, **k: set())
    monkeypatch.setattr(N, "_year_of", lambda *a, **k: 2024)

    def fake_reorg(cat, name, year=None, apply=False):
        calls.append({"cat": cat, "name": name, "year": year, "apply": apply})
        if raise_exc is not None:
            raise raise_exc
        return {"ok": True}

    monkeypatch.setattr(N, "reorganize_show", fake_reorg)
    return picks, calls


def test_reorganize_show_called_once_after_quark_transfer(monkeypatch):
    picks, calls = _stub(monkeypatch)
    out = T._copy_quark_group(object(), picks, "国漫", "某剧")

    assert calls == [{"cat": "国漫", "name": "某剧", "year": 2024, "apply": True}]
    assert out["moved"] == [PICK]
    assert out["ok"] is True
    assert out["strm"] == {"ok": True}
    assert out["done"] is True


def test_reorganize_show_exception_is_swallowed_and_shape_unchanged(monkeypatch):
    picks, calls = _stub(monkeypatch, raise_exc=RuntimeError("boom"))
    out = T._copy_quark_group(object(), picks, "国漫", "某剧")

    assert len(calls) == 1                      # 确实执行到（不是被 NameError 提前跳过）
    assert set(out) == RESULT_KEYS              # 返回结构不变
    assert out["ok"] is True
    assert out["msg"] == "夸克秒传：1 项"
    assert out["moved"] == [PICK]
    assert out["strm_failed"] == []             # 整理异常不得污染 strm 验收结果
    assert out["strm"] == {"ok": True}
    assert out["done"] is True


def test_source_imports_normalize_before_use():
    src = Path(inspect.getsourcefile(B)).read_text(encoding="utf-8")
    tree = ast.parse(src)
    fn = next(n for n in tree.body
              if isinstance(n, ast.FunctionDef) and n.name == "_copy_quark_group")

    imports = [n for n in ast.walk(fn)
               if isinstance(n, ast.ImportFrom) and n.module == "services"
               and any(a.name == "normalize" for a in n.names)]
    assert imports, "_copy_quark_group 缺少 `from services import normalize`"

    uses = [n.lineno for n in ast.walk(fn)
            if isinstance(n, ast.Attribute) and isinstance(n.value, ast.Name)
            and n.value.id == "normalize"]
    assert uses, "_copy_quark_group 未引用 normalize"
    assert min(n.lineno for n in imports) < min(uses), "normalize 必须在首次使用前导入"

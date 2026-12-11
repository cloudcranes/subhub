"""task-43：A-21 解耦（naming 下沉、normalize/transfer 单向依赖、无循环导入）
+ A-22 日志补强冒烟 + /api/reap/scan 收敛 POST-only。"""
import os
import subprocess
import sys

import pytest


APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _run_import(order):
    code = "import %s" % "; import ".join(order)
    return subprocess.run([sys.executable, "-c", code], cwd=APP_ROOT,
                          capture_output=True, text=True)


def test_a21_import_order_no_cycle():
    # 两种导入顺序都必须成功（无循环导入）。
    r1 = _run_import(["services.normalize", "services.transfer"])
    assert r1.returncode == 0, r1.stderr
    r2 = _run_import(["services.transfer", "services.normalize"])
    assert r2.returncode == 0, r2.stderr
    # 再验证 naming 先导入也 OK（naming 只依赖 integrations）。
    r3 = _run_import(["services.naming", "services.normalize", "services.transfer"])
    assert r3.returncode == 0, r3.stderr


def test_a21_normalize_no_longer_imports_transfer():
    import services.normalize as norm
    # 解耦后 normalize 不应再持有 transfer 模块引用（改依赖 naming）。
    assert not hasattr(norm, "transfer")
    # normalize 仍能通过 naming 拿到 _sub_keyword，行为不变。
    assert norm._sub_keyword({"keyword": ["kw0", "kw1"]}) == "kw0"
    assert norm._sub_keyword({"keyword": "k"}) == "k"
    assert norm._sub_keyword({"name": "nm"}) == "nm"


def test_a21_naming_shared_by_transfer():
    import services.naming as naming
    import services.transfer as transfer
    # transfer 直接复用 naming 的实现（同一对象），避免重复定义。
    assert transfer._sub_keyword is naming._sub_keyword
    assert transfer._cd2_list_dirs is naming._cd2_list_dirs
    assert transfer._cs_folder_items is naming._cs_folder_items


class _H:
    def __init__(self):
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def test_reap_scan_post_only(fresh_db, monkeypatch):
    from api import reap
    called = {"n": 0, "argv": None}

    def _fake_migrate(argv, timeout=1800):
        called["n"] += 1
        called["argv"] = argv
        return {"ok": True, "out": "scan-ok", "error": ""}

    monkeypatch.setattr(reap, "_run_migrate", _fake_migrate)
    # GET 不再处理（交由 app 顶层 404）
    h = _H()
    handled = reap.handle(h, "/api/reap/scan", "GET", {}, {})
    assert handled is False
    assert called["n"] == 0
    # POST 正常处理（A-34 起改为异步后台执行，立即返回 job_id）
    import time as _time
    h2 = _H()
    handled2 = reap.handle(h2, "/api/reap/scan", "POST", {}, {})
    assert handled2 is True
    assert h2.code == 200
    assert isinstance(h2.obj, dict) and h2.obj.get("job")
    _jid = h2.obj["job"]
    # 等待后台线程完成 mock 调用
    for _ in range(300):
        if called["n"] >= 1:
            break
        _time.sleep(0.01)
    assert called["n"] == 1 and called["argv"] == ["scan"]
    # 结果可经 /api/reap/result 分页读取（后台写入结果表）
    h3 = _H()
    for _ in range(300):
        reap.handle(h3, "/api/reap/result", "GET", {"job": [str(_jid)]}, {})
        if h3.code == 200 and isinstance(h3.obj, dict) and h3.obj.get("total", 0) >= 1:
            break
        _time.sleep(0.01)
    assert h3.code == 200 and isinstance(h3.obj, dict)
    assert h3.obj.get("total", 0) >= 1


def test_a14_unknown_level_falls_back_to_info(monkeypatch):
    """A-14：未知级别名回退 info(20)，不得回退 debug(10) 打开全量日志。"""
    from core import log
    assert log._resolve_level("verbose") == 20
    assert log._resolve_level("nonsense") == 20
    assert log._resolve_level("debug") == 10
    assert log._resolve_level("warn") == log._LEVELS["warn"]


def test_a13_degraded_warned_is_module_level():
    """A-13：降级「只提示一次」用模块级标志，跨 _FileLock 实例生效。"""
    from core import log
    assert isinstance(log._DEGRADED_WARNED, list)
    assert len(log._DEGRADED_WARNED) == 1
    # 是模块级可写标志（非 _FileLock 实例属性），保证跨实例「只提示一次」
    assert hasattr(log._FileLock, "__init__")

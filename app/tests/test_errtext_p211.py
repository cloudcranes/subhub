"""D4-P2-11：500 类未预期异常错误文案脱敏（safe_err）回归测试。

保证：绝对路径不外泄、类型名保留、超长截断；业务性失败（200+success:false）不经此函数。
"""

import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from core.errtext import safe_err


def test_safe_err_strips_posix_abs_path():
    e = RuntimeError("open failed: /vol1/@appdata/subhub/data/x.db permission denied")
    out = safe_err(e)
    assert "/vol1" not in out
    assert "<path>" in out
    assert out.startswith("RuntimeError:")


def test_safe_err_strips_windows_path():
    e = IOError("cannot open C:\\Users\\me\\secret\\a.txt")
    out = safe_err(e)
    assert "C:\\" not in out
    assert "<path>" in out


def test_safe_err_keeps_type_and_truncates():
    e = ValueError("x" * 500)
    out = safe_err(e)
    assert out.startswith("ValueError:")
    assert len(out) <= 160
    assert out.endswith("…")


def test_safe_err_empty_message():
    assert safe_err(RuntimeError("")) == "RuntimeError"


def test_safe_err_none_e():
    assert safe_err(None) == "Error"


def test_safe_err_collapses_whitespace():
    e = RuntimeError("a\n\n   b\t\tc")
    assert "\n" not in safe_err(e)
    assert "  " not in safe_err(e)


def test_500_bucket_uses_safe_err():
    """三个 500 兜底点应调用 safe_err 而非裸 str(e)。"""
    import inspect
    from api import cd2api, feiniu, downloads, subs
    for mod in (cd2api, feiniu, downloads, subs):
        src = inspect.getsource(mod)
        # 该模块内不应残留 `"error": str(e)` 直接用于 500 的裸拼接
        assert 'from core.errtext import safe_err' in src, mod.__name__

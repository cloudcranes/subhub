# -*- coding: utf-8 -*-
"""I1/I4：构建检查与版本一致性（守卫测试，改造前后都应通过）。

I2/I3（.env.example / README / manifest）见 test_removed_chains_static.py。
"""
import os
import sys

_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
_REPO = os.path.dirname(_ROOT)


def _build_clean():
    if _REPO not in sys.path:
        sys.path.insert(0, _REPO)
    import build_clean
    return build_clean


def test_build_clean_check():
    bc = _build_clean()
    rc, report = bc.check(str(_REPO))
    assert report.get("problems") == [], "build_clean --check 发现问题：%s" % report.get("problems")
    assert rc == 0


def test_version_consistency_unchanged():
    bc = _build_clean()
    assert bc._check_version_consistency(str(_REPO)) == []
    from core.version import VERSION
    manifest = open(os.path.join(_REPO, "manifest"), encoding="utf-8").read()
    assert "version = %s" % VERSION in manifest

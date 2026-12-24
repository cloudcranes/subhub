"""R3-P0-3 / A-2 / A-4：deploy: 通道与 migrate 路径守卫。

覆盖第三轮审查的两个 P0 放大器：
- api/reap.py 的 `deploy:` 前缀不再无条件放行，改为「子命令 + 路径」双重白名单，
  阻断 `deploy:pathfix:/etc`（任意目录 chmod）与 `deploy:spool:/etc/shadow:/tmp/x`
  （任意 root 文件复制）。
- tools/migrate.py 的 `_guard_under_strm` / `_guard_deploy_path` 直接对路径做 realpath
  前缀校验，是这一层的最终防线（即使 reap 侧被绕过，migrate 仍拒绝）。
"""
import importlib.util
import os
import sys

import pytest


# ── 载入 tools/migrate.py 作为模块（它是独立脚本，无包路径）─────────────
def _load_migrate():
    here = os.path.dirname(__file__)
    # 源码树里 migrate.py 位于 movies/ 根（app/tests → ../../../migrate.py）；
    # 打包/staging 仓库里它是 tools/migrate.py（app/tests → ../../tools/migrate.py）。
    candidates = [
        os.path.normpath(os.path.join(here, "..", "..", "tools", "migrate.py")),
        os.path.normpath(os.path.join(here, "..", "..", "..", "migrate.py")),
    ]
    mig_path = next((p for p in candidates if os.path.isfile(p)), candidates[0])
    spec = importlib.util.spec_from_file_location("migrate_mod_under_test", mig_path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def mig():
    return _load_migrate()


# ── reap._deploy_path_allowed / _root_allowed ──────────────────────────────
@pytest.fixture
def reap_mod(monkeypatch):
    from core import config
    # 统一 STRM_ROOT，使 pathfix/strm-* 的白名单根确定
    monkeypatch.setitem(config.ENV, "STRM_ROOT", "/vol2/@team/Downloads/strm/123")
    import api.reap as reap
    return reap


def test_reap_rejects_pathfix_outside_strm(reap_mod):
    reap = reap_mod
    assert reap._root_allowed("deploy:pathfix:/etc") is False
    assert reap._root_allowed("deploy:pathfix:/etc/shadow") is False
    assert reap._root_allowed("deploy:pathfix:/root/.ssh") is False


def test_reap_allows_pathfix_inside_strm(reap_mod):
    reap = reap_mod
    assert reap._root_allowed("deploy:pathfix:/vol2/@team/Downloads/strm/123/国漫/某剧") is True


def test_reap_rejects_spool_copy_arbitrary_root_file(reap_mod):
    reap = reap_mod
    assert reap._root_allowed("deploy:spool:/etc/shadow:/tmp/x") is False
    assert reap._root_allowed("deploy:spool:/root/.ssh/id_rsa:/vol2/@team/Downloads/x") is False


def test_reap_allows_spool_copy_within_allowed_roots(reap_mod):
    reap = reap_mod
    assert reap._root_allowed("deploy:spool:/vol2/@team/Downloads/action/xunlei/a.mkv:/vol2/@team/Downloads/action/xunlei/b.mkv") is True


def test_reap_rejects_unknown_subcommand(reap_mod):
    reap = reap_mod
    # 无子命令 / 未知子命令 / 空
    assert reap._root_allowed("deploy:/vol3/x") is False
    assert reap._root_allowed("deploy:rm-local:/vol2/@team/Downloads") is False
    assert reap._root_allowed("deploy:") is False


def test_reap_rejects_dotdot_and_nul(reap_mod):
    reap = reap_mod
    assert reap._root_allowed("deploy:pathfix:/vol2/@team/Downloads/strm/123/../../etc") is False
    assert reap._root_allowed("deploy:spool:/vol2/@team/Downloads/action/xunlei/a\x00b:/tmp/x") is False


# ── migrate._guard_under_strm / _guard_deploy_path ─────────────────────────
def test_migrate_guard_under_strm(mig, monkeypatch):
    monkeypatch.setattr(mig, "STRM", "/vol2/@team/Downloads/strm/123")
    ok, real, err = mig._guard_under_strm("/vol2/@team/Downloads/strm/123/国漫/某剧", "t")
    assert ok is True and err == ""
    ok2, real2, err2 = mig._guard_under_strm("/etc/passwd", "t")
    assert ok2 is False and err2
    ok3, _r3, et3 = mig._guard_under_strm("/vol2/@team/Downloads/strm/123/../../etc", "t")
    assert ok3 is False and et3


def test_migrate_guard_deploy_path(mig):
    ok, _r, _e = mig._guard_deploy_path("/vol2/@team/Downloads/action/xunlei/a.mkv", "src")
    assert ok is True
    ok2, _r2, e2 = mig._guard_deploy_path("/etc/shadow", "src")
    assert ok2 is False and e2
    ok3, _r3, e3 = mig._guard_deploy_path("/root/.ssh/id_rsa", "src")
    assert ok3 is False and e3
    # 含 .. 段直接拒绝（即使 realpath 落在白名单内）
    ok4, _r4, e4 = mig._guard_deploy_path("/tmp/../etc/passwd", "src")
    assert ok4 is False and e4
    # 空 / NUL
    ok5, _r5, e5 = mig._guard_deploy_path("", "src")
    assert ok5 is False and e5
    ok6, _r6, e6 = mig._guard_deploy_path("/tmp/a\x00b", "src")
    assert ok6 is False and e6


def test_migrate_pathfix_rejects_etc(mig, monkeypatch, tmp_path, capsys):
    """cmd_pathfix 对 /etc 必须拒绝，且不改任何权限。"""
    monkeypatch.setattr(mig, "STRM", str(tmp_path))
    target = tmp_path / "show"
    target.mkdir()
    (target / "x.strm").write_text("u")

    class _A:
        pass
    a = _A()
    a.root = "deploy:pathfix:/etc"
    rc = mig.cmd_pathfix(a)
    out = capsys.readouterr().out
    assert rc == 1
    assert "越界" in out or "不在" in out

    # 合法路径放行
    a.root = "deploy:pathfix:" + str(target)
    rc2 = mig.cmd_pathfix(a)
    assert rc2 == 0


if __name__ == "__main__":
    import tempfile
    _d = tempfile.mkdtemp(prefix="subhub-dirrun-")
    os.environ.setdefault("SUBHUB_ENV", os.path.join(_d, ".env"))
    os.environ.setdefault("SUBHUB_DB", os.path.join(_d, "subhub.db"))
    pytest.main([__file__, "-q"])


def test_a18_cmd_py_cleans_temp_script(mig, monkeypatch, tmp_path):
    """A-18：cmd_py 执行后必须删除落地临时脚本 .py_run_*.py（finally 清理）。"""
    import os as _os
    monkeypatch.setattr(mig, "subprocess", type("S", (), {
        "run": staticmethod(lambda *a, **k: type("P", (), {"stdout": "ok", "stderr": "", "returncode": 0})()),
        "TimeoutExpired": Exception,
    })())
    ts = "TESTA18UNIQUE"
    monkeypatch.setattr(mig.time, "strftime", lambda fmt: ts)
    # 临时脚本目录改到 tmp_path：不依赖 NAS 上的 /vol3/1000/code/movies（GitHub runner 无此目录）
    monkeypatch.setattr(mig, "PY_RUN_DIR", str(tmp_path))
    expected = _os.path.join(str(tmp_path), ".py_run_%s.py" % ts)
    args = type("A", (), {"root": "py:print(1)"})()
    rc = mig.cmd_py(args)
    assert rc == 0
    # finally 已删除临时脚本
    assert not _os.path.exists(expected)

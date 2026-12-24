# -*- coding: utf-8 -*-
"""R4 第四梯队（安全收敛）回归测试。

覆盖 audit-20261213 / R4-B：
- B4-P0-1 unix 网关不再全量免鉴权（SUBHUB_UNIX_REQUIRE_TOKEN，默认 1）。
- B4-P0-2 `cd2:` root 通道 payload 白名单（只读 op）+ migrate.py 侧写 op 需 --apply、
  三个未声明的凭据导出 op 永久禁用。
- B4-P0-3 `cmd_spool_copy` 不再 0777/0666，复制走 O_NOFOLLOW（拒绝 symlink 源/目标）。
- B4-P0-4 STRM_ROOT / MIGRATE_PY / PORT / SUBHUB_BIND 仅回环 TCP 可改（unix 网关不算）。
- B4-P1-1 access_token 可选 masked 模式（只回掩码）。
- B4-P1-2 POST 写入循环跳过字面量 `***`（GET 掩码值整表回写不得覆盖凭据）。
- B4-P1-6 build_clean 排除 *.login.json / .env.* / *.crt / *.cer（.env.example 仍保留）。
- B4-P2-1 令牌比较走 hmac.compare_digest。
- B4-P2-6/7/8 downloads / reap / settings 的 500 类异常不再裸回 str(e)。
- B4-P2-9 cmd_pathfix 跳过 symlink（os.chmod 会跟随链接改到外部文件）。
"""
import importlib.util
import json
import os
import stat
import sys

import pytest

APP_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_DIR not in sys.path:
    sys.path.insert(0, APP_DIR)

from core import config  # noqa: E402


# ── 工具：载入外部脚本 ────────────────────────────────────────────────────
def _load_migrate():
    here = os.path.dirname(os.path.abspath(__file__))
    # 源码树里 migrate.py 在 movies/ 根（app/tests → ../../../migrate.py）；
    # 打包/staging 仓库里它是 tools/migrate.py（app/tests → ../../tools/migrate.py）。
    cands = [
        os.path.normpath(os.path.join(here, "..", "..", "tools", "migrate.py")),
        os.path.normpath(os.path.join(here, "..", "..", "..", "migrate.py")),
    ]
    path = next((p for p in cands if os.path.isfile(p)), None)
    if not path:
        # R5-G-11：门禁对象缺失即失败，避免仓库文件被移动后测试静默跳过。
        pytest.fail("migrate.py 不在候选路径：%s" % cands)
    spec = importlib.util.spec_from_file_location("migrate_r4_tier4", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _load_build_clean():
    here = os.path.dirname(os.path.abspath(__file__))
    cands = [
        os.path.normpath(os.path.join(here, "..", "..", "build_clean.py")),
        os.path.normpath(os.path.join(here, "..", "build_clean.py")),
    ]
    path = next((p for p in cands if os.path.isfile(p)), None)
    if not path:
        pytest.fail("build_clean.py 不在候选路径：%s" % cands)
    spec = importlib.util.spec_from_file_location("build_clean_r4_tier4", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class _Args(object):
    def __init__(self, root="", apply=False):
        self.root = root
        self.apply = apply


class _H(object):
    def __init__(self, addr=("127.0.0.1", 12345)):
        self.client_address = addr
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj
        return True


@pytest.fixture(scope="module")
def mig():
    return _load_migrate()


@pytest.fixture(scope="module")
def bc():
    return _load_build_clean()


@pytest.fixture
def reap_mod():
    from api import reap
    return reap


# ── B4-P0-2：reap 侧 cd2: payload 白名单 ─────────────────────────────────
@pytest.mark.parametrize("op", ["mounts", "cloudapis", "tasks", "detail", "space", "list", "url"])
def test_cd2_readonly_ops_allowed(reap_mod, op):
    ok, err = reap_mod._cd2_payload_allowed('cd2:{"op":"%s"}' % op)
    assert ok is True and err == "", op


@pytest.mark.parametrize("op", ["share", "copy", "rename", "delete", "move"])
def test_cd2_write_ops_rejected(reap_mod, op):
    ok, err = reap_mod._cd2_payload_allowed('cd2:{"op":"%s","path":"/x"}' % op)
    assert ok is False and "只读" in err, op


@pytest.mark.parametrize("op", ["exportcfg", "dbexport", "lsconfig"])
def test_cd2_undocumented_ops_rejected(reap_mod, op):
    ok, err = reap_mod._cd2_payload_allowed('cd2:{"op":"%s","out":"/tmp/x.tgz"}' % op)
    assert ok is False and op in err


@pytest.mark.parametrize("key", ["out", "dst", "target", "to", "dest", "outdir", "out_dir"])
def test_cd2_rejects_write_params(reap_mod, key):
    ok, err = reap_mod._cd2_payload_allowed('cd2:{"op":"url","%s":"/tmp/x"}' % key)
    assert ok is False and key in err


@pytest.mark.parametrize("bad", ["/a/../etc/passwd", "..\\etc", "/a/./..", "x\x00y"])
def test_cd2_rejects_traversal_and_nul(reap_mod, bad):
    ok, err = reap_mod._cd2_payload_allowed(json.dumps({"op": "list", "path": bad}))
    assert ok is False and err


@pytest.mark.parametrize("raw", ["cd2:", "cd2:not json", 'cd2:["op"]', "cd2:123", 'cd2:{"path":"/x"}'])
def test_cd2_rejects_bad_payload(reap_mod, raw):
    ok, err = reap_mod._cd2_payload_allowed(raw)
    assert ok is False and err


def test_root_check_reports_reason(reap_mod, monkeypatch):
    monkeypatch.delenv("SUBHUB_ALLOW_PY", raising=False)
    monkeypatch.setitem(config.ENV, "SUBHUB_ALLOW_PY", "")
    ok, err = reap_mod._root_check("py:/usr/bin/python3")
    assert ok is False and "SUBHUB_ALLOW_PY" in err
    ok, err = reap_mod._root_check("xl:/x")
    assert ok is False and "白名单" in err
    ok, err = reap_mod._root_check("")
    assert ok is True and err == ""
    ok, err = reap_mod._root_check("strm-orphans:电影")
    assert ok is True and err == ""


def test_root_allowed_keeps_bool_semantics(reap_mod):
    assert reap_mod._root_allowed('cd2:{"op":"mounts"}') is True
    assert reap_mod._root_allowed('cd2:{"op":"delete","path":"/x"}') is False


def test_reap_handle_returns_real_reason(reap_mod):
    """preview 不再对被拒 root 固定回 "py channel disabled"。"""
    h = _H()
    handled = reap_mod.handle(h, "/api/reap/preview", "POST", {}, {"root": 'cd2:{"op":"exportcfg"}'})
    assert handled is True
    assert h.obj.get("ok") is False
    assert "exportcfg" in h.obj.get("error", "")
    assert "py channel disabled" not in h.obj.get("error", "")


# ── B4-P0-2：migrate 侧纵深防御 ──────────────────────────────────────────
@pytest.mark.parametrize("op", ["exportcfg", "lsconfig", "dbexport"])
def test_migrate_cd2_disabled_ops(mig, op, capsys):
    rc = mig.cmd_cd2(_Args(root='cd2:{"op":"%s","out":"/tmp/x.tgz"}' % op))
    out = capsys.readouterr().out
    assert rc == 2 and "DISABLED_OP" in out and op in out


@pytest.mark.parametrize("op", ["share", "copy", "rename", "delete", "move"])
def test_migrate_cd2_write_ops_need_apply(mig, op, capsys):
    rc = mig.cmd_cd2(_Args(root='cd2:{"op":"%s","path":"/x"}' % op, apply=False))
    out = capsys.readouterr().out
    assert rc == 2 and "NEED_APPLY" in out


def test_migrate_cd2_source_has_no_credential_export(mig):
    src = open(mig.__file__, encoding="utf-8").read()
    assert "tarfile.open(dst" not in src
    assert "clouddrive_data.sqlite" not in src
    assert "_CD2_DISABLED_OPS" in src and "_CD2_WRITE_OPS" in src


# ── B4-P0-3：spool copy 权限与 symlink ───────────────────────────────────
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 文件权限/符号链接语义，Windows 不适用")
def test_safe_copy_file_writes_0644(mig, tmp_path):
    src = tmp_path / "a.mkv"
    src.write_bytes(b"hello")
    os.chmod(src, 0o600)
    tgt = tmp_path / "out" / "a.mkv"
    tgt.parent.mkdir()
    mig._safe_copy_file(str(src), str(tgt))
    assert tgt.read_bytes() == b"hello"
    assert stat.S_IMODE(os.stat(str(tgt)).st_mode) == 0o644


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 文件权限/符号链接语义，Windows 不适用")
def test_safe_copy_file_rejects_symlink_target(mig, tmp_path):
    outside = tmp_path / "outside.txt"
    outside.write_text("SECRET", encoding="utf-8")
    os.chmod(outside, 0o600)
    src = tmp_path / "a.mkv"
    src.write_bytes(b"x")
    link = tmp_path / "a.mkv.link"
    os.symlink(str(outside), str(link))
    with pytest.raises(OSError):
        mig._safe_copy_file(str(src), str(link))
    assert outside.read_text(encoding="utf-8") == "SECRET"
    assert stat.S_IMODE(os.stat(str(outside)).st_mode) == 0o600


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 文件权限/符号链接语义，Windows 不适用")
def test_safe_copy_file_rejects_symlink_source(mig, tmp_path):
    real = tmp_path / "real.bin"
    real.write_bytes(b"y")
    link = tmp_path / "link.bin"
    os.symlink(str(real), str(link))
    with pytest.raises(OSError):
        mig._safe_copy_file(str(link), str(tmp_path / "dst.bin"))
    assert not os.path.exists(str(tmp_path / "dst.bin"))


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 文件权限/符号链接语义，Windows 不适用")
def test_spool_copy_dir_0755_file_0644(mig, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mig, "_guard_deploy_path",
                        lambda p, label="", allow_roots=None: (True, os.path.realpath(p), ""))
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.mkv").write_bytes(b"1")
    os.chmod(str(src / "a.mkv"), 0o666)
    dst = tmp_path / "dst"
    rc = mig.cmd_spool_copy(_Args(root="deploy:spool:%s:%s" % (src, dst)))
    capsys.readouterr()
    assert rc == 0
    assert stat.S_IMODE(os.stat(str(dst)).st_mode) == 0o755
    assert stat.S_IMODE(os.stat(str(dst / "a.mkv")).st_mode) == 0o644


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 文件权限/符号链接语义，Windows 不适用")
def test_spool_copy_does_not_follow_symlink_in_dst(mig, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mig, "_guard_deploy_path",
                        lambda p, label="", allow_roots=None: (True, os.path.realpath(p), ""))
    src = tmp_path / "src"
    src.mkdir()
    (src / "a.mkv").write_bytes(b"payload")
    dst = tmp_path / "dst"
    dst.mkdir()
    outside = tmp_path / "outside.txt"
    outside.write_text("KEEP", encoding="utf-8")
    os.chmod(outside, 0o600)
    os.symlink(str(outside), str(dst / "a.mkv"))
    rc = mig.cmd_spool_copy(_Args(root="deploy:spool:%s:%s" % (src, dst)))
    out = capsys.readouterr().out
    assert rc == 0
    assert outside.read_text(encoding="utf-8") == "KEEP"          # 未被覆盖
    assert stat.S_IMODE(os.stat(str(outside)).st_mode) == 0o600   # 权限未变
    assert "fails" in out and "a.mkv" in out


def test_migrate_source_has_no_world_writable_chmod(mig):
    """回归护栏：spool/pathfix 通道不得再出现 world-writable 权限位。

    注释与 docstring 里仍会提到旧的 0o777/0o666（说明为什么要改），所以用 AST 只看
    真正传给 chmod/open/makedirs 的字面量权限位，文本层面的 grep 会误伤说明文字。"""
    import ast as _ast
    src = open(mig.__file__, encoding="utf-8").read()
    tree = _ast.parse(src)
    bad = []
    for node in _ast.walk(tree):
        if not isinstance(node, _ast.Call):
            continue
        fn = node.func
        name = fn.attr if isinstance(fn, _ast.Attribute) else (fn.id if isinstance(fn, _ast.Name) else "")
        if name not in ("chmod", "open", "makedirs"):
            continue
        for a in list(node.args) + [k.value for k in node.keywords]:
            if isinstance(a, _ast.Constant) and isinstance(a.value, int) and a.value in (0o777, 0o666):
                bad.append("%s:%s %s=0o%o" % (name, getattr(node, "lineno", "?"), name, a.value))
    assert not bad, bad


# ── B4-P2-9：cmd_pathfix 不再跟随 symlink ────────────────────────────────
@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 文件权限/符号链接语义，Windows 不适用")
def test_pathfix_skips_symlinks(mig, tmp_path, monkeypatch, capsys):
    monkeypatch.setattr(mig, "_guard_under_strm",
                        lambda p, label="": (True, os.path.realpath(p), ""))
    tree = tmp_path / "strm"
    (tree / "sub").mkdir(parents=True)
    real = tree / "sub" / "real.strm"
    real.write_text("r", encoding="utf-8")
    os.chmod(str(real), 0o600)
    outside = tmp_path / "etc_shadow"
    outside.write_text("root:x:0:0", encoding="utf-8")
    os.chmod(outside, 0o600)
    os.symlink(str(outside), str(tree / "sub" / "evil.strm"))
    rc = mig.cmd_pathfix(_Args(root="deploy:pathfix:%s" % tree))
    out = capsys.readouterr().out
    assert rc == 0
    data = json.loads(out)
    assert "evil.strm" in " ".join(data.get("skipped_symlinks") or [])
    assert stat.S_IMODE(os.stat(str(real)).st_mode) == 0o644          # 真文件已修
    assert stat.S_IMODE(os.stat(str(outside)).st_mode) == 0o600      # 外部目标未被改


# ── B4-P0-4 / B4-P1-1 / B4-P1-2：settings ────────────────────────────────
def _post_settings(monkeypatch, tmp_path, body, addr=("127.0.0.1", 12345)):
    from api import settings as st
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    h = _H(addr)
    st.handle(h, "/api/settings", "POST", {}, body)
    return h


@pytest.mark.parametrize("key,value", [("STRM_ROOT", "/etc"),
                                       ("MIGRATE_PY", "/usr/bin/python3"),
                                       ("PORT", "9999"),
                                       ("SUBHUB_BIND", "0.0.0.0"),
                                       # R5 SEC-R5-01/02：root 落盘路径键同样仅回环可改
                                       ("JIAOFU_COOKIE_FILE", "/etc/subhub_evil.json")])
def test_local_only_keys_blocked_from_lan(monkeypatch, tmp_path, key, value):
    monkeypatch.setitem(config.ENV, key, "")
    h = _post_settings(monkeypatch, tmp_path, {key: value}, addr=("192.168.1.5", 5555))
    assert h.obj["ok"] is False
    assert "仅本机回环可修改" in h.obj["error"]


def test_local_only_keys_blocked_from_unix(monkeypatch, tmp_path):
    monkeypatch.setitem(config.ENV, "STRM_ROOT", "")
    h = _post_settings(monkeypatch, tmp_path, {"STRM_ROOT": "/etc"}, addr="")
    assert h.obj["ok"] is False and "仅本机回环可修改" in h.obj["error"]


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 绝对路径（/ 开头）校验，Windows 路径不适用")
def test_local_only_keys_allowed_from_loopback(monkeypatch, tmp_path):
    monkeypatch.setitem(config.ENV, "STRM_ROOT", "")
    new_root = str(tmp_path / "strm")
    h = _post_settings(monkeypatch, tmp_path, {"STRM_ROOT": new_root})
    assert h.obj.get("ok") is not False
    assert "STRM_ROOT" in (h.obj.get("updated") or [])


def test_local_only_keys_unchanged_value_allowed_from_lan(monkeypatch, tmp_path):
    """值未变化时放行，避免设置页整表回写被整体拒。"""
    monkeypatch.setitem(config.ENV, "STRM_ROOT", "/vol2/@team/Downloads/strm/123")
    h = _post_settings(monkeypatch, tmp_path, {"STRM_ROOT": "/vol2/@team/Downloads/strm/123"},
                       addr=("192.168.1.5", 5555))
    assert h.obj.get("ok") is not False


def test_local_only_abs_path_still_validated(monkeypatch, tmp_path):
    monkeypatch.setitem(config.ENV, "STRM_ROOT", "")
    h = _post_settings(monkeypatch, tmp_path, {"STRM_ROOT": "relative/path"})
    assert h.obj["ok"] is False and "绝对路径" in h.obj["error"]


def test_unknown_key_rejected(monkeypatch, tmp_path):
    """R5-D-09：未登记的键必须明确报错，不能静默丢弃（调用方会误以为已保存）。"""
    h = _post_settings(monkeypatch, tmp_path, {"NOT_A_REAL_KEY": "1"})
    assert h.obj["ok"] is False and "未知配置键" in h.obj["error"]
    assert not (tmp_path / ".env").exists() or "NOT_A_REAL_KEY" not in (tmp_path / ".env").read_text(encoding="utf-8")


def test_display_only_keys_ignored_on_full_writeback(monkeypatch, tmp_path):
    """GET 回显的 CATEGORY_CID/EMBY_CID 随整表回写时属噪声，跳过而不报错。"""
    monkeypatch.setitem(config.ENV, "SUBHUB_BIND", "127.0.0.1")
    h = _post_settings(monkeypatch, tmp_path, {"CATEGORY_CID": {"电影": "1"}, "EMBY_CID": "6543013",
                                               "SUBHUB_BIND": "127.0.0.1"})
    assert h.obj.get("ok") is not False


def test_masked_literal_is_skipped(monkeypatch, tmp_path):
    """GET 掩码值整表回写时不得把凭据写成字面量 ***。"""
    monkeypatch.setitem(config.ENV, "CD2_TOKEN", "real-token")
    h = _post_settings(monkeypatch, tmp_path, {"CD2_TOKEN": "***"})
    assert h.obj.get("ok") is not False
    assert "CD2_TOKEN" not in (h.obj.get("updated") or [])
    # 注意：POST 收尾会 config.reload()，会把 ENV 重新从 envfile 载入，
    # 所以这里不能断言 config.g 的值，只断言「*** 没被写进任何地方」。
    envfile = tmp_path / ".env"
    if envfile.exists():
        text = envfile.read_text(encoding="utf-8")
        assert "CD2_TOKEN=***" not in text and "***" not in text


def test_masked_token_mode(monkeypatch):
    from api import settings as st
    from core import accesstoken
    monkeypatch.setattr(st, "_token_disclosure_allowed", lambda h: True)
    monkeypatch.setattr(accesstoken, "get_token", lambda: "0123456789abcdef")
    monkeypatch.setattr(accesstoken, "env_locked", lambda: False)
    monkeypatch.setitem(config.ENV, "SUBHUB_TOKEN_DISCLOSURE", "masked")
    h = _H()
    st.handle(h, "/api/settings/access_token", "GET", {}, {})
    assert h.code == 200
    assert h.obj["token"] == ""
    assert h.obj["masked_only"] is True
    assert h.obj["masked"].endswith("cdef") and h.obj["masked"].startswith("*")


def test_token_plaintext_by_default(monkeypatch):
    from api import settings as st
    from core import accesstoken
    monkeypatch.setattr(st, "_token_disclosure_allowed", lambda h: True)
    monkeypatch.setattr(accesstoken, "get_token", lambda: "0123456789abcdef")
    monkeypatch.setattr(accesstoken, "env_locked", lambda: False)
    monkeypatch.setitem(config.ENV, "SUBHUB_TOKEN_DISCLOSURE", "")
    h = _H()
    st.handle(h, "/api/settings/access_token", "GET", {}, {})
    assert h.obj["token"] == "0123456789abcdef"
    assert h.obj["masked_only"] is False


def test_settings_has_no_raw_exception_text():
    src = open(os.path.join(APP_DIR, "api", "settings.py"), encoding="utf-8").read()
    assert '"error": str(e)' not in src
    assert "safe_err" in src


# ── B4-P0-1 / B4-P2-1：app.py 鉴权 ───────────────────────────────────────
def test_unix_requires_token_by_default(monkeypatch):
    import app as appmod
    monkeypatch.setitem(appmod.config.ENV, "SUBHUB_UNIX_REQUIRE_TOKEN", "1")
    assert appmod._unix_requires_token() is True
    monkeypatch.setitem(appmod.config.ENV, "SUBHUB_UNIX_REQUIRE_TOKEN", "0")
    assert appmod._unix_requires_token() is False


def test_token_eq_constant_time():
    import app as appmod
    assert appmod._token_eq("abc", "abc") is True
    assert appmod._token_eq("abc", "abd") is False
    assert appmod._token_eq("", "abc") is False
    assert appmod._token_eq(None, "abc") is False


def test_req_authed_unix_needs_token():
    import app as appmod
    # unix 连接不再走「本机恒放行」
    assert appmod._req_authed(("", ""), {}, "tk", unix=True) is False
    assert appmod._req_authed(("", ""), {"X-SubHub-Token": "tk"}, "tk", unix=True) is True
    # 普通 TCP 本机仍然免令牌
    assert appmod._req_authed(("127.0.0.1", 1), {}, "tk", unix=False) is True


def test_mgmt_allowed_unix_needs_token():
    import app as appmod
    assert appmod._mgmt_allowed(("", ""), {}, "tk", unix=True) is False
    assert appmod._mgmt_allowed(("", ""), {"X-SubHub-Token": "tk"}, "tk", unix=True) is True


def test_health_is_public_read_probe():
    """R4-P0-1 收紧 unix 网关后，/api/health 必须仍免鉴权（应用中心/网关经 app.sock 探活）。"""
    import app as appmod
    assert "/api/health" in appmod._PUBLIC_API_PATHS
    src = open(os.path.join(APP_DIR, "app.py"), encoding="utf-8").read()
    assert 'path not in _PUBLIC_API_PATHS' in src
    # 只豁免 health，其它 /api/* 读路径仍走 _req_authed
    assert appmod._PUBLIC_API_PATHS == frozenset({"/api/health"})


def test_app_source_uses_unix_gate_and_hmac():
    src = open(os.path.join(APP_DIR, "app.py"), encoding="utf-8").read()
    assert "import hmac" in src
    assert "hmac.compare_digest" in src
    assert "_unix = bool(_is_unix_conn(self)) and _unix_requires_token()" in src


# ── B4-P1-6：build_clean 排除清单 ────────────────────────────────────────
@pytest.mark.parametrize("name", ["x.login.json", ".env.bak", ".env.local", "a.crt", "a.cer"])
def test_build_clean_excludes_sensitive_names(bc, name):
    assert bc.exclusion_reason("app/" + name) != ""


def test_build_clean_keeps_env_example(bc):
    assert bc.exclusion_reason("app/.env.example") == ""


def test_build_clean_forbidden_has_cert(bc):
    assert "*.crt" in bc.FORBIDDEN_IN_ARTIFACT
    assert "*.cer" in bc.FORBIDDEN_IN_ARTIFACT


# ── B4-P2-6/7：downloads / reap 脱敏 ─────────────────────────────────────
def test_downloads_and_reap_use_safe_err():
    for rel in ("api/downloads.py", "api/reap.py"):
        src = open(os.path.join(APP_DIR, rel), encoding="utf-8").read()
        assert "safe_err" in src, rel
        assert '"error": str(e)' not in src, rel

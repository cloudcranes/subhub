"""v2.24.1 Phase11b 打包净化回归测试。

覆盖：
  - build_clean.select_files() 排除 .env/token/cookie/db/log/cache/tests/data，
    保留 app.py/manifest/static/.env.example；
  - build_clean.check() 对缺失 .env.example 的树返回失败；
  - 真实 fpk/app/.env.example 不含 TOKEN=/PASSWORD=/SECRET/公网 IP；
  - install_callback 从 .env.example 播种，不再复制 app 内开发 .env；
  - verify_artifact() 能识别产物中的 .env 泄漏。
"""
import importlib.util
import io
import os
import re
import tarfile
from pathlib import Path

APP_DIR = Path(__file__).resolve().parents[1]          # fpk/app
FPK_DIR = APP_DIR.parent                               # fpk
REPO = FPK_DIR.parent                                  # movies


def _load_build_clean():
    path = FPK_DIR / "build_clean.py"
    spec = importlib.util.spec_from_file_location("subhub_build_clean", str(path))
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


bc = _load_build_clean()


def _mk(p, data=b"x"):
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)


def _fake_tree(root):
    """构造一棵包含所有敏感项的假 fpk 树。"""
    # R4-D P2-14：版本号单一事实源 = app/core/version.py，manifest 与 index.html 的
    # `var V=` 必须与之一致，否则 build_clean.check() 直接判失败（见 _check_version_consistency）。
    _mk(root / "manifest", b"appname = subhub\nversion = 9.9.9\n")
    _mk(root / "cmd" / "install_callback", b"#!/bin/bash\n")
    _mk(root / "app" / "app.py", b"print(1)\n")
    _mk(root / "app" / ".env.example", b"PAN_XL=0\n")
    _mk(root / "app" / "core" / "version.py", b'VERSION = "9.9.9"\n')
    _mk(root / "app" / "static" / "index.html", b"<html><script>var V='9.9.9';</script></html>")
    # 必须排除的敏感/垃圾项
    _mk(root / "app" / ".env", b"SECRET=1\n")
    _mk(root / "app" / "pan123_token.json", b"{}")
    _mk(root / "app" / ".pan123_token.json", b"{}")
    _mk(root / "app" / "access_token.txt", b"t")
    _mk(root / "app" / "aliyun_token.json", b"{}")
    _mk(root / "app" / "jiaofu_cookies.json", b"{}")
    _mk(root / "app" / "subhub.db", b"db")
    _mk(root / "app" / "app.log", b"log")
    _mk(root / "app" / "app.log.lock", b"")
    _mk(root / "app" / "tests" / "test_x.py", b"def test_x(): pass\n")
    _mk(root / "app" / "data" / "cache.json", b"{}")
    _mk(root / "app" / "__pycache__" / "x.pyc", b"pyc")
    _mk(root / "app" / ".pytest_cache" / "v" / "cache", b"c")


def test_select_files_excludes_secrets_and_caches(tmp_path):
    _fake_tree(tmp_path)
    included, excluded = bc.select_files(str(tmp_path))
    inc = set(included)
    exc = set(excluded)

    for keep in ("manifest", "cmd/install_callback", "app/app.py",
                 "app/.env.example", "app/static/index.html"):
        assert keep in inc, keep
    # 文件级排除
    for drop in ("app/.env", "app/pan123_token.json", "app/.pan123_token.json",
                 "app/access_token.txt", "app/aliyun_token.json",
                 "app/jiaofu_cookies.json", "app/subhub.db", "app/app.log",
                 "app/app.log.lock"):
        assert drop in exc, drop
    # 目录级整目录排除（tests/data/__pycache__/.pytest_cache）
    for drop_dir in ("app/tests/", "app/data/", "app/__pycache__/",
                     "app/.pytest_cache/"):
        assert drop_dir in exc, drop_dir
    for p in ("app/tests/test_x.py", "app/data/cache.json",
              "app/__pycache__/x.pyc", "app/.pytest_cache/v/cache"):
        assert p not in inc, p
    # 入选清单自身不得含任何禁用项
    assert [p for p in included if bc.exclusion_reason(p)] == []


def test_check_ok_on_clean_tree_and_fails_without_seed(tmp_path):
    _fake_tree(tmp_path)
    rc, report = bc.check(str(tmp_path))
    assert rc == 0, report["problems"]
    assert not report["problems"]

    (tmp_path / "app" / ".env.example").unlink()
    rc2, report2 = bc.check(str(tmp_path))
    assert rc2 != 0
    assert any(".env.example" in p for p in report2["problems"])


def test_real_fpk_tree_passes_check():
    rc, report = bc.check(str(FPK_DIR))
    assert rc == 0, report["problems"]
    inc = set(report["included"])
    assert "app/.env.example" in inc
    assert "app/.env" not in inc
    assert "app/.pan123_token.json" not in inc
    assert "app/subhub.db" not in inc


def test_env_example_has_only_safe_defaults():
    import ipaddress
    from urllib.parse import urlparse
    text = (APP_DIR / ".env.example").read_text(encoding="utf-8")
    active = [ln.strip() for ln in text.splitlines()
              if ln.strip() and not ln.lstrip().startswith("#")]
    active_upper = "\n".join(active).upper()
    # 注释里的示例可以提到 KEY=；实际生效的默认行不得带任何凭据键
    for bad in ("TOKEN=", "PASSWORD=", "SECRET=", "COOKIE=", "APIKEY=", "API_KEY="):
        assert bad not in active_upper, bad
    # 不得出现非回环 IP/主机（与文件头「不得出现非回环主机」一致）
    ips = re.findall(r"\b(?:\d{1,3}\.){3}\d{1,3}\b", text)
    for ip in ips:
        assert ipaddress.ip_address(ip).is_loopback, ip
    for url in re.findall(r"https?://[^\s'\"<>]+", text):
        host = (urlparse(url).hostname or "").lower()
        assert host in ("127.0.0.1", "localhost", "::1"), url
    # 飞牛账号示例只能是占位符，不得写回真实用户名
    for user in re.findall(r"(?m)^\s*#?\s*FEINIU_USER=(.*)$", text):
        assert user.strip().lower() in ("", "your_user", "user",
                                        "your_username", "example"), user
    for key in ("PAN_TRANSFER_SOURCES=123", "PAN_XL=0",
                "SUBHUB_REQUIRE_AUTH=1", "SUBHUB_BIND=127.0.0.1"):
        assert key in text, key
    for tok in ("ARIA2_", "QBT_VPS_", "XUNLEI_", "CD2_OFFLINE_",
                "QBT_LOCAL_", "MAGNET_"):
        assert tok not in text, ".env.example 仍含 %s" % tok


def test_install_callback_seeds_from_env_example():
    text = (FPK_DIR / "cmd" / "install_callback").read_text(encoding="utf-8")
    assert ".env.example" in text
    # 不得再复制包内开发 .env
    assert 'cp -f "${APPDEST}/.env"' not in text
    # 兜底分支存在且不含真实密钥
    assert "SUBHUB_BIND=127.0.0.1" in text
    for bad in ("SECRET=", "PASSWORD="):
        assert bad not in text.upper()
    # 兜底 .env 不得再写入已拆除下载链路的旧键
    for tok in ("XUNLEI_LOCAL_", "XUNLEI_SPOOL", "CD2_OFFLINE_", "QBT_VPS_",
                "ARIA2_", "QBT_LOCAL_", "MAGNET_SEARCH_"):
        assert tok not in text, "install_callback 兜底仍含 %s" % tok


def _make_fpk(path, app_members):
    """把 app_members 打进 app.tgz，再放进外层 subhub.fpk。"""
    inner = io.BytesIO()
    with tarfile.open(fileobj=inner, mode="w:gz") as it:
        for name in app_members:
            data = b"x"
            ti = tarfile.TarInfo(name)
            ti.size = len(data)
            it.addfile(ti, io.BytesIO(data))
    payload = inner.getvalue()
    with tarfile.open(path, "w:gz") as ot:
        ti = tarfile.TarInfo("app.tgz")
        ti.size = len(payload)
        ot.addfile(ti, io.BytesIO(payload))


def test_verify_artifact_rejects_env_leak(tmp_path):
    dirty = tmp_path / "dirty.fpk"
    _make_fpk(dirty, [".env.example", "app.py", ".env"])
    try:
        bc.verify_artifact(str(dirty))
    except RuntimeError as e:
        assert ".env" in str(e)
    else:
        raise AssertionError("verify_artifact 未拦截 .env 泄漏")

    clean = tmp_path / "clean.fpk"
    _make_fpk(clean, [".env.example", "app.py", "static/index.html"])
    assert bc.verify_artifact(str(clean)) == 3


def test_verify_artifact_rejects_token_and_db(tmp_path):
    for bad in ("pan123_token.json", "subhub.db", "app.log",
                "__pycache__/a.pyc", "tests/test_x.py", "data/c.json"):
        p = tmp_path / ("bad_" + bad.replace("/", "_") + ".fpk")
        _make_fpk(p, [".env.example", "app.py", bad])
        try:
            bc.verify_artifact(str(p))
        except RuntimeError:
            pass
        else:
            raise AssertionError("verify_artifact 未拦截 %s" % bad)

"""R4 第二梯队：部署与生命周期可靠性（回归）。

覆盖 audit-20261213 的 R4-D P1-1/P1-3/P1-4/P1-5/P1-6/P1-7/P1-8/P1-9/P1-11/P1-12/P1-13
与 R4-D P2-14（版本号单一事实源）：

- `deploy_subhub.sh`：数据库备份改 python `sqlite3.backup` + `PRAGMA integrity_check`
  （失败即中止，不再 `cp` 热拷贝 + `|| true`）；在途任务统计改 python 且读失败不吞成 0；
  停服后确认端口释放；app/config 任一 rsync 失败都先回滚再起服；回滚后复核健康；
  PORT 解析剥行尾注释并校验区间。
- `cmd/main`：`restart` 不再吞 `stop_process` 失败；PORT 解析与部署脚本同口径。
- 五个生命周期回调：不再 `>/dev/null 2>&1 || true` 静默吞失败（写 install.log + 非 0 退出）；
  `upgrade_callback` 补幂等依赖安装。
- `build_clean.py --check`：无产物（CI 全新 checkout）时对 staging 副本做等效禁用断言
  （否则防泄露闸门在 CI 永不执行）；版本号一致性门（manifest / index.html 必须等于
  `app/core/version.py`）。
- `/api/health` 回 `version`；迅雷 UA 取 `core.version.VERSION`。
"""
import importlib.util
import os
import re

import pytest


HERE = os.path.dirname(os.path.abspath(__file__))
APP_DIR = os.path.normpath(os.path.join(HERE, ".."))
FPK_DIR = os.path.normpath(os.path.join(APP_DIR, ".."))


def _first_existing(*paths):
    for p in paths:
        if p and os.path.isfile(p):
            return p
    return None


def _load_build_clean():
    path = _first_existing(
        os.path.join(FPK_DIR, "build_clean.py"),
        os.path.join(APP_DIR, "build_clean.py"),
    )
    if not path:
        # R5-G-11：仓库文件缺失必须失败，skip 会让 CI 在门禁文件被删/移动后仍然常绿。
        pytest.fail("找不到 build_clean.py")
    spec = importlib.util.spec_from_file_location("build_clean_under_test", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="module")
def bc():
    return _load_build_clean()


def _read(path):
    with open(path, "r", encoding="utf-8", errors="replace") as f:
        return f.read()


def _cmd(name):
    p = _first_existing(os.path.join(FPK_DIR, "cmd", name))
    if not p:
        pytest.fail("找不到 cmd/%s" % name)
    return _read(p)


def _deploy_script():
    p = _first_existing(
        os.path.join(FPK_DIR, "..", "deploy_subhub.sh"),
        os.path.join(FPK_DIR, "deploy_subhub.sh"),
    )
    if not p:
        pytest.fail("找不到 deploy_subhub.sh")
    return _read(p)


# ── 版本号单一事实源 ───────────────────────────────────────────────────────
def test_health_reports_version():
    from api import runtime as rt
    from core import version

    h = rt.health()
    assert h.get("version") == version.VERSION


def test_qbt_client_referer_follows_configured_base(monkeypatch):
    """原迅雷 UA 用例随模块删除；同一诉求（不硬编码外部目标）由本机 qB 客户端承接：
    Referer 由 QBT_LOCAL_URL 推导，Cookie 只发往该基址。"""
    from core import config
    from services import qbt_local

    monkeypatch.setitem(config.ENV, "QBT_LOCAL_URL", "http://127.0.0.1:9999/")
    c = qbt_local._QbtClient(user="u", passwd="p")
    assert c.base == "http://127.0.0.1:9999"
    sent = {}

    class _Resp:
        status = 200

        def read(self):
            return b""

    class _Opener:
        def open(self, req, timeout=30):
            sent.update(dict(req.header_items()))
            return _Resp()

    c.opener = _Opener()
    c._open(qbt_local.urllib.request.Request(c.base + "/api/v2/app/version"))
    assert sent.get("Referer") == "http://127.0.0.1:9999/"


def test_build_clean_version_gate_ok_on_real_root(bc):
    assert bc._check_version_consistency(FPK_DIR) == []


def test_build_clean_version_gate_detects_manifest_and_index_drift(bc, tmp_path):
    root = tmp_path / "fpk"
    (root / "app" / "core").mkdir(parents=True)
    (root / "app" / "static").mkdir(parents=True)
    (root / "app" / "core" / "version.py").write_text('VERSION = "9.9.9"\n', encoding="utf-8")
    (root / "manifest").write_text("version = 1.2.3\n", encoding="utf-8")
    (root / "app" / "static" / "index.html").write_text("var V='1.2.3';\n", encoding="utf-8")

    probs = bc._check_version_consistency(str(root))
    joined = " | ".join(probs)
    assert "manifest" in joined
    assert "index.html" in joined

    # 全部对齐后必须无问题
    (root / "manifest").write_text("version = 9.9.9\n", encoding="utf-8")
    (root / "app" / "static" / "index.html").write_text("var V='9.9.9';\n", encoding="utf-8")
    assert bc._check_version_consistency(str(root)) == []


def test_build_clean_version_gate_requires_version_module(bc, tmp_path):
    root = tmp_path / "fpk"
    (root / "app" / "core").mkdir(parents=True)
    probs = bc._check_version_consistency(str(root))
    assert probs and "version.py" in probs[0]


# ── build_clean --check：无产物时的等效闸门 ───────────────────────────────
def _minimal_root(tmp_path, ver="9.9.9", with_forbidden=False):
    root = tmp_path / "fpk"
    (root / "app" / "core").mkdir(parents=True)
    (root / "app" / "static").mkdir(parents=True)
    (root / "cmd").mkdir(parents=True)
    (root / "manifest").write_text("version = %s\n" % ver, encoding="utf-8")
    (root / "app" / "app.py").write_text("print('x')\n", encoding="utf-8")
    (root / "app" / ".env.example").write_text("SUBHUB_REQUIRE_AUTH=1\n", encoding="utf-8")
    (root / "app" / "core" / "version.py").write_text('VERSION = "%s"\n' % ver, encoding="utf-8")
    (root / "app" / "static" / "index.html").write_text("var V='%s';\n" % ver, encoding="utf-8")
    (root / "cmd" / "install_callback").write_text("#!/bin/bash\nexit 0\n", encoding="utf-8")
    if with_forbidden:
        (root / "app" / ".env").write_text("SECRET=1\n", encoding="utf-8")
    return root


def test_check_runs_staging_gate_when_no_artifact(bc, tmp_path):
    root = _minimal_root(tmp_path)
    rc, report = bc.check(str(root), check_artifact=True)
    assert rc == 0, report["problems"]
    assert "staging" in report["artifact"]


def test_check_fails_when_forbidden_file_would_ship(bc, tmp_path, monkeypatch):
    root = _minimal_root(tmp_path, with_forbidden=True)
    orig = bc.exclusion_reason
    monkeypatch.setattr(
        bc, "exclusion_reason",
        lambda rel: None if rel == "app/.env" else orig(rel),
    )
    rc, report = bc.check(str(root), check_artifact=True)
    assert rc != 0
    joined = " | ".join(report["problems"])
    assert "app/.env" in joined


def test_verify_staging_catches_forbidden_on_real_tree(bc, monkeypatch):
    """真实源码树：放行 app/.env 后，staging 等效校验必须报错（证明闸门真的执行）。"""
    if not os.path.isfile(os.path.join(APP_DIR, ".env")):
        pytest.skip("源码树没有 app/.env")
    orig = bc.exclusion_reason
    monkeypatch.setattr(
        bc, "exclusion_reason",
        lambda rel: None if rel == "app/.env" else orig(rel),
    )
    with pytest.raises(Exception) as ei:
        bc._verify_staging(FPK_DIR)
    assert "app/.env" in str(ei.value)


# ── cmd/main ──────────────────────────────────────────────────────────────
def test_cmd_main_restart_checks_stop_result():
    txt = _cmd("main")
    m = re.search(r"restart\)\s*(.*?);;", txt, re.S)
    assert m, "找不到 restart 分支"
    body = m.group(1)
    assert "stop_process" in body
    assert "! stop_process" in body or "stop_process;" not in body
    assert "exit 1" in body


def test_cmd_main_port_parse_strips_comment():
    txt = _cmd("main")
    assert "s/#.*$//" in txt, "PORT 解析必须剥掉行尾注释"
    assert "export[[:space:]]+)?PORT" in txt or "export[[:space:]]+" in txt


# ── 生命周期回调：不再静默吞失败 ─────────────────────────────────────────
@pytest.mark.parametrize("name,action", [
    ("install_callback", "start"),
    ("upgrade_callback", "start"),
    ("config_callback", "restart"),
    ("upgrade_init", "stop"),
    ("uninstall_init", "stop"),
])
def test_callbacks_do_not_swallow_main_failure(name, action):
    txt = _cmd(name)
    assert re.search(r'cmd/main"\s+%s' % action, txt), "%s 未调用 cmd/main %s" % (name, action)
    assert not re.search(r'cmd/main"\s+%s[^\n]*\|\|\s*true' % action, txt), (
        "%s 仍在用 || true 吞掉 cmd/main %s 的失败" % (name, action)
    )
    assert "install.log" in txt, "%s 失败必须写 install.log" % name
    assert "exit 1" in txt, "%s 失败必须非 0 退出" % name


def test_upgrade_callback_reinstalls_requirements():
    txt = _cmd("upgrade_callback")
    assert "requirements.txt" in txt
    assert "pip install" in txt


# ── deploy_subhub.sh ──────────────────────────────────────────────────────
def test_deploy_script_uses_consistent_db_backup():
    txt = _deploy_script()
    assert "s.backup(d)" in txt, "必须用 python sqlite3.backup 做一致性备份"
    assert "PRAGMA integrity_check" in txt
    assert 'sqlite3 "$PKGVAR/subhub.db" ".backup' not in txt, "旧的 sqlite3 CLI 路径应已移除"


def test_deploy_script_drain_does_not_swallow_read_failure():
    txt = _deploy_script()
    assert "SELECT count(*) FROM job WHERE status=?" in txt
    # 读失败必须告警并放弃检查，不能 echo 0
    assert '|| echo 0' not in txt


def test_deploy_script_verifies_stop_and_rolls_back():
    txt = _deploy_script()
    assert '/dev/tcp/127.0.0.1/$PORT' in txt, "停服后必须确认端口释放"
    assert "_rollback_code()" in txt
    # config 分支失败也必须回滚 + 起服（不能把服务留在停机态）
    cfg = re.search(r"rsync -a \"\$\{EXC\[@\]\}\" \"\$FPK_DIR/config/\"(.*?)\nfi", txt, re.S)
    assert cfg and "_rollback_code" in cfg.group(1)
    # 回滚后必须复核健康
    assert txt.count("verify_health") >= 3


def test_deploy_script_port_parse_and_excludes():
    txt = _deploy_script()
    assert "s/#.*$//" in txt
    assert "65535" in txt
    for pat in (".env.*", "*.pem", "*.key", "id_rsa*", "*.bak", "*.crt"):
        assert "--exclude='%s'" % pat in txt, "缺少排除 %s" % pat

# -*- coding: utf-8 -*-
"""task-53 回归测试：A-26 / A-33 / A-34 / A-35 / A-37 / A-40（v2.23.1 P2 运维/输入修复）。"""
import os
import subprocess
import sys

import pytest

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
if APP_ROOT not in sys.path:
    sys.path.insert(0, APP_ROOT)


class _H:
    def __init__(self, addr=("127.0.0.1", 1000)):
        self.client_address = addr
        self.code = None
        self.obj = None

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


# ─────────────────────────── A-26 统一日志 ───────────────────────────
def test_log_interfaces_no_throw(monkeypatch, tmp_path):
    from core import log
    p = tmp_path / "unified.log"
    monkeypatch.setenv("SUBHUB_LOG", str(p))
    log.setup_logging(level="debug")
    # 四个级别 + append_raw 均不抛，且写入同一文件
    log.info("t.info", "hello")
    log.warn("t.warn", None, "warn-msg")
    log.debug("t.debug", "dbg")
    log.err("t.err", ValueError("boom"), "extra")
    log.append_raw("raw line without newline")
    txt = p.read_text(encoding="utf-8")
    assert "t.info" in txt and "warn-msg" in txt and "dbg" in txt
    assert "ValueError" in txt and "raw line without newline" in txt


def test_log_concurrent_writes_not_lost(monkeypatch, tmp_path):
    import threading
    from core import log
    p = tmp_path / "conc.log"
    monkeypatch.setenv("SUBHUB_LOG", str(p))
    log.setup_logging(level="debug")

    N_THREADS, PER = 4, 120

    def _w(tid):
        for i in range(PER):
            log.info("c%d" % tid, "line-%d-%d" % (tid, i))

    ts = [threading.Thread(target=_w, args=(t,)) for t in range(N_THREADS)]
    for t in ts:
        t.start()
    for t in ts:
        t.join()
    lines = [ln for ln in p.read_text(encoding="utf-8").splitlines() if ln.strip()]
    # 所有写入行都应存在（无相互覆盖/丢失）
    assert len(lines) >= N_THREADS * PER


def test_scheduler_and_strm_use_unified_log():
    import services.scheduler as sched
    import services.strm as strm
    # 旧的本地直写路径已移除，改为 core.log 统一入口
    assert not hasattr(sched, "_LOG_PATH")
    assert hasattr(sched, "_log")
    assert hasattr(strm, "log")


# ─────────────────────────── A-33 .env 注入与回滚 ───────────────────────────
def test_write_env_kv_rejects_newline(tmp_path):
    import api.settings as st
    envf = str(tmp_path / "e.env")
    with open(envf, "w", encoding="utf-8") as f:
        f.write("A=1\n")
    with pytest.raises(ValueError):
        st._write_env_kv(envf, {"B": "x\ny"})
    with pytest.raises(ValueError):
        st._write_env_kv(envf, {"B": "x\rNULy\x00"})


def test_validate_env_lines_detects_bad():
    import api.settings as st
    assert st._validate_env_lines(["A=1", "# comment", "", "B=2"]) is True
    with pytest.raises(ValueError):
        st._validate_env_lines(["A=1", "no_equals_line"])
    with pytest.raises(ValueError):
        st._validate_env_lines(["1BAD KEY=v"])


def test_settings_delete_rolls_back_on_failure(monkeypatch, tmp_path):
    import api.settings as st
    from core import config
    envf = str(tmp_path / ".env")
    with open(envf, "w", encoding="utf-8") as f:
        f.write("FOO=bar\nKEEP=1\n")
    monkeypatch.setenv("SUBHUB_ENV", envf)
    prev_foo = config.ENV.get("FOO")
    config.ENV["FOO"] = "bar"

    def _boom():
        raise RuntimeError("reload boom")

    monkeypatch.setattr(config, "reload", _boom)
    h = _H()
    try:
        assert st.handle(h, "/api/settings/delete", "POST", {}, {"keys": ["FOO"]}) is True
        code, obj = h.code, h.obj
        assert code == 200 and obj["ok"] is False and "回滚" in obj["error"]
        # 内存 ENV 已恢复，磁盘文本未变
        assert config.ENV.get("FOO") == "bar"
        assert open(envf, encoding="utf-8").read() == "FOO=bar\nKEEP=1\n"
    finally:
        if prev_foo is None:
            config.ENV.pop("FOO", None)
        else:
            config.ENV["FOO"] = prev_foo


# ─────────────────────────── A-34 reap scan/preview 异步 + 分页 ───────────────────────────
def test_reap_scan_async_and_result_pagination(fresh_db, monkeypatch):
    import time
    from api import reap
    out = "\n".join("row-%d" % i for i in range(10))

    def _fake(argv, timeout=1800):
        return {"ok": True, "out": out, "error": ""}

    monkeypatch.setattr(reap, "_run_migrate", _fake)
    h = _H()
    assert reap.handle(h, "/api/reap/scan", "POST", {}, {}) is True
    assert h.code == 200 and h.obj.get("async") and h.obj.get("job")
    jid = h.obj["job"]

    # 等后台线程写入结果
    h2 = _H()
    for _ in range(300):
        reap.handle(h2, "/api/reap/result", "GET", {"job": [str(jid)], "offset": ["0"], "limit": ["5"]}, {})
        if h2.obj and h2.obj.get("total", 0) >= 1:
            break
        time.sleep(0.01)
    assert h2.obj["total"] == 10 and len(h2.obj["lines"]) == 5
    # 分页：offset=8 limit=5 -> 只剩 2 行
    h3 = _H()
    reap.handle(h3, "/api/reap/result", "GET", {"job": [str(jid)], "offset": ["8"], "limit": ["5"]}, {})
    assert h3.obj["lines"] == ["row-8", "row-9"]


def test_reap_preview_async(fresh_db, monkeypatch):
    import time
    from api import reap

    def _fake(argv, timeout=1800):
        return {"ok": True, "out": "preview-1\npreview-2", "error": ""}

    monkeypatch.setattr(reap, "_run_migrate", _fake)
    h = _H()
    assert reap.handle(h, "/api/reap/preview", "POST", {}, {"min_age_days": 3}) is True
    assert h.code == 200 and h.obj.get("job")


def test_reap_scan_get_not_handled(fresh_db):
    from api import reap
    h = _H()
    assert reap.handle(h, "/api/reap/scan", "GET", {}, {}) is False


# ─────────────────────────── A-35 qbt_vps 路径/自检 ───────────────────────────
def test_qbt_abs_path_rejects_relative(monkeypatch):
    from services import qbt_vps
    from core import config
    # ENV（.env/默认）优先于 os.environ，直接改 ENV 确保命中相对路径分支
    monkeypatch.setitem(config.ENV, "QBT_VPS_DOWNLOAD_ROOT", "relative/root")
    monkeypatch.setenv("QBT_VPS_DOWNLOAD_ROOT", "relative/root")
    with pytest.raises(RuntimeError):
        qbt_vps._abs_path("QBT_VPS_DOWNLOAD_ROOT", "/opt/qbt/downloads")


def test_qbt_default_roots_consistent(monkeypatch):
    from services import qbt_vps
    monkeypatch.delenv("QBT_VPS_DOWNLOAD_ROOT", raising=False)
    monkeypatch.delenv("QBT_VPS_QBT_SAVE_ROOT", raising=False)
    script = qbt_vps._worker_remote_script(7, "magnet:?xt=urn:btih:x&dn=A B", "名称", "EMBY/_subhub_qbt/7")
    assert script.count("/opt/qbt/downloads") >= 2
    assert "/downloads " not in script.replace("/opt/qbt/downloads", "")


def test_qbt_test_ssh_timeout(monkeypatch):
    from services import qbt_vps
    # R2（task-60）：外连凭据默认已置空，需要连 SSH 的用例显式给出配置。
    from core import config
    monkeypatch.setitem(config.ENV, "QBT_VPS_SSH_HOST", "1.2.3.4")
    monkeypatch.setitem(config.ENV, "QBT_VPS_SSH_USER", "root")
    monkeypatch.setitem(config.ENV, "QBT_VPS_SSH_KEY", "/k/id_rsa")

    def _boom(*a, **kw):
        raise subprocess.TimeoutExpired(cmd="ssh", timeout=1)

    monkeypatch.setattr(qbt_vps.subprocess, "run", _boom)
    r = qbt_vps.test_ssh(timeout=1)
    assert r["ok"] is False and r.get("timeout") is True and "超时" in r["error"]


# ─────────────────────────── A-37 xunlei 拒绝 ed2k ───────────────────────────
def test_xunlei_magnet_rejects_ed2k():
    from api import xunlei
    h = _H()
    assert xunlei.handle(h, "/api/xunlei/magnet", "POST", {}, {"url": "ed2k://|file|x.mkv|100|ABC|/"}) is True
    assert h.code == 400 and "ed2k" in h.obj["error"].lower()


def test_xunlei_magnet_rejects_non_magnet():
    from api import xunlei
    h = _H()
    assert xunlei.handle(h, "/api/xunlei/magnet", "POST", {}, {"url": "http://example.com/x.torrent"}) is True
    assert h.code == 400


# ─────────────────────────── A-40 socket 超时 ───────────────────────────
def test_sock_timeout_default_and_override(monkeypatch):
    import app
    monkeypatch.delenv("SUBHUB_SOCK_TIMEOUT", raising=False)
    try:
        from core import config
        config.ENV.pop("SUBHUB_SOCK_TIMEOUT", None)
    except Exception:
        pass
    assert app._sock_timeout() == 30.0
    monkeypatch.setenv("SUBHUB_SOCK_TIMEOUT", "45")
    assert app._sock_timeout() == 45.0
    monkeypatch.setenv("SUBHUB_SOCK_TIMEOUT", "not-a-number")
    assert app._sock_timeout() == 30.0

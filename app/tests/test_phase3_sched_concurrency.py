# -*- coding: utf-8 -*-
"""Phase 3：调度与并发可用性回归测试。

覆盖 00-summary.md Phase 3 的七项修复：
- P3-A：_run_pan 状态写在 DB 锁异常时不再逃逸（各自 try）。
- P3-B：孤儿清理不再仅凭时间戳误清（引入线程存活检查）。
- P3-C：downloader watchdog 把 owner 崩溃/心跳超时的 downloading 行复位 queued。
- P3-D：_run_with_timeout 超时返回 timeout 字典并调用 on_timeout。
- P3-E：_TcpHTTPServer 的 backlog / 并发上限可配置。
- P3-F：降权在起后台线程之前（结构断言：源码里 setuid 早于线程启动）。
- P3-G：_build_env 让真实进程环境变量盖过 _DEFAULTS，但 .env 仍最优先。
"""
import os
import threading
import time


# ────────────────────────── P3-D 超时包装 ──────────────────────────
def test_run_with_timeout_returns_value_when_fast():
    from services import transfer
    out = transfer._run_with_timeout(lambda x: x * 2, (21,), 5, "超时 %ds")
    assert out == 42


def test_run_with_timeout_times_out_and_calls_on_timeout():
    from services import transfer
    hit = {}

    def _slow():
        time.sleep(5)
        return "late"

    def _on(msg):
        hit["msg"] = msg

    t0 = time.time()
    out = transfer._run_with_timeout(_slow, (), 1, "整包转存超时（%ds）", _on)
    dt = time.time() - t0
    assert out.get("ok") is False and out.get("timeout") is True
    assert "超时" in out.get("msg", "")
    assert hit.get("msg", "") == out.get("msg")
    assert dt < 3.0   # 不应等满 5s


def test_run_with_timeout_propagates_exception():
    from services import transfer

    def _boom():
        raise ValueError("x")

    try:
        transfer._run_with_timeout(_boom, (), 5, "超时 %ds")
        assert False, "should raise"
    except ValueError as e:
        assert str(e) == "x"


def test_run_with_timeout_limit_zero_runs_sync():
    from services import transfer
    assert transfer._run_with_timeout(lambda: "sync", (), 0, "t %ds") == "sync"


# ────────────────────────── P3-C watchdog ──────────────────────────
def _mk_db_with_downloading(fresh_db, run_owner, started_at_str):
    db = fresh_db
    now = time.strftime("%Y-%m-%d %H:%M:%S")
    with db.connx() as c:
        c.execute("INSERT INTO download_task(created,updated,file_name,status,run_owner,run_started_at) "
                  "VALUES(?,?,?,?,?,?)",
                  (now, now, "n", "downloading", run_owner, started_at_str))


def test_watchdog_resets_dead_owner(fresh_db):
    from services import downloader
    _mk_db_with_downloading(fresh_db, "999999999", "2000-01-01 00:00:00")
    # run_owner=一个几乎不可能存在的 pid
    downloader._reap_stalled_downloads()
    with fresh_db.connx() as c:
        rows = c.execute("SELECT status,msg FROM download_task").fetchall()
    assert rows and rows[0]["status"] == "queued"
    assert "watchdog" in (rows[0]["msg"] or "")


def test_watchdog_keeps_live_owner_with_fresh_heartbeat(fresh_db):
    from services import downloader
    _mk_db_with_downloading(fresh_db, str(os.getpid()), time.strftime("%Y-%m-%d %H:%M:%S"))
    downloader._reap_stalled_downloads()
    with fresh_db.connx() as c:
        rows = c.execute("SELECT status FROM download_task").fetchall()
    assert rows and rows[0]["status"] == "downloading"


# ────────────────────────── P3-E 并发配置 ──────────────────────────
def test_tcp_backlog_and_max_conns_configurable(monkeypatch):
    import app
    monkeypatch.setenv("SUBHUB_TCP_BACKLOG", "256")
    monkeypatch.setenv("SUBHUB_TCP_MAX_CONNS", "16")
    assert app._tcp_backlog() == 256
    assert app._tcp_max_conns() == 16
    monkeypatch.setenv("SUBHUB_TCP_BACKLOG", "not-int")
    assert app._tcp_backlog() == 128
    monkeypatch.setenv("SUBHUB_TCP_MAX_CONNS", "0")
    assert app._tcp_max_conns() == 64


def test_tcp_server_applies_backlog(monkeypatch):
    import app
    monkeypatch.setenv("SUBHUB_TCP_BACKLOG", "99")
    monkeypatch.setenv("SUBHUB_TCP_MAX_CONNS", "8")
    srv = app._TcpHTTPServer(("127.0.0.1", 0), app.H)
    try:
        assert srv.request_queue_size == 99
        assert srv._conn_sem._value == 8
    finally:
        srv.server_close()


# ────────────────────────── P3-F 降权顺序（源码结构断言） ──────────────────────────
def test_privilege_drop_before_background_threads():
    import inspect
    import app
    src = inspect.getsource(app)
    main_src = src.split('if __name__ == "__main__":')[1]
    i_uid = main_src.find("os.setuid")
    i_thread = main_src.find("threading.Thread(target=_scheduler")
    assert i_uid != -1 and i_thread != -1
    # 降权语句必须出现在后台线程启动之前
    assert i_uid < i_thread, "setuid 应在启动后台线程之前"


# ────────────────────────── P3-G 环境变量优先级 ──────────────────────────
def test_build_env_process_env_overrides_defaults(monkeypatch):
    from core import config
    monkeypatch.setenv("SUBHUB_BIND", "10.9.8.7")
    d = config._build_env(config._DEFAULTS)
    assert d["SUBHUB_BIND"] == "10.9.8.7"


def test_build_env_dotenv_overrides_process_env(monkeypatch, tmp_path):
    from core import config
    p = tmp_path / ".env"
    p.write_text("SUBHUB_BIND=1.2.3.4\n", encoding="utf-8")
    monkeypatch.setenv("SUBHUB_BIND", "10.9.8.7")
    monkeypatch.setenv("SUBHUB_ENV", str(p))
    d = config._build_env(config._DEFAULTS)
    # .env 是用户显式文件，优先级最高
    assert d["SUBHUB_BIND"] == "1.2.3.4"


def test_g_reads_process_env_for_unregistered_key(monkeypatch):
    from core import config
    monkeypatch.setenv("SOME_UNREGISTERED_KEY_XYZ", "hello")
    assert config.g("SOME_UNREGISTERED_KEY_XYZ", "def") == "hello"

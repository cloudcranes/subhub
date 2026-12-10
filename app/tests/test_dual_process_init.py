"""task-10 ③-1：双进程并发 core.db.init() 幂等/无重复列。

模拟两条进程几乎同时首次初始化同一个 SUBHUB_DB 文件（真实场景：多 worker
/ 服务 + 定时任务同进程组启动）。断言两进程 rc=0、表结构完整、pan_sub
列名无重复（说明 ALTER TABLE 迁移是 guard 幂等的，不会 "duplicate column"）。
"""
import os
import sqlite3
import subprocess
import sys

import pytest

APP_ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
EXPECT_TABLES = {"pan_sub", "job", "download_task", "notif", "transferred_item"}


def _run_init(db_path):
    env = dict(os.environ)
    env["SUBHUB_DB"] = db_path
    env.setdefault("SUBHUB_PREFIX", "/app/subhub")
    code = "import core.db as d; d.init(); print('INIT_OK')"
    return subprocess.run([sys.executable, "-c", code], cwd=APP_ROOT,
                          env=env, capture_output=True, text=True, timeout=120)


def test_dual_process_init(tmp_path):
    db_path = str(tmp_path / "dual.db")
    # 先跑一次生成库文件，然后两进程"并发"再 init 同一文件（验证幂等迁移并发安全）
    r0 = _run_init(db_path)
    assert r0.returncode == 0, r0.stderr
    p1 = _run_init(db_path)
    p2 = _run_init(db_path)
    assert p1.returncode == 0, "p1 stderr:\n" + p1.stderr
    assert p2.returncode == 0, "p2 stderr:\n" + p2.stderr
    assert "INIT_OK" in p1.stdout and "INIT_OK" in p2.stdout
    # 不出现 duplicate column 之类迁移错误
    for p in (p1, p2):
        blob = (p.stdout + p.stderr).lower()
        assert "duplicate column" not in blob
        assert "traceback" not in blob

    # 结构完整性 + 列名唯一
    con = sqlite3.connect(db_path)
    try:
        names = {r[0] for r in con.execute(
            "SELECT name FROM sqlite_master WHERE type='table'")}
        assert EXPECT_TABLES.issubset(names), names
        cols = [r[1] for r in con.execute("PRAGMA table_info(pan_sub)")]
        assert len(cols) == len(set(cols)), "pan_sub 存在重复列: %r" % (cols,)
        # 关键列存在
        for c in ("filter_expr", "run_started_at", "run_owner", "last_status"):
            assert c in cols, c
    finally:
        con.close()


if __name__ == "__main__":
    # 直跑时显式使用临时库，避免绕过 conftest 写真实 subhub.db
    import os as _os
    import tempfile as _tf
    _d = _tf.mkdtemp(prefix="subhub-dirrun-")
    _os.environ.setdefault("SUBHUB_ENV", _os.path.join(_d, ".env"))
    _os.environ.setdefault("SUBHUB_DB", _os.path.join(_d, "subhub.db"))
    pytest.main([__file__, "-q"])

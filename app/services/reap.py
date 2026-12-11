"""本地热缓存清理：在受控子进程中运行 migrate.py。"""
import os
import subprocess

from core.state import MIGRATE_PY


def available():
    """R4-D P1-9 / §6-9：migrate.py 通道是否可用（启动自检 + /api/runtime + 前端告警）。

    live 现状：.env 未设 MIGRATE_PY → _run_migrate 直接回 "migrate.py not found"，
    /api/reap/* 全部失败且无任何告警，用户只会看到「功能坏了」。
    只回布尔与原因，不回路径（避免把文件系统布局暴露给只读快照接口）。
    """
    py = MIGRATE_PY
    if not py:
        return {"ok": False, "reason": "MIGRATE_PY 未配置（.env 与环境变量均未设置）"}
    if not os.path.exists(py):
        return {"ok": False, "reason": "MIGRATE_PY 指向的文件不存在"}
    return {"ok": True, "reason": ""}


def _run_migrate(extra_args, timeout=900):
    """在受控子进程中运行 migrate.py，返回 {ok, rc, out}。"""
    import subprocess
    py = MIGRATE_PY
    if not os.path.exists(py):
        return {"ok": False, "error": "migrate.py not found: " + py}
    try:
        r = subprocess.run(["python3", py] + list(extra_args), cwd=os.path.dirname(py),
                           capture_output=True, text=True, timeout=timeout)
        out = (r.stdout or "") + (r.stderr or "")
        return {"ok": r.returncode == 0, "rc": r.returncode, "out": out[-6000:]}
    except Exception as e:
        return {"ok": False, "error": str(e)}

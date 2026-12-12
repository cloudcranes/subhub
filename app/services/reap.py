"""本地热缓存清理：在受控子进程中运行 migrate.py。"""
import os
import shutil
import subprocess

from core.state import MIGRATE_PY


def available():
    """R4-D P1-9 / §6-9：migrate.py 通道是否可用（启动自检 + /api/runtime + 前端告警）。

    live 现状：.env 未设 MIGRATE_PY → _run_migrate 直接回 "migrate.py not found"，
    /api/reap/* 全部失败且无任何告警，用户只会看到「功能坏了」。
    只回布尔与原因，不回路径（避免把文件系统布局暴露给只读快照接口）。
    R5-D-21：旧实现只查 exists——指向目录/不可读文件、或 PATH 里没有 python3 时仍报 ok:true，
    前端不显示告警，实际执行才失败。
    """
    py = MIGRATE_PY
    if not py:
        return {"ok": False, "reason": "MIGRATE_PY 未配置（.env 与环境变量均未设置）"}
    if not os.path.isfile(py):
        return {"ok": False, "reason": "MIGRATE_PY 指向的文件不存在或不是普通文件"}
    if not os.access(py, os.R_OK):
        return {"ok": False, "reason": "MIGRATE_PY 指向的文件不可读"}
    if not shutil.which("python3"):
        return {"ok": False, "reason": "找不到 python3 解释器（PATH 中无 python3）"}
    return {"ok": True, "reason": ""}


def _run_migrate(extra_args, timeout=900):
    """在受控子进程中运行 migrate.py，返回 {ok, rc, out}。"""
    py = MIGRATE_PY
    if not os.path.isfile(py):
        # R5-G-10：不回 MIGRATE_PY 的绝对路径（与 available() 的口径一致），路径只写日志。
        return {"ok": False, "error": "MIGRATE_PY 未配置或文件不存在"}
    if not shutil.which("python3"):
        return {"ok": False, "error": "找不到 python3 解释器（PATH 中无 python3）"}
    try:
        r = subprocess.run(["python3", py] + list(extra_args), cwd=os.path.dirname(py),
                           capture_output=True, text=True, timeout=timeout)
        out = (r.stdout or "") + (r.stderr or "")
        return {"ok": r.returncode == 0, "rc": r.returncode, "out": out[-6000:]}
    except Exception as e:
        return {"ok": False, "error": str(e)}

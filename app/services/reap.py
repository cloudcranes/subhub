"""本地热缓存清理：在受控子进程中运行 migrate.py。"""
import os
import subprocess

from core.state import MIGRATE_PY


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

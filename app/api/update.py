"""应用更新 API（2.38.0）。

GET  /api/update/status   当前版本 + 最近一次更新状态
GET  /api/update/check    检查 GitHub Release（?force=1 绕过 10 分钟缓存）
POST /api/update/install  下载并安装指定版本（后台执行，进度看 status）

路径已加入 app.py 的 _MGMT_PREFIXES：仅本机回环或持有效访问令牌可调用。
"""

from services import updater


def handle(h, path, method, q, body):
    if path == "/api/update/status" and method == "GET":
        h._json(200, updater.status())
        return True
    if path == "/api/update/check" and method == "GET":
        try:
            force = str((q.get("force") or [""])[0]).strip().lower() in ("1", "true", "yes")
        except Exception:
            force = False
        h._json(200, updater.check(force=force))
        return True
    if path == "/api/update/install" and method == "POST":
        ver = str((body or {}).get("version") or "").strip()
        h._json(200, updater.install(ver))
        return True
    return False

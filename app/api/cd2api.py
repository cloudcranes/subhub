"""CD2（CloudDrive2）管理 API：全部 /api/cd2/* 动作。

沿用原 app.py 中 H._cd2 的分派逻辑，改为模块函数 handle()。
"""

from integrations import cd2
from core import log
from core.errtext import safe_err


def _mgmt_denied(h):
    """A-01：handler 内兜底管理面鉴权（直接调用 handler、绕过 _dispatch 时）。"""
    try:
        from app import handler_mgmt_denied
        return handler_mgmt_denied(h)
    except Exception:
        # D4-P2：鉴权兜底异常时 fail-closed，避免异常路径绕过管理面。
        return True


def _audit(h, action, **kv):
    """A-24：破坏性/敏感操作审计日志（操作者 IP、动作、路径）。"""
    try:
        ca = getattr(h, "client_address", None)
        ip = ""
        if isinstance(ca, (tuple, list)):
            ip = str(ca[0] or "")
        elif ca:
            ip = str(ca)
        parts = ["ip=%s" % (ip or "-"), "action=%s" % action]
        for k, v in kv.items():
            parts.append("%s=%r" % (k, v))
        log.info("audit.cd2", " ".join(parts))
    except Exception:
        pass


def handle(h, path, method, q, body):
    if not path.startswith("/api/cd2/"):
        return False
    action = path[len("/api/cd2/"):]
    _WRITE_ACTIONS = {
        "backup/enable", "backup/restart", "offline/add", "offline/remove",
        "offline/clear", "offline/restart", "file/copy", "file/rename",
        "file/delete-permanent",
    }

    def g(k, d=""):
        return (q.get(k, [d])[0])

    def gi(k, d=0):
        try:
            return int(g(k, d))
        except Exception:
            return d

    def gb(k, d=False):
        return g(k, "1" if d else "0").lower() in ("1", "true", "yes", "on")

    try:
        if action in _WRITE_ACTIONS and method == "POST":
            if _mgmt_denied(h):
                h._json(403, {"ok": False, "error": "forbidden"})
                return True
            _audit(h, "cd2_" + action.replace("/", "_"))
        if action == "system":
            h._json(200, {"info": cd2.get_system_info(),
                          "mounts": cd2.get_mount_points().get("mounts", []),
                          "space": cd2.get_space_info("/"),
                          "tasks": cd2.get_all_tasks_count()})
            return True
        if action == "mounts":
            h._json(200, cd2.get_mount_points())
            return True
        if action == "space":
            h._json(200, cd2.get_space_info(g("path", "/")))
            return True
        if action == "cloudapis":
            h._json(200, cd2.get_cloud_apis())
            return True
        if action == "tasks":
            h._json(200, {"all": cd2.get_all_tasks_count(),
                          "download": cd2.get_download_list(),
                          "upload": cd2.get_upload_list(),
                          "copy": cd2.get_copy_tasks()})
            return True
        if action == "backups":
            h._json(200, cd2.backup_get_all())
            return True
        if action == "offline" and method == "GET":
            h._json(200, cd2.list_offline_all(g("cloud"), g("acc"), gi("page", 1), g("path")))
            return True
        if action == "offline/quota":
            h._json(200, cd2.offline_quota(g("cloud"), g("acc"), g("path")))
            return True
        if action == "file/search":
            h._json(200, cd2.search_files(g("path", "/"), g("kw"), gb("fuzzy")))
            return True
        if action == "file/detail":
            h._json(200, cd2.file_detail(g("path")))
            return True
        if action == "file/url":
            h._json(200, cd2.get_download_url(g("path"), gb("preview")))
            return True
        if action == "backup/enable" and method == "POST":
            h._json(200, cd2.backup_set_enabled(body.get("sourcePath", ""), bool(body.get("enabled"))))
            return True
        if action == "backup/restart" and method == "POST":
            h._json(200, cd2.backup_restart(body.get("sourcePath", "")))
            return True
        if action == "backup/status":
            h._json(200, cd2.backup_get_status(g("sourcePath", "")))
            return True
        if action == "offline/add" and method == "POST":
            h._json(200, cd2.add_offline(body.get("urls", ""), body.get("toFolder", "")))
            return True
        if action == "offline/remove" and method == "POST":
            h._json(200, cd2.remove_offline(body.get("cloud", ""), body.get("acc", ""),
                                            body.get("infoHashes") or [], body.get("path", ""),
                                            bool(body.get("deleteFiles"))))
            return True
        if action == "offline/clear" and method == "POST":
            h._json(200, cd2.clear_offline(body.get("cloud", ""), body.get("acc", ""),
                                           body.get("path", ""), bool(body.get("deleteFiles"))))
            return True
        if action == "offline/restart" and method == "POST":
            h._json(200, cd2.restart_offline(body.get("cloud", ""), body.get("acc", ""),
                                             body.get("infoHash", ""), body.get("url", ""),
                                             body.get("parentId", ""), body.get("path", "")))
            return True
        if action == "file/copy" and method == "POST":
            h._json(200, cd2.copy_file(body.get("paths") or [], body.get("dest", ""),
                                       int(body.get("conflict", 1))))
            return True
        if action == "file/rename" and method == "POST":
            pairs = body.get("pairs") or []
            h._json(200, cd2.rename_files([(p.get("path", ""), p.get("name", "")) for p in pairs]))
            return True
        if action == "file/delete-permanent" and method == "POST":
            # A-01：管理面鉴权（公网无令牌拒绝）
            if _mgmt_denied(h):
                h._json(403, {"ok": False, "error": "forbidden"})
                return True
            # A-24：永久删除不可恢复，必须显式二次确认
            if not (body.get("confirm") is True or str(body.get("confirm")).lower() in ("1", "true", "yes", "on")):
                h._json(200, {"ok": False, "error": "need confirm"})
                return True
            # A-01：范围校验——必须提供具体路径，禁止空/根目录
            p = str(body.get("path", "") or "").strip()
            if not p or p in ("/", "\\"):
                h._json(200, {"ok": False, "error": "invalid path"})
                return True
            # Phase4：永久删除必须限定在媒体库根目录下，避免删到挂载内其它任意路径。
            # 拒绝 "." / ".." / NUL（路径穿越），并要求前缀为 /123云盘/EMBY。
            if "\x00" in p:
                h._json(200, {"ok": False, "error": "invalid path"})
                return True
            _segs = [x for x in p.replace("\\", "/").split("/") if x and x != "."]
            if any(x == ".." for x in _segs):
                h._json(200, {"ok": False, "error": "invalid path：不允许 .. 路径穿越"})
                return True
            _normp = "/" + "/".join(_segs)
            _root = "/123云盘/EMBY"
            if not (_normp == _root or _normp.startswith(_root + "/")):
                h._json(200, {"ok": False, "error": "path 超出媒体库根目录范围"})
                return True
            _audit(h, "cd2_delete_permanent", path=p)
            h._json(200, cd2.delete_permanent(p))
            return True
        h._json(404, {"error": "unknown cd2 action " + str(action)})
        return True
    except Exception as e:
        h._json(500, {"error": safe_err(e)})
        return True

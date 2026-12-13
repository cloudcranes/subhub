# -*- coding: utf-8 -*-
"""B/C 组：QBT_LOCAL_* 配置与设置校验、磁力路由契约。

对应规格第 7 节 B1–B10、C1–C12。
"""
import threading

import pytest

import api.xunlei as xu
from core import config
from services import qbt_local

MAGNET = "magnet:?xt=urn:btih:" + "a" * 40
DISABLED_MSG = "磁力下载链路未启用（QBT_LOCAL_ENABLED=0）；请先在设置中启用本机 qBittorrent"


class _H:
    def __init__(self, addr=("127.0.0.1", 12345)):
        self.client_address = addr
        self.headers = {}
        self.last = None

    def _json(self, code, obj):
        self.last = (code, obj)
        return True


def _no_launch(*a, **k):
    raise AssertionError("不应创建任务")


def _quiet_legacy_modules(monkeypatch):
    """旧模块尚存在时屏蔽其本机迅雷 API 调用；实现完成后导入失败直接返回。"""
    try:
        from services import xunlei_local as xl
        from services import xunlei_trash as xt
    except ImportError:
        # 模块已删除：`from services import x` 可能抛 ModuleNotFoundError，也可能因
        # sys.modules 里残留同名条目而抛 ImportError: cannot import name ... from 'services'
        return
    monkeypatch.setattr(xl, "status", lambda: {"ok": True})
    monkeypatch.setattr(xl, "tasks", lambda: {"ok": True, "tasks": []})
    monkeypatch.setattr(xt, "stats", lambda: {"ok": True})


REMOVED_ROUTES = [("/api/xunlei/download", "POST"),
                  ("/api/xunlei/import", "POST"),
                  ("/api/xunlei/status", "GET"),
                  ("/api/xunlei/tasks", "GET"),
                  ("/api/xunlei/offline", "POST"),
                  ("/api/xunlei/trash", "GET"),
                  ("/api/xunlei/trash/clear", "POST")]


def _post(monkeypatch, tmp_path, key, value, h=None):
    from api import settings as st
    monkeypatch.setenv("SUBHUB_ENV", str(tmp_path / ".env"))
    h = h or _H()
    st.handle(h, "/api/settings", "POST", {}, {key: value})
    return h


# ---------------------------------------------------------------- B1
def test_qbt_local_defaults():
    assert config.g("QBT_LOCAL_ENABLED", "0") == "0"
    assert config.g("QBT_LOCAL_URL", "") == "http://192.168.1.170:8079"


# ---------------------------------------------------------------- B2
def test_qbt_local_enabled_semantics(monkeypatch):
    for raw, want in (("0", False), ("1", True), ("yes", False), ("", False)):
        monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", raw)
        assert qbt_local.enabled() is want, raw


# ---------------------------------------------------------------- B3
def test_qbt_local_required_config_lists_missing(monkeypatch):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", "1")
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_TRANSFER_DIR", "")
    assert qbt_local.check_required_config() == ["QBT_LOCAL_TRANSFER_DIR"]
    with pytest.raises(RuntimeError) as ei:
        qbt_local.require_config()
    msg = str(ei.value)
    assert "本机 qBittorrent 配置缺失：" in msg
    assert "QBT_LOCAL_TRANSFER_DIR" in msg
    assert "；请在设置页或 .env 中补齐后重试" in msg


# ---------------------------------------------------------------- B4
def test_settings_qbt_local_url_requires_http(monkeypatch, tmp_path):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_URL", "http://192.168.1.170:8079")
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_URL", "ftp://127.0.0.1:8079")
    assert h.last[0] == 200 and h.last[1]["ok"] is False
    assert h.last[1]["error"] == "字段 QBT_LOCAL_URL 必须以 http:// 或 https:// 开头"


# ---------------------------------------------------------------- B5
def test_settings_qbt_local_dirs_absolute(monkeypatch, tmp_path):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_TRANSFER_DIR", "")
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_TRANSFER_DIR", "transfer")
    assert h.last[0] == 200 and h.last[1]["ok"] is False
    assert h.last[1]["error"] == "字段 QBT_LOCAL_TRANSFER_DIR 必须为绝对路径（以 / 开头）"


# ---------------------------------------------------------------- B6
def test_settings_qbt_local_enabled_binary(monkeypatch, tmp_path):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", "0")
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_ENABLED", "yes")
    assert h.last[0] == 200 and h.last[1]["ok"] is False
    assert h.last[1]["error"] == "字段 QBT_LOCAL_ENABLED 只能是 0 或 1"


# ---------------------------------------------------------------- B7
def test_settings_qbt_local_poll_range(monkeypatch, tmp_path):
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_POLL", "5")
    h = _post(monkeypatch, tmp_path, "QBT_LOCAL_POLL", "1")
    assert h.last[0] == 200 and h.last[1]["ok"] is False
    assert h.last[1]["error"] == "字段 QBT_LOCAL_POLL 越界(2-300)"


# ---------------------------------------------------------------- B8
def test_settings_masks_qbt_local_pass(monkeypatch):
    from api import settings as st
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_PASS", "secret-value")
    h = _H()
    st.handle(h, "/api/settings", "GET", {}, {})
    obj = h.last[1]
    assert obj["QBT_LOCAL_PASS"] == "***"
    assert obj["QBT_LOCAL_URL"] == "http://192.168.1.170:8079"
    assert obj["QBT_LOCAL_ENABLED"] == "0"


# ---------------------------------------------------------------- B9
def test_settings_qbt_local_url_local_only(fresh_db, monkeypatch, tmp_path):
    # fresh_db：POST 放行路径会调 db.add_job("settings_save", ...) 记审计行，
    # 前序用例若删过库会抛 sqlite3.OperationalError: no such table: job
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_URL", "http://192.168.1.170:8079")
    h = _H(addr=("192.168.1.50", 5555))
    _post(monkeypatch, tmp_path, "QBT_LOCAL_URL", "http://192.168.1.170:8079", h=h)
    assert h.last[1]["ok"] is not False, "值未变化时应放行"
    h2 = _H(addr=("192.168.1.50", 5555))
    _post(monkeypatch, tmp_path, "QBT_LOCAL_URL", "http://192.168.1.60:8079", h=h2)
    assert h2.last[1]["ok"] is False
    assert h2.last[1]["error"] == (
        "字段 QBT_LOCAL_URL 仅本机回环可修改（当前来源非本机；如需调整请改 .env 后重启）")


# ---------------------------------------------------------------- B10
def test_legacy_env_keys_ignored(monkeypatch):
    """旧 .env 键仍存在时不报错、不影响磁力入口判定。"""
    from api import settings as st
    for k, v in (("ARIA2_VPS_ENABLED", "1"),
                 ("XUNLEI_LOCAL_DOWNLOAD_ENABLED", "1"),
                 ("QBT_VPS_ENABLED", "1"),
                 ("CD2_OFFLINE_ENABLED", "1")):
        monkeypatch.setitem(config.ENV, k, v)
    # 配置读取不因旧键报错（启动期走同一条读取路径）
    assert config.g("ARIA2_VPS_ENABLED") == "1"
    assert config.g("XUNLEI_LOCAL_DOWNLOAD_ENABLED") == "1"
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", "0")
    h = _H()
    st.handle(h, "/api/settings", "GET", {}, {})
    for k in ("ARIA2_VPS_ENABLED", "XUNLEI_LOCAL_DOWNLOAD_ENABLED",
              "QBT_VPS_ENABLED", "CD2_OFFLINE_ENABLED"):
        assert k in h.last[1]
    monkeypatch.setattr(xu, "_launch", _no_launch)
    h2 = _H()
    assert xu.handle(h2, "/api/xunlei/magnet", "POST", {}, {"url": MAGNET, "name": "n"}) is True
    assert h2.last[0] == 503
    assert h2.last[1]["error"] == DISABLED_MSG


# ---------------------------------------------------------------- C1–C7
@pytest.mark.parametrize("path,method", REMOVED_ROUTES)
def test_removed_routes_return_false(monkeypatch, path, method):
    _quiet_legacy_modules(monkeypatch)
    assert xu.handle(_H(), path, method, {}, {}) is False


def test_removed_routes_404(monkeypatch):
    """app 层：所有 API 组都不处理 → 落到 `{"error":"no route"}` 的 404。"""
    _quiet_legacy_modules(monkeypatch)
    for path, method in REMOVED_ROUTES:
        assert xu.handle(_H(), path, method, {}, {}) is False, path
    from api import downloads as dl
    assert dl.handle(_H(), "/api/downloads/fastlocal", "POST", {}, {}) is False
    try:
        import app as appmod
    except Exception as e:  # Windows 无 socketserver.UnixStreamServer，app.py 导不进来
        pytest.skip("app.py 无法在当前平台导入（其余断言已通过）：%s" % e)
    for path, method in REMOVED_ROUTES:
        handled = any(grp.handle(_H(), path, method, {}, {}) for grp in appmod._API_GROUPS)
        assert handled is False, "%s 仍被某个 API 组处理（app 层不会 404）" % path


# ---------------------------------------------------------------- C8
def test_magnet_route_disabled_no_job(monkeypatch):
    monkeypatch.setitem(xu.config.ENV, "QBT_LOCAL_ENABLED", "0")
    monkeypatch.setattr(xu, "_launch", _no_launch)
    monkeypatch.setattr(xu.db, "add_job",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不应建 job")))
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {},
                     {"url": MAGNET, "name": "n"}) is True
    assert h.last[0] == 503
    assert h.last[1]["ok"] is False
    assert h.last[1]["error"] == DISABLED_MSG


# ---------------------------------------------------------------- C9
def test_magnet_route_creates_magnet_job(monkeypatch):
    monkeypatch.setitem(xu.config.ENV, "QBT_LOCAL_ENABLED", "1")
    monkeypatch.setitem(xu.config.ENV, "QBT_LOCAL_TRANSFER_DIR", "/tmp/subhub-transfer")
    captured = {}

    def _launch(kind, target, dedup, runner):
        captured["kind"] = kind
        captured["runner"] = runner
        return 7, False

    monkeypatch.setattr(xu, "_launch", _launch)
    called = []
    monkeypatch.setattr(xu.magnet_download, "run_job",
                        lambda *a, **k: called.append((a, k)) or {"ok": True})
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {},
                     {"url": MAGNET, "name": "n", "category": "欧美剧"}) is True
    assert h.last[0] == 200
    assert h.last[1]["ok"] is True
    assert h.last[1]["mode"] == "qbt_local"
    # 手动磁力用 magnet_dl，与订阅磁力（kind=magnet）区分，任务页只对手动任务
    # 提供停止/重试；订阅子任务由订阅停止统一收口。
    assert captured["kind"] == "magnet_dl"
    captured["runner"](7, threading.Event())
    assert called and called[0][0][1] == MAGNET


# ---------------------------------------------------------------- C10 / C11
def test_magnet_route_rejects_ed2k(monkeypatch):
    monkeypatch.setitem(xu.config.ENV, "QBT_LOCAL_ENABLED", "1")
    monkeypatch.setattr(xu, "_launch", _no_launch)
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {},
                     {"url": "ed2k://|file|x|1|H|"}) is True
    assert h.last[0] == 400
    assert h.last[1]["error"] == "不支持 ed2k 链接，请提供 magnet 链接"


def test_magnet_route_rejects_non_magnet(monkeypatch):
    monkeypatch.setitem(xu.config.ENV, "QBT_LOCAL_ENABLED", "1")
    monkeypatch.setattr(xu, "_launch", _no_launch)
    h = _H()
    assert xu.handle(h, "/api/xunlei/magnet", "POST", {},
                     {"url": "https://example.com/a.torrent"}) is True
    assert h.last[0] == 400
    assert h.last[1]["error"] == "只支持 magnet 链接"


# ---------------------------------------------------------------- C12
def test_magnet_stop_sets_event(monkeypatch):
    ev = threading.Event()
    monkeypatch.setattr(xu, "_ACTIVE", {"k": {"job_id": 5, "event": ev}})
    h = _H()
    assert xu.handle(h, "/api/xunlei/stop", "POST", {}, {"job_id": 5}) is True
    assert h.last[0] == 200
    assert h.last[1] == {"ok": True, "job_id": 5, "cancelled": True}
    assert ev.is_set()


def test_magnet_stop_unknown_404(monkeypatch):
    monkeypatch.setattr(xu, "_ACTIVE", {})
    h = _H()
    assert xu.handle(h, "/api/xunlei/stop", "POST", {}, {"job_id": 404}) is True
    assert h.last[0] == 404
    assert h.last[1]["error"] == "未找到可取消的运行中任务"

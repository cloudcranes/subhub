"""库级整理 API 路由与 dry-run 约束。"""
import pytest

from api import library as libapi


class _H:
    def __init__(self):
        self.code = None
        self.obj = None
        self.body = None

    def _json(self, code, obj):
        self.code, self.obj = code, obj

    def _html(self, code, text, ctype=""):
        self.code, self.body = code, text


def _call(path, method="GET", q=None, body=None):
    h = _H()
    ret = libapi.handle(h, path, method, q or {}, body or {})
    return ret, h


def test_unknown_route_false(monkeypatch):
    assert _call("/api/library/nope")[0] is False
    monkeypatch.setattr(libapi.library_audit, "start_audit_job", lambda **k: 1)
    assert _call("/api/library/audit", "POST")[0] is True


def test_audit_cached(monkeypatch):
    monkeypatch.setattr(libapi.library_audit, "load_audit",
                        lambda: {"ok": True, "items": [{"id": "a", "category": "日番"}],
                                 "total": 1, "summary": {"total": 1}})
    ret, h = _call("/api/library/audit")
    assert ret is True and h.code == 200
    assert h.obj["items"][0]["id"] == "a"


def test_audit_empty_starts_job(monkeypatch):
    monkeypatch.setattr(libapi.library_audit, "load_audit", lambda: {})
    monkeypatch.setattr(libapi.library_audit, "start_audit_job", lambda **k: 77)
    ret, h = _call("/api/library/audit")
    assert ret is True and h.obj["running"] is True and h.obj["job"] == 77


def test_audit_export_csv(monkeypatch):
    monkeypatch.setattr(libapi.library_audit, "load_audit",
                        lambda: {"items": [{"id": "a", "category": "日番", "current_name": "X",
                                            "kind": "tv", "match": {"status": "matched"},
                                            "completion": {}, "issues": []}]})
    ret, h = _call("/api/library/audit/export", q={"format": ["csv"]})
    assert ret is True and h.code == 200
    assert "current_name" in h.body and "X" in h.body


def test_apply_dry_run_no_confirm(monkeypatch):
    seen = {}

    def fake_apply(ids, action_ids=None, dry_run=True, confirm=False):
        seen.update(ids=ids, dry_run=dry_run, confirm=confirm)
        return {"ok": True, "dry_run": True, "items": []}

    monkeypatch.setattr(libapi.library_apply, "apply_items", fake_apply)
    ret, h = _call("/api/library/audit/apply", "POST", body={"item_ids": ["a"], "dry_run": True})
    assert ret is True and h.obj["ok"] is True
    assert seen == {"ids": ["a"], "dry_run": True, "confirm": False}


def test_apply_write_requires_confirm():
    ret, h = _call("/api/library/audit/apply", "POST",
                   body={"item_ids": ["a"], "dry_run": False, "confirm": False})
    assert ret is True and h.code == 400


def test_apply_write_starts_job(monkeypatch):
    monkeypatch.setattr(libapi.library_apply, "start_apply_job",
                        lambda ids, action_ids=None, dry_run=True, confirm=False: 88)
    ret, h = _call("/api/library/audit/apply", "POST",
                   body={"item_ids": ["a"], "dry_run": False, "confirm": True})
    assert ret is True and h.obj["job"] == 88


def test_item_and_manifest_routes(monkeypatch):
    monkeypatch.setattr(libapi.library_audit, "load_audit",
                        lambda: {"items": [{"id": "a", "folder_id": "f"}]})
    ret, h = _call("/api/library/audit/item", q={"id": ["a"]})
    assert ret is True and h.obj["item"]["folder_id"] == "f"
    monkeypatch.setattr(libapi.library_apply, "MANIFEST_DIR", "/nonexistent")
    ret, h = _call("/api/library/manifests")
    assert ret is True and h.obj["manifests"] == []


def test_bp27_ai_suggest_csv_rejects_path_outside_data_dir(monkeypatch):
    """B-P2-7：AI_SUGGEST_CSV 指向 DATA_DIR 之外的路径应回退默认，不得任意落盘。"""
    from core import config as _cfg
    from services import library_apply
    # 指向越界路径
    monkeypatch.setitem(_cfg.ENV, "AI_SUGGEST_CSV", "/etc/evil.csv")
    # 不实际写盘：让 open 抛错走 fallback 分支，仅验证 target 被回退（不含 /etc）
    written = []
    import builtins
    real_open = builtins.open
    def _cap(p, *a, **k):
        written.append(str(p))
        raise IOError("denied")
    monkeypatch.setattr(builtins, "open", _cap)
    libapi._write_ai_csv([])
    monkeypatch.setattr(builtins, "open", real_open)
    # 所有尝试写入的路径都不得落在 /etc 下
    assert all(not w.startswith("/etc/") for w in written), written

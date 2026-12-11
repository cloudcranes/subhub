# -*- coding: utf-8 -*-
"""P0 安全/数据落点回归。

覆盖：
- P0-2 令牌下发闸门：unix 网关路径默认拒绝、回环 TCP 允许、
  SUBHUB_TOKEN_DISCLOSURE=local 恢复旧行为；/api/access_token 与 settings 双入口一致。
- P0-3 持久化目录：PERSIST_DIR/DATA_DIR/日志/令牌文件都不落在 APPDEST（HERE）。
- P0-4 数据库备份/完整性检查可用。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import app as appmod
from core import config, db, state, log, accesstoken


# ── P0-2 令牌下发闸门 ────────────────────────────────────────────────
class _H:
    def __init__(self, addr=("127.0.0.1", 1), unix=False):
        self.client_address = addr
        self.headers = {}
        self.is_unix = unix
        self.server = type("S", (), {"is_unix": unix})()

    def _json(self, code, obj):
        self.code = code
        self.obj = obj


def _set_disclosure(monkeypatch, val):
    monkeypatch.setitem(config.ENV, "SUBHUB_TOKEN_DISCLOSURE", val)
    monkeypatch.setenv("SUBHUB_TOKEN_DISCLOSURE", val)


def test_token_disclosure_loopback_default_allows_loopback_tcp(monkeypatch):
    _set_disclosure(monkeypatch, "loopback")
    h = _H(("127.0.0.1", 1), unix=False)
    assert appmod._token_disclosure_allowed(h, h.client_address, h.headers) is True


def test_token_disclosure_loopback_denies_unix_gateway(monkeypatch):
    _set_disclosure(monkeypatch, "loopback")
    h = _H(("", ""), unix=True)  # 网关 unix 连接：client_address 空
    assert appmod._token_disclosure_allowed(h, h.client_address, h.headers) is False


def test_token_disclosure_local_mode_restores_unix(monkeypatch):
    _set_disclosure(monkeypatch, "local")
    h = _H(("", ""), unix=True)
    assert appmod._token_disclosure_allowed(h, h.client_address, h.headers) is True


def test_token_disclosure_denies_remote(monkeypatch):
    _set_disclosure(monkeypatch, "loopback")
    h = _H(("8.8.8.8", 5), unix=False)
    assert appmod._token_disclosure_allowed(h, h.client_address, h.headers) is False


# ── P0-3 持久化目录不落 APPDEST ──────────────────────────────────────
def test_persist_dir_is_not_appdest():
    # 测试环境 conftest 已设 SUBHUB_ENV 到临时目录；PERSIST_DIR 应是它而不是 HERE
    assert os.path.abspath(state.PERSIST_DIR) != os.path.abspath(state.HERE)
    assert state.DATA_DIR.startswith(state.PERSIST_DIR)
    assert not state.DATA_DIR.startswith(os.path.join(state.HERE, "data"))


def test_log_path_not_under_appdest(monkeypatch):
    monkeypatch.delenv("SUBHUB_LOG", raising=False)
    p = log.log_path()
    assert not os.path.abspath(p).startswith(os.path.join(os.path.abspath(state.HERE), "")), p


def test_token_file_not_under_appdest():
    assert not os.path.abspath(accesstoken.TOKEN_FILE).startswith(
        os.path.join(os.path.abspath(state.HERE), ""))


def test_migrate_legacy_data_copies_missing(monkeypatch, tmp_path):
    src = tmp_path / "appdest" / "data"
    dst = tmp_path / "persist" / "data"
    src.mkdir(parents=True)
    (src / "library_overrides.json").write_text('{"a":1}', encoding="utf-8")
    sub = src / "library_manifests"
    sub.mkdir()
    (sub / "m1.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(state, "HERE", str(tmp_path / "appdest"))
    monkeypatch.setattr(state, "DATA_DIR", str(dst))
    state.migrate_legacy_data()
    assert (dst / "library_overrides.json").read_text(encoding="utf-8") == '{"a":1}'
    assert (dst / "library_manifests" / "m1.json").exists()


# ── P0-4 数据库备份 ──────────────────────────────────────────────────
def test_db_backup_and_integrity(fresh_db, tmp_path):
    fresh_db.add_job("pan_run", "t", "done", "ok")
    dest = str(tmp_path / "bk.db")
    res = fresh_db.backup(dest=dest)
    assert res["ok"] is True, res
    assert os.path.exists(dest) and res["bytes"] > 0
    assert res["integrity"] == "ok"
    assert fresh_db.integrity_check() == "ok"


def test_db_requires_explicit_path(monkeypatch):
    # 无 SUBHUB_DB 且无 SUBHUB_ENV → 拒绝回退 APPDEST，抛错
    monkeypatch.delenv("SUBHUB_DB", raising=False)
    monkeypatch.delenv("SUBHUB_ENV", raising=False)
    try:
        db._resolve_db_path()
    except RuntimeError as e:
        assert "SUBHUB_DB" in str(e)
    else:
        raise AssertionError("应抛 RuntimeError 而非静默回退")


def test_cp212_migrate_legacy_reruns_on_corrupt_target(monkeypatch, tmp_path):
    """C-P2-12：目标已存在但为半截（非法 JSON）时应重新原子迁移覆盖，而非永久跳过。"""
    src = tmp_path / "appdest" / "data"
    dst = tmp_path / "persist" / "data"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)
    (src / "library_overrides.json").write_text('{"good": true}', encoding="utf-8")
    # 目标已存在但是半截 JSON（模拟上次迁移中途被杀）
    (dst / "library_overrides.json").write_text('{"bad": ', encoding="utf-8")
    monkeypatch.setattr(state, "HERE", str(tmp_path / "appdest"))
    monkeypatch.setattr(state, "DATA_DIR", str(dst))
    state.migrate_legacy_data()
    # 被重新覆盖为完整内容，且不残留 .tmp
    assert (dst / "library_overrides.json").read_text(encoding="utf-8") == '{"good": true}'
    assert not (dst / "library_overrides.json.tmp").exists()

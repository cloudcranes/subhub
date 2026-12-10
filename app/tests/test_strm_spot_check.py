"""task-10 ③-3：整包转存 STRM 抽检 _strm_spot_check 故障注入。

验证 P2-11 的非阻断契约：无论 strm 计数是否增量、是否抛异常，函数都
不抛、等待有界（wait_s 可控），缺失/无增量仅经 log.err 记录。
"""
import pytest


@pytest.fixture()
def tr(monkeypatch):
    from services import transfer
    from services import strm as strm_mod
    return transfer, strm_mod


def test_spot_check_ok_increment(tr, monkeypatch):
    transfer, strm_mod = tr
    calls = []

    def _fake_err(tag, exc=None, extra=""):
        calls.append((tag, extra))

    monkeypatch.setattr(transfer.log, "err", _fake_err)
    monkeypatch.setattr(strm_mod, "_strm_count_for", lambda cat, name: 5)
    res = transfer._strm_spot_check("日番", "某剧", ["E01.mkv", "E02.mkv"],
                                    before=3, sample=2, wait_s=0.01)
    assert isinstance(res, dict)
    assert res["ok"] is True
    assert res["after"] == 5
    assert calls == []  # ok 不记录错误


def test_spot_check_no_increment_logs(tr, monkeypatch):
    transfer, strm_mod = tr
    calls = []

    def _fake_err(tag, exc=None, extra=""):
        calls.append((tag, extra))

    monkeypatch.setattr(transfer.log, "err", _fake_err)
    # 计数不变（无增量）→ 有界等待后 ok False，记录一次 err
    monkeypatch.setattr(strm_mod, "_strm_count_for", lambda cat, name: 7)
    res = transfer._strm_spot_check("日番", "某剧", ["E01.mkv"],
                                    before=7, sample=1, wait_s=0.01)
    assert isinstance(res, dict)
    assert res["ok"] is False
    assert len(calls) == 1 and calls[0][0] == "strm_spot_check"


def test_spot_check_exception_not_raise(tr, monkeypatch):
    transfer, strm_mod = tr
    calls = []

    def _fake_err(tag, exc=None, extra=""):
        calls.append(tag)

    def _boom(cat, name):
        raise RuntimeError("strm root unreachable")

    monkeypatch.setattr(transfer.log, "err", _fake_err)
    monkeypatch.setattr(strm_mod, "_strm_count_for", _boom)
    # 计数异常应被吞掉（after=before），函数不向外抛
    res = transfer._strm_spot_check("日番", "某剧", [], before=2, sample=1, wait_s=0.01)
    assert isinstance(res, dict)
    assert res["ok"] is False
    assert "strm_spot_check" in calls


def test_spot_check_bounded_wait(tr, monkeypatch):
    """确认 wait_s 生效：无增量时不会超过边界太久（不真实 sleep 1.5 循环）。"""
    import time as _t
    transfer, strm_mod = tr
    monkeypatch.setattr(transfer.log, "err", lambda *a, **k: None)
    monkeypatch.setattr(strm_mod, "_strm_count_for", lambda cat, name: 0)
    t0 = _t.time()
    transfer._strm_spot_check("日番", "某剧", [], before=0, sample=1, wait_s=0.01)
    assert _t.time() - t0 < 2.0


if __name__ == "__main__":
    # 直跑时显式使用临时库，避免绕过 conftest 写真实 subhub.db
    import os as _os
    import tempfile as _tf
    _d = _tf.mkdtemp(prefix="subhub-dirrun-")
    _os.environ.setdefault("SUBHUB_ENV", _os.path.join(_d, ".env"))
    _os.environ.setdefault("SUBHUB_DB", _os.path.join(_d, "subhub.db"))
    pytest.main([__file__, "-q"])

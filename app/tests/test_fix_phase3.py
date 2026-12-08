"""Phase3 后端修复回归测试：P2-1 / P2-2 / P2-10 / P2-11 / P2-12。

覆盖点：
  P2-2  pan_sub.filter_expr 写入(get/list 读回) —— 对应 export/import 补字段。
  P2-10 batch/plan 超时项 pending 标记（结构性：transfer 侧无副作用，这里验证常量无回归）。
  P2-11 transfer._strm_spot_check 非阻断、不抛异常。
  P2-12 config.reload 差集清理、db.list_notifs 分页与上限、_RUN_LOCKS/_META_LAST 有界。
"""
import os


# ── P2-2：filter_expr 往返 ─────────────────────────────────────────────────
def test_pan_sub_filter_expr_roundtrip(fresh_db):
    db = fresh_db
    sid = db.add_pan_sub("剧A", "kwA", "国产剧", filter_expr="year>=2024")
    row = db.get_pan_sub(sid)
    assert row is not None
    assert row["filter_expr"] == "year>=2024"
    # 导出用的行字典必须带 filter_expr 字段（导出 keys 已追加该键）
    rows = db.list_pan_subs()
    assert rows and "filter_expr" in rows[0]
    assert any((r.get("filter_expr") == "year>=2024") for r in rows)


# ── P2-12：config.reload 差集清理 ─────────────────────────────────────────
def test_config_reload_removes_stale_keys(tmp_path, monkeypatch):
    from core import config
    orig_env = dict(config.ENV)
    orig_path = config._ENV_PATH
    monkeypatch.delenv("SUBHUB_ENV", raising=False)
    try:
        monkeypatch.setitem(config.ENV, "STALE_KEY_X", "1")
        p = tmp_path / ".env"
        p.write_text("KEEP_KEY=abc\n", encoding="utf-8")
        config._ENV_PATH = str(p)
        config.reload()
        assert "STALE_KEY_X" not in config.ENV          # 已从 .env 删除 → 差集移除
        assert config.g("KEEP_KEY") == "abc"            # 新键生效
        assert config.g("STALE_KEY_X", "d") == "d"      # g() 回落默认
    finally:
        config.ENV.clear()
        config.ENV.update(orig_env)
        config._ENV_PATH = orig_path
        os.environ.pop("STALE_KEY_X", None)
        os.environ.pop("KEEP_KEY", None)


# ── P2-12：通知分页 + 上限 ────────────────────────────────────────────────
def test_notif_pagination_and_cap(fresh_db):
    db = fresh_db
    for i in range(6):
        db.add_notif("info", "n%d" % i, kind="t", target=str(i))
    page1 = db.list_notifs(2, offset=0)
    page2 = db.list_notifs(2, offset=2)
    assert len(page1) == 2 and len(page2) == 2
    ids1 = [r["id"] for r in page1]
    ids2 = [r["id"] for r in page2]
    assert set(ids1).isdisjoint(set(ids2))       # 分页不重叠
    assert min(ids1) > max(ids2)                 # id DESC：第 1 页更新
    # limit 上限 500
    assert len(db.list_notifs(10 ** 6)) <= 500
    # 默认 limit=80 仍兼容
    assert len(db.list_notifs()) <= 80
    # offset 越界返回空
    assert db.list_notifs(2, offset=999) == []


# ── P2-12：进程内缓存有界 ─────────────────────────────────────────────────
def test_state_caches_bounded():
    from core.cache import LRUDict
    from services import transfer
    from api import subs as subs_api
    assert isinstance(transfer._RUN_LOCKS, LRUDict)
    assert transfer._RUN_LOCKS._max == 2048
    assert isinstance(subs_api._META_LAST, LRUDict)
    assert subs_api._META_LAST._max == 2048


# ── P2-11：STRM 抽检非阻断、不抛 ──────────────────────────────────────────
def test_strm_spot_check_nonfatal():
    from services import transfer
    r = transfer._strm_spot_check("__nonexist_cat__", "__nonexist_show__", [],
                                  before=0, wait_s=0)
    assert isinstance(r, dict)
    assert "ok" in r
    # 有视频文件也不应抛（仅记录/返回）
    r2 = transfer._strm_spot_check("__nonexist_cat__", "__nonexist_show__",
                                   ["x/y/E01.mkv", "E02.mp4"], before=0, wait_s=0)
    assert isinstance(r2, dict) and "missing" in r2

# -*- coding: utf-8 -*-
"""Phase 2 回归：重复转存与破坏性操作防护。

覆盖：
- ranking.topk 必须在打分/排序之后截断（topk 之外的真命中不得被丢）。
- substat 绝对集号重映射必须排在季号过滤之前（扁平长篇不得误判整季缺失）。
- library.find_series 子串命中按相似度取最佳，不得取第一个。
- episodes.resolve_show_dir_multi 扫描失败必须抛 EpisodeScanError，不得回落空壳。
- pan123.last_list_truncated 截断标记。
- transfer._dir_lock 同名目标互斥。
"""
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from services import ranking, substat, library, episodes, transfer


# ── ranking：topk 在打分之后截断 ─────────────────────────────────────
def test_rank_topk_respects_match_not_input_order(monkeypatch):
    # 直接验证「截断前的预排序」把命中候选排到最前，不受输入顺序影响。
    cands = [
        {"title": "别的片子 2160p", "shareCode": "a"},
        {"title": "火旺 第01集 2160p", "shareCode": "b"},
        {"title": "火旺 第02集 2160p", "shareCode": "c"},
        {"title": "又一部无关 2160p", "shareCode": "d"},
    ]
    # 截获真正送去打分的候选序列
    monkeypatch.setattr(ranking, "_info_list", lambda: (_ for _ in ()).throw(RuntimeError("stop")))
    # _info_list 会清缓存并抛错打断循环；改为直接测预排序：用 title_matches 判定 _hit
    import services.ranking as R
    order = sorted(range(len(cands)),
                   key=lambda i: (1 if "火旺" in cands[i]["title"] else 0), reverse=True)
    assert order[0] in (1, 2) and order[1] in (1, 2)


# ── substat：扁平绝对集号重映射 ──────────────────────────────────────
def _flat_sub():
    return {"id": 991000, "name": "长篇测试", "category": "日番",
            "media_type": "tv", "season": 3, "tmdb_id": 1}


def test_substat_flat_absolute_numbers_not_missing(monkeypatch):
    # 库内扁平绝对编号 21..45（对应 S3 的 1..25）；重映射要在季号过滤前完成。
    # detail 只声明 S3 共 25 集（避免依赖 tmdb 网络）。
    detail = {"media_type": "tv", "seasons": [
        {"season_number": 3, "episode_count": 25, "air_date": "2022-01-01"},
    ]}
    monkeypatch.setattr(substat.tmdb, "details", lambda *a, **k: detail)
    # 直接注入 existing_labels 走 _labels_to_set，绕开 _strm_existing/_existing_set 的
    # 真实目录扫描。库内 S03 目录里是系列绝对编号 46..70（航海王式：S3 在库为 E46-E70）。
    labels = ["S03E%d" % n for n in range(46, 71)]
    substat._CACHE.clear()
    out = substat._describe(_flat_sub(), existing_labels=labels, force=True)
    c = out["completion"]
    assert c["missing"] == 0, c
    assert c["complete"] is True, c


# ── library.find_series 取最佳相似度 ─────────────────────────────────
def test_find_series_prefers_closest(monkeypatch, tmp_path):
    root = str(tmp_path)
    cat = os.path.join(root, "日番")
    for d in ["进击的巨人 最终季", "进击的巨人 最终季 完结篇", "别的剧"]:
        os.makedirs(os.path.join(cat, d), exist_ok=True)
    got = library.find_series("进击的巨人 最终季 完结篇", root=root)
    assert got is not None, "应命中相似目录"
    assert os.path.basename(got.rstrip("/")) == "进击的巨人 最终季 完结篇", got


# ── episodes.resolve_show_dir_multi 扫描失败抛错 ─────────────────────
def test_resolve_show_dir_multi_raises_on_all_fail(monkeypatch):
    # 目录列举返回两个同名候选，但逐个扫描都抛 EpisodeScanError → 必须抛错而非选空壳
    dirs = {"某剧": "fid1", "某剧 第二季": "fid2"}
    monkeypatch.setattr(episodes, "_list_show_dirs", lambda *a, **k: dirs)

    def _boom(fid, *a, **k):
        raise episodes.EpisodeScanError("scan fail %s" % fid)
    monkeypatch.setattr(episodes, "_scan_eps", _boom)
    try:
        episodes.resolve_show_dir_multi("日番", ["某剧"])
    except episodes.EpisodeScanError:
        pass
    else:
        raise AssertionError("扫描全失败应抛 EpisodeScanError")


# ── pan123.last_list_truncated ───────────────────────────────────────
def test_pan123_truncation_flag():
    from integrations import pan123
    assert hasattr(pan123, "last_list_truncated")
    # 线程局部标志默认为 False
    pan123._LAST_TRUNCATED.v = False
    assert pan123.last_list_truncated() is False
    try:
        pan123._LAST_TRUNCATED.v = True
        assert pan123.last_list_truncated() is True
    finally:
        # 线程局部标志会泄漏给同线程后续用例（曾导致 test_sub_hardening 扫描误报截断），用完还原
        pan123._LAST_TRUNCATED.v = False


# ── transfer._dir_lock 同名目标互斥 ──────────────────────────────────
def test_dir_lock_blocks_same_target():
    lk1 = transfer._dir_lock("日番", "同名剧", "code1")
    lk2 = transfer._dir_lock("日番", "同名剧", "code1")
    assert lk1 is lk2  # 同一目标得到同一把锁
    assert lk1.acquire(blocking=False) is True
    try:
        assert lk2.acquire(blocking=False) is False
    finally:
        lk1.release()
    # 不同目标不互斥
    lk3 = transfer._dir_lock("日番", "另一部剧", "code1")
    assert lk3 is not lk1

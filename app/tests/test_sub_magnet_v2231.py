"""task-88 / v2.30.0：订阅执行接入教父磁力最后兜底（services/sub_magnet.py）。

覆盖：规划（过滤/季匹配/去重/标签）、关闭与空结果返回 None、
执行（限额截断/成功失败统计/停止）、transfer 薄包装与无源钩子。
"""
import inspect

import pytest

from core import config, db
from integrations import jiaofu
from services import episodes, magnet_download, magnet_search, sub_magnet
from services import transfer as T


def _on(monkeypatch, val="1"):
    monkeypatch.setitem(config.ENV, "MAGNET_SEARCH_ENABLED", val)
    # 2.35.1：磁力补集要求本机 qBittorrent 执行端也已启用，避免预演承诺后执行必失败。
    monkeypatch.setattr(sub_magnet.qbt_local, "enabled", lambda: True)


def _item(title, magnet, ih, size=1_000_000, seeders=10):
    return {"title": title, "magnet": magnet, "info_hash": ih,
            "size_bytes": size, "size_text": "1MB", "seeders": seeders,
            "source": "jiaofu", "category": "教父"}


def _magnet(n):
    return "magnet:?xt=urn:btih:" + ("%040d" % n)


@pytest.fixture(autouse=True)
def _no_show_dir_lookup(monkeypatch):
    """plan_for_sub 会用 episodes.resolve_show_dir 定位 123 剧目录；单测里固定返回订阅名。"""
    monkeypatch.setattr(sub_magnet.episodes, "resolve_show_dir",
                        lambda category, name: (None, name))


@pytest.fixture(autouse=True)
def _no_tmdb_seasons(monkeypatch):
    """既有用例不依赖 TMDB；需要季集数的用例在用例体内重新 monkeypatch。"""
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {})


def _sub(**kw):
    base = {"id": 7, "name": "葬送的芙莉莲", "keyword": "葬送的芙莉莲",
            "category": "日番", "season": 1, "max_episodes_per_run": 0}
    base.update(kw)
    return base


# ---------------- plan_for_sub ----------------

def test_plan_filters_and_labels(monkeypatch):
    _on(monkeypatch)
    items = [
        _item("葬送的芙莉莲 S01E01 1080p.mkv", _magnet(1), "a" * 40, seeders=5),
        _item("葬送的芙莉莲 S01E01 2160p.mkv", _magnet(2), "b" * 40, seeders=99),
        _item("葬送的芙莉莲 S01E03 1080p.mkv", _magnet(3), "c" * 40, seeders=7),
        _item("葬送的芙莉莲 S01E04 1080p.nfo", _magnet(4), "d" * 40),   # 非视频
        _item("葬送的芙莉莲 S01E05 花絮.txt", _magnet(5), "e" * 40),    # 非视频
        _item("无关电影 2020.mkv", _magnet(6), "f" * 40),               # 无集号
        _item("葬送的芙莉莲 S02E01 1080p.mkv", _magnet(7), "9" * 40),   # 其它季
    ]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: {(1, 3)})
    p = sub_magnet.plan_for_sub(_sub(), apply=False)
    assert p and p["ok"] is True and p["dry"] is True and p["via"] == "magnet"
    # E01 去重优先 seeders 高；E03 已存在被排除；E04/E05 非视频排除；S02 排除
    assert p["missing"] == ["S01E01"]
    assert p["magnet"][0]["info_hash"] == "b" * 40
    assert p["missing_count"] == 1 and p["existing"] == ["S01E03"]
    assert "磁力源 · 教父 · 可补 1 集" == p["msg"]


def test_plan_msg_reports_actual_magnet_source(monkeypatch):
    _on(monkeypatch)
    it = _item("葬送的芙莉莲 S01E01 1080p.mkv", _magnet(1), "a" * 40)
    it["source"] = "nyaa"
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [it], "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(), apply=False)
    assert p and p["msg"] == "磁力源 · nyaa · 可补 1 集"


def test_plan_matches_requested_season(monkeypatch):
    _on(monkeypatch)
    items = [
        _item("雷霆 S02E01.mkv", _magnet(11), "a" * 40),
        _item("雷霆 S01E01.mkv", _magnet(12), "b" * 40),
    ]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(season=2), apply=False)
    assert p["covered"] == ["S02E01"]
    assert p["magnet"][0]["season"] == 2 and p["magnet"][0]["episode"] == 1


def test_plan_none_when_disabled(monkeypatch):
    _on(monkeypatch, "0")
    called = []
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: called.append(1) or {"ok": True, "items": []})
    assert sub_magnet.plan_for_sub(_sub()) is None
    assert called == []


def test_plan_none_when_no_items(monkeypatch):
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    monkeypatch.setattr(jiaofu, "search_magnets", lambda *a, **k: [])
    assert sub_magnet.plan_for_sub(_sub()) is None


def test_plan_none_when_search_fails(monkeypatch):
    _on(monkeypatch)

    def _boom(q, limit=50, season=0):
        raise RuntimeError("net down")

    monkeypatch.setattr(sub_magnet.magnet_search, "search", _boom)
    monkeypatch.setattr(jiaofu, "search_magnets", lambda *a, **k: [])
    assert sub_magnet.plan_for_sub(_sub()) is None


def test_plan_pack_covers_all_episodes(monkeypatch):
    """整季包：一个 magnet 含 16 集，同集多版本取最大，生成 name_map。"""
    _on(monkeypatch)
    files = []
    for e in range(1, 5):
        files.append({"name": "剧.S03E%02d.1080p.mkv" % e, "size_bytes": 900_000_000})
        files.append({"name": "剧.S03E%02d.1080p.mp4" % e, "size_bytes": 500_000_000})
    files.append({"name": "说明.txt", "size_bytes": 1024})
    it = _item("剧3[全4集]", _magnet(77), "7" * 40, size=3_600_000_000)
    it["files"] = files
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [it], "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(season=3), apply=False)
    assert p["covered"] == ["S03E01", "S03E02", "S03E03", "S03E04"]
    assert len(p["magnet"]) == 1
    g = p["magnet"][0]
    assert g["pack"] is True and len(g["files"]) == 4
    assert [f["src"] for f in g["files"]] == ["剧.S03E%02d.1080p.mkv" % e for e in range(1, 5)]
    assert all("S03E" in f["dst"] and f["dst"].endswith(".mkv") for f in g["files"])
    assert "说明.txt" not in [f["src"] for f in g["files"]]


def test_plan_pack_skips_existing_episodes(monkeypatch):
    _on(monkeypatch)
    it = _item("剧3", _magnet(78), "8" * 40)
    it["files"] = [{"name": "剧.S03E01.mkv", "size_bytes": 10},
                   {"name": "剧.S03E02.mkv", "size_bytes": 10}]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [it], "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: {(3, 1)})
    p = sub_magnet.plan_for_sub(_sub(season=3), apply=False)
    assert p["covered"] == ["S03E02"]
    assert [f["label"] for f in p["magnet"][0]["files"]] == ["S03E02"]


def test_plan_pack_ignores_other_season_files(monkeypatch):
    _on(monkeypatch)
    it = _item("合集", _magnet(79), "9" * 40)
    it["files"] = [{"name": "剧.S01E01.mkv", "size_bytes": 10},
                   {"name": "剧.S03E01.mkv", "size_bytes": 10}]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [it], "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(season=3), apply=False)
    assert p["covered"] == ["S03E01"]


# ---------------- apply_for_sub ----------------

def test_apply_truncates_and_counts(fresh_db, monkeypatch):
    _on(monkeypatch)
    items = [_item("剧 S01E0%d.mkv" % i, _magnet(20 + i), "%040d" % (20 + i)) for i in range(1, 5)]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    runs = []

    def _run(jid, magnet, title, cat, dry_run=False, cancel=None,
             show_dir=None, season=None, episode=None, name_map=None, pack=False):
        runs.append((jid, title))
        if "E02" in title:
            return {"ok": False, "error": "boom"}
        return {"ok": True}

    monkeypatch.setattr(sub_magnet.magnet_download, "run_job", _run)
    r = sub_magnet.apply_for_sub(_sub(max_episodes_per_run=3))
    assert r["via"] == "magnet" and r["moved_count"] == 2
    assert len(runs) == 3  # 截断到 3 集
    assert r["errors"] and r["errors"][0]["error"] == "boom"
    assert r["still_missing"] == ["S01E02", "S01E04"]
    # 2.35.1：部分成功不再让整轮失败；混合结果由 partial 表达。
    assert r["ok"] is True and r["partial"] is True


def test_apply_retries_alternate_after_dead_link(fresh_db, monkeypatch):
    _on(monkeypatch)
    primary = _item("葬送的芙莉莲 S01E01 1080p.mkv", _magnet(41), "4" * 40, seeders=99)
    alt = _item("葬送的芙莉莲 S01E01 720p.mkv", _magnet(42), "5" * 40, seeders=1)
    items = [primary, alt]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    runs = []

    def _run(jid, magnet, title, cat, dry_run=False, cancel=None,
             show_dir=None, season=None, episode=None, name_map=None, pack=False):
        runs.append(magnet)
        if magnet == primary["magnet"]:
            return {"ok": False, "dead": True,
                    "error": "qBittorrent 未在 120 秒内获取到磁力元数据（磁力可能已失效）"}
        return {"ok": True, "labels": ["S01E01"]}

    monkeypatch.setattr(sub_magnet.magnet_download, "run_job", _run)
    r = sub_magnet.apply_for_sub(_sub())
    assert runs == [primary["magnet"], alt["magnet"]]
    assert r["ok"] is True and r["moved_count"] == 1
    assert r["still_missing"] == []
    assert r["errors"] == []
    assert r["partial"] is False


def test_apply_dead_link_exhausts_candidates(fresh_db, monkeypatch):
    _on(monkeypatch)
    primary = _item("葬送的芙莉莲 S01E01 1080p.mkv", _magnet(51), "6" * 40, seeders=99)
    alt = _item("葬送的芙莉莲 S01E01 720p.mkv", _magnet(52), "7" * 40, seeders=1)
    items = [primary, alt]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    runs = []

    def _run(jid, magnet, title, cat, dry_run=False, cancel=None,
             show_dir=None, season=None, episode=None, name_map=None, pack=False):
        runs.append(magnet)
        return {"ok": False, "dead": True, "error": "无元数据"}

    monkeypatch.setattr(sub_magnet.magnet_download, "run_job", _run)
    r = sub_magnet.apply_for_sub(_sub())
    assert runs == [primary["magnet"], alt["magnet"]]
    assert r["ok"] is False
    assert r["still_missing"] == ["S01E01"]
    assert len(r["errors"]) == 2
    assert r["partial"] is False


def test_apply_stops_on_stopped(fresh_db, monkeypatch):
    _on(monkeypatch)
    items = [_item("剧 S01E0%d.mkv" % i, _magnet(30 + i), "%040d" % (30 + i)) for i in range(1, 4)]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    seen = []

    def _run(jid, magnet, title, cat, dry_run=False, cancel=None,
             show_dir=None, season=None, episode=None, name_map=None, pack=False):
        seen.append(title)
        return {"ok": True, "stopped": True}

    monkeypatch.setattr(sub_magnet.magnet_download, "run_job", _run)
    r = sub_magnet.apply_for_sub(_sub())
    assert len(seen) == 1  # 第一次 stopped 即停
    assert r["moved_count"] == 0 and "已停止" in r["msg"]


def test_apply_pack_passes_name_map(fresh_db, monkeypatch):
    _on(monkeypatch)
    it = _item("剧3", _magnet(88), "8" * 40)
    it["files"] = [{"name": "剧.S03E01.mkv", "size_bytes": 10},
                   {"name": "剧.S03E02.mkv", "size_bytes": 10}]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [it], "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    got = {}

    def _run(jid, magnet, title, cat, dry_run=False, cancel=None,
             show_dir=None, season=None, episode=None, name_map=None, pack=False):
        got.update({"pack": pack, "name_map": name_map, "show_dir": show_dir})
        return {"ok": True, "labels": ["S03E01", "S03E02"]}

    monkeypatch.setattr(sub_magnet.magnet_download, "run_job", _run)
    r = sub_magnet.apply_for_sub(_sub(season=3))
    assert got["pack"] is True and len(got["name_map"]) == 2
    assert got["show_dir"] == "葬送的芙莉莲"
    assert r["moved_count"] == 2 and r["ok"] is True
    assert r["still_missing"] == []


def test_apply_none_when_no_plan(monkeypatch):
    _on(monkeypatch, "0")
    assert sub_magnet.apply_for_sub(_sub()) is None


# ---------------- transfer 薄包装 / 无源钩子 ----------------

def test_transfer_magnet_plan_wrapper(monkeypatch):
    monkeypatch.setattr(sub_magnet, "plan_for_sub", lambda sub, apply=False: {"ok": True, "via": "magnet"})
    assert T._magnet_plan(_sub())["via"] == "magnet"

    def _boom(sub):
        raise RuntimeError("x")

    monkeypatch.setattr(sub_magnet, "plan_for_sub", _boom)
    assert T._magnet_plan(_sub()) is None


def test_transfer_magnet_apply_wrapper(monkeypatch):
    monkeypatch.setattr(
        sub_magnet, "apply_for_sub",
        lambda sub, job_id=None, cancel=None: {"ok": True, "via": "magnet"})
    assert T._magnet_apply(_sub(), 99)["ok"] is True


def test_no_source_hooks_installed():
    src_pc = inspect.getsource(T._plan_compute)
    # task-92：4 处 = 无 cands / 无 valid / 无 trees / trees 非空但本次无可补（cov 为空）
    assert src_pc.count("_magnet_plan(sub)") == 4
    src_ab = inspect.getsource(T._apply_best)
    # task-93：6 处 = 无 cands / 无 valid / 无 trees / no_reuse 提前返回 / moved==0 统一兜底 / no_episode 提前返回
    assert src_ab.count("_magnet_apply(sub, job_id)") == 6


class _FakePayload:
    def plan_payload(self, *a, **k):
        return {}


class _FakeDest:
    def candidates(self, sub):
        return []


class _FakeClouds:
    def __init__(self):
        self._p = _FakePayload()

    def dest(self):
        return _FakeDest()

    def get(self, name):
        return self._p


def test_plan_compute_calls_magnet_plan_when_no_source(monkeypatch):
    monkeypatch.setattr(T, "_quark_primary", lambda: False)
    monkeypatch.setattr(T, "_clouds", _FakeClouds())
    monkeypatch.setattr(T, "_xl_stage_trees", lambda *a, **k: ([], []))
    monkeypatch.setattr(T, "_source_advice", lambda kw: ("", {}))
    monkeypatch.setattr(T, "_chan_report", lambda *a, **k: {})
    sentinel = {"ok": True, "via": "magnet", "covered": ["S01E01"], "missing": ["S01E01"],
                "magnet": [{"title": "x"}], "msg": "磁力源 · 教父 · 可补 1 集"}
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or sentinel)
    out = T._plan_compute(_sub(), apply=False)
    assert out is sentinel and len(calls) == 1


def test_apply_best_calls_magnet_apply_when_no_source(monkeypatch):
    class _SubStat:
        def describe(self, sub):
            return {"completion": {}}

    monkeypatch.setattr(T, "_substat", _SubStat())
    monkeypatch.setattr(T, "_clouds", _FakeClouds())
    monkeypatch.setattr(T, "_try_cloud_fallbacks", lambda *a, **k: (None, None))
    monkeypatch.setattr(T, "_source_advice", lambda kw: ("", {}))
    monkeypatch.setattr(T, "_chan_report", lambda *a, **k: {})
    sentinel = {"ok": True, "via": "magnet", "moved": ["S01E01"], "moved_count": 1}
    calls = []
    monkeypatch.setattr(T, "_magnet_apply", lambda sub, jid: calls.append((sub, jid)) or sentinel)
    out = T._apply_best(_sub(), job_id=123)
    assert out is sentinel and calls and calls[0][1] == 123


# ---------------- task-92：分享链接存在但不可用时的磁力兜底 ----------------
class _Dest92:
    def __init__(self, group_res=None):
        self.group_res = group_res or {"moved": [], "no_reuse": 1,
                                       "no_reuse_labels": ["S01E01"], "skipped": []}

    def candidates(self, sub):
        return [{"shareCode": "s1", "title": "剧", "quality": "1080p", "channel": "123"}]

    def move_group(self, *a, **k):
        return dict(self.group_res)

    def save_group(self, *a, **k):
        return dict(self.group_res)


class _Clouds92:
    def __init__(self, group_res=None):
        self._d = _Dest92(group_res)

    def dest(self):
        return self._d

    def get(self, name):
        return _FakePayload()


def _patch_common92(monkeypatch, pz):
    import services.episodes as EP
    import services.ranking as RK

    class _SS:
        def describe(self, sub):
            return {"completion": {}}

    monkeypatch.setattr(T, "_substat", _SS())
    monkeypatch.setattr(T, "_quark_primary", lambda: False)
    monkeypatch.setattr(T, "_quark_enabled", lambda: False)
    monkeypatch.setattr(T, "_xl_enabled", lambda: False)
    monkeypatch.setattr(T, "_ali_enabled", lambda: False)
    monkeypatch.setattr(T, "is_cancelled", lambda *a, **k: False)
    monkeypatch.setattr(T, "_mark_non_episode_trees", lambda trees, rp, mt: trees)
    monkeypatch.setattr(RK, "rank_candidates",
                        lambda cands, topk=8, pref="quality", prefer_quality="2160p", query="":
                        ([{"shareCode": "s1", "title": "剧"}], [{"shareCode": "s1"}]))
    monkeypatch.setattr(EP, "plan_puzzle", lambda *a, **k: pz)
    monkeypatch.setattr(EP, "existing_episodes", lambda *a, **k: set())


def test_plan_compute_magnet_when_puzzle_covers_nothing(monkeypatch):
    """有候选、有有效 tree，但 plan_puzzle 认不出任何可补集 → 必须触发磁力 plan。"""
    pz = {"covered": [], "still_missing": [], "existing": [], "picks_by_share": []}
    _patch_common92(monkeypatch, pz)
    monkeypatch.setattr(T, "_clouds", _Clouds92())
    monkeypatch.setattr(T, "_preview_candidate",
                        lambda c, keep=False: ({"success": True, "tree": [
                            {"rel": "剧 S01E01.mkv", "name": "剧 S01E01.mkv", "isDir": False}],
                            "tmp_path": None}, "123"))
    sentinel = {"ok": True, "via": "magnet", "covered": ["S01E01"], "msg": "磁力源"}
    calls = []
    monkeypatch.setattr(T, "_magnet_plan", lambda sub: calls.append(sub) or sentinel)
    out = T._plan_compute(_sub(), apply=False)
    assert out is sentinel and len(calls) == 1


def test_apply_best_magnet_when_all_no_reuse(monkeypatch):
    """有 picks 但全部 save 失败（no_reuse），moved==0 → 必须触发磁力 apply。"""
    pz = {"covered": ["S01E01"], "still_missing": ["S01E01"], "existing": [],
          "picks_by_share": [{"shareCode": "s1", "picks": ["剧 S01E01.mkv"],
                              "episodes": ["S01E01"]}]}
    _patch_common92(monkeypatch, pz)
    monkeypatch.setattr(T, "_clouds", _Clouds92({"moved": [], "no_reuse": 1,
                                                 "no_reuse_labels": ["S01E01"], "skipped": []}))
    monkeypatch.setattr(T, "_preview_candidate",
                        lambda c, keep=True: ({"success": True, "tree": [
                            {"rel": "剧 S01E01.mkv", "name": "剧 S01E01.mkv", "isDir": False,
                             "size": 10}], "tmp_path": None}, "123"))
    sentinel = {"ok": True, "via": "magnet", "moved": ["S01E01"], "moved_count": 1}
    calls = []
    monkeypatch.setattr(T, "_magnet_apply", lambda sub, jid: calls.append((sub, jid)) or sentinel)
    out = T._apply_best(_sub(), job_id=77)
    assert out is sentinel and calls and calls[0][1] == 77


def test_apply_best_magnet_when_no_episode_recognized(monkeypatch):
    """trees 非空但 picks_by_share=[] 且 ex=[] → no_episode 提前返回前必须触发磁力 apply。"""
    pz = {"covered": [], "still_missing": [], "existing": [], "picks_by_share": []}
    _patch_common92(monkeypatch, pz)
    monkeypatch.setattr(T, "_clouds", _Clouds92())
    monkeypatch.setattr(T, "_preview_candidate",
                        lambda c, keep=True: ({"success": True, "tree": [
                            {"rel": "readme.txt", "name": "readme.txt", "isDir": False}],
                            "tmp_path": None}, "123"))
    sentinel = {"ok": True, "via": "magnet", "moved": ["S01E01"], "moved_count": 1}
    calls = []
    monkeypatch.setattr(T, "_magnet_apply", lambda sub, jid: calls.append((sub, jid)) or sentinel)
    out = T._apply_best(_sub(), job_id=None)
    assert out is sentinel and len(calls) == 1


def test_apply_best_magnet_when_transfer_yields_nothing(monkeypatch):
    """有 picks 但转存全部返回空（既非 no_reuse 也非无 picks），moved==0 → 统一兜底触发磁力。"""
    pz = {"covered": ["S01E01"], "still_missing": ["S01E01"], "existing": [],
          "picks_by_share": [{"shareCode": "s1", "picks": ["剧 S01E01.mkv"],
                              "episodes": ["S01E01"]}]}
    _patch_common92(monkeypatch, pz)
    monkeypatch.setattr(T, "_clouds", _Clouds92({"moved": [], "no_reuse": 0,
                                                 "no_reuse_labels": [], "skipped": []}))
    monkeypatch.setattr(T, "_preview_candidate",
                        lambda c, keep=True: ({"success": True, "tree": [
                            {"rel": "剧 S01E01.mkv", "name": "剧 S01E01.mkv", "isDir": False,
                             "size": 10}], "tmp_path": None}, "123"))
    sentinel = {"ok": True, "via": "magnet", "moved": ["S01E01"], "moved_count": 1}
    calls = []
    monkeypatch.setattr(T, "_magnet_apply", lambda sub, jid: calls.append((sub, jid)) or sentinel)
    out = T._apply_best(_sub(), job_id=88)
    assert out is sentinel and len(calls) == 1 and calls[0][1] == 88


def test_plan_respects_quality_cap(monkeypatch):
    """订阅 1080p 时不能选 2160p 整季包，避免 4K 大包占满 VPS 磁盘。"""
    _on(monkeypatch)
    files4k = [{"name": "剧.S01E%02d.2160p.mkv" % e, "size_bytes": 8_000_000_000}
               for e in range(1, 3)]
    files1080 = [{"name": "剧.S01E%02d.1080p.mkv" % e, "size_bytes": 2_000_000_000}
                for e in range(1, 3)]
    a = _item("剧[全2集].2160p.WEB-DL", _magnet(91), "a" * 40, size=16_000_000_000)
    a["files"] = files4k
    b = _item("剧[全2集].1080p.WEB-DL", _magnet(92), "b" * 40, size=4_000_000_000)
    b["files"] = files1080
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [a, b], "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(quality="1080p"), apply=False)
    assert p["covered"] == ["S01E01", "S01E02"]
    assert [g["info_hash"] for g in p["magnet"]] == ["b" * 40]


def test_item_season_keeps_season_zero():
    """D2-P2-10：特别篇 Season 0 不得被 `or` 吞成正片 S01。"""
    assert sub_magnet._item_season("剧 S00E01", 1) == 0
    assert sub_magnet._item_season("剧 S02E03", 1) == 2
    # 无季标记 → 回退传入的 season_no
    assert sub_magnet._item_season("剧 无季标记", 3) == 3


def test_label_sort_key_handles_large_episode():
    """D2-P2-11：集号 >=100 也能正确排序，不再固定 6 字符切片。"""
    labels = ["S01E100", "S01E9", "S01E02"]
    assert sorted(labels, key=sub_magnet._label_sort_key) == ["S01E02", "S01E9", "S01E100"]


# ---------------- 2.41.3 绝对集号自动换算 ----------------

_REAL_TMDB_SEASONS = sub_magnet._tmdb_seasons


def _ih(n):
    return "%040x" % n


def test_episode_remap_black_clover_absolute_single(monkeypatch):
    """黑色五叶草 S1=170：S02E181 → S02E11、S02E171 → S02E01；已存在 E01..E10。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {1: 170, 2: 26})
    items = [
        _item("黑色五叶草 Season 2 - 181 [1080p].mp4", _magnet(101), _ih(101)),
        _item("黑色五叶草 Season 2 - 171 [1080p].mp4", _magnet(102), _ih(102)),
    ]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes",
                        lambda c, n: {(2, e) for e in range(1, 11)})
    p = sub_magnet.plan_for_sub(_sub(season=2), apply=False)
    assert p["covered"] == ["S02E11"]
    assert p["magnet"][0]["season"] == 2 and p["magnet"][0]["episode"] == 11
    assert p["remapped"] == [{"from": "S02E181", "to": "S02E11"}]


def test_episode_remap_pack_frieren_absolute_files(monkeypatch):
    """葬送的芙莉莲 S1=28：整季包内 S02E29/S02E30 → S02E01/S02E02。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {1: 28, 2: 10})
    it = _item("芙莉莲 第二季 [29-38]", _magnet(103), _ih(103))
    it["files"] = [
        {"name": "[Nekomoe] Sousou no Frieren S02E29 1080p.mkv", "size_bytes": 100},
        {"name": "[Nekomoe] Sousou no Frieren S02E30 1080p.mkv", "size_bytes": 100},
    ]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [it], "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes",
                        lambda c, n: {(2, 1)})
    p = sub_magnet.plan_for_sub(_sub(season=2), apply=False)
    assert p["covered"] == ["S02E02"]
    g = p["magnet"][0]
    assert g["season"] == 2 and g["episode"] == 2
    assert [f["label"] for f in g["files"]] == ["S02E02"]
    assert g["files"][0]["src"].endswith("S02E30 1080p.mkv")
    assert "S02E02" in g["files"][0]["dst"] and "S02E30" not in g["files"][0]["dst"]
    assert {"from": "S02E30", "to": "S02E02"} in p["remapped"]


def test_episode_remap_normal_in_range_unchanged(monkeypatch):
    """正常季内集号（<= TMDB 该季集数）不得被误换算。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {1: 170, 2: 26})
    items = [_item("剧 S02E26.mkv", _magnet(104), _ih(104))]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(season=2), apply=False)
    assert p["covered"] == ["S02E26"]
    assert p["remapped"] == []


def test_episode_remap_without_tmdb_fail_open(monkeypatch):
    """TMDB 不可用（无季集数）时保持原集号，不抛错。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {})
    items = [_item("黑色五叶草 Season 2 - 181 [1080p].mp4", _magnet(105), _ih(105))]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(season=2), apply=False)
    assert p["covered"] == ["S02E181"]
    assert p["remapped"] == []


def test_episode_remap_library_absolute_convention_kept(monkeypatch):
    """库内同季已有绝对集号（超出 TMDB 季集数）时，按库习惯保留绝对编号。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {1: 170, 2: 26})
    items = [_item("黑色五叶草 Season 2 - 182 [1080p].mp4", _magnet(106), _ih(106))]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes",
                        lambda c, n: {(2, 181)})
    p = sub_magnet.plan_for_sub(_sub(season=2), apply=False)
    assert p["covered"] == ["S02E182"]
    assert p["remapped"] == []


def test_episode_gate_skips_unmappable_out_of_range(monkeypatch):
    """明显越界且无法换算的候选跳过，不静默生成 S02E39；合法候选照常补。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {1: 28, 2: 10})
    items = [
        _item("芙莉莲 S02E39.mkv", _magnet(107), _ih(107)),
        _item("芙莉莲 S02E29.mkv", _magnet(108), _ih(108)),
    ]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(season=2), apply=False)
    # S02E29 → S02E01 合法；S02E39 → 39-28=11 > 10 被闸门跳过
    assert p["covered"] == ["S02E01"]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [items[0]], "errors": []})
    assert sub_magnet.plan_for_sub(_sub(season=2), apply=False) is None


def test_episode_manual_offset_overrides_auto(monkeypatch):
    """订阅级 episode_offset 优先于 TMDB 自动换算。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {1: 170, 2: 26})
    items = [_item("黑色五叶草 Season 2 - 181 [1080p].mp4", _magnet(109), _ih(109))]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(season=2, episode_offset=-175), apply=False)
    assert p["covered"] == ["S02E06"]
    assert p["remapped"] == [{"from": "S02E181", "to": "S02E06"}]


def test_episode_manual_offset_without_tmdb(monkeypatch):
    """无 TMDB 数据时手动偏移仍可兜底；换算后 <=0 则跳过。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {})
    items = [_item("黑色五叶草 Season 2 - 181 [1080p].mp4", _magnet(110), _ih(110))]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": items, "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: set())
    p = sub_magnet.plan_for_sub(_sub(season=2, episode_offset=-170), apply=False)
    assert p["covered"] == ["S02E11"]
    assert sub_magnet.plan_for_sub(
        _sub(season=2, episode_offset=-200), apply=False) is None


def test_tmdb_seasons_parses_detail(monkeypatch):
    """_tmdb_seasons 只保留正季号且集数 >0 的季，异常 fail-open。"""
    from services import tmdb
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", _REAL_TMDB_SEASONS)
    monkeypatch.setattr(tmdb, "details", lambda title, media_type="tv", tmdb_id=0: {
        "seasons": [
            {"season_number": 0, "episode_count": 5},
            {"season_number": 1, "episode_count": 170},
            {"season_number": 2, "episode_count": 26},
            {"season_number": 3, "episode_count": 0},
        ]
    })
    assert sub_magnet._tmdb_seasons({"name": "黑色五叶草"}) == {1: 170, 2: 26}
    monkeypatch.setattr(tmdb, "details", lambda *a, **k: (_ for _ in ()).throw(RuntimeError("down")))
    assert sub_magnet._tmdb_seasons({"name": "黑色五叶草"}) == {}


def test_episode_remap_tmdb_merged_single_season_fallback(monkeypatch):
    """TMDB 合并单季（芙莉莲 S1=38）时，用库内前季最大集号(28)+总集数校验换算 29→1、38→10。"""
    _on(monkeypatch)
    monkeypatch.setattr(sub_magnet, "_tmdb_seasons", lambda sub: {1: 38})
    ex = {(1, e) for e in range(1, 29)} | {(2, e) for e in range(1, 9)}
    it = _item("芙莉莲 第二季 [29-38]", _magnet(111), _ih(111))
    it["files"] = [
        {"name": "[Airota] Sousou no Frieren [37] 1080p.mkv", "size_bytes": 100},
        {"name": "[Airota] Sousou no Frieren [38] 1080p.mkv", "size_bytes": 100},
    ]
    monkeypatch.setattr(sub_magnet.magnet_search, "search",
                        lambda q, limit=50, season=0: {"ok": True, "items": [it], "errors": []})
    monkeypatch.setattr(sub_magnet.episodes, "existing_episodes", lambda c, n: ex)
    p = sub_magnet.plan_for_sub(_sub(name="葬送的芙莉莲", season=2), apply=False)
    assert p["covered"] == ["S02E09", "S02E10"]
    assert [f["label"] for f in p["magnet"][0]["files"]] == ["S02E09", "S02E10"]
    assert all("S02E37" not in f["dst"] and "S02E38" not in f["dst"]
               for f in p["magnet"][0]["files"])
    assert {"from": "S02E37", "to": "S02E09"} in p["remapped"]
    assert {"from": "S02E38", "to": "S02E10"} in p["remapped"]


def test_episode_remap_merged_season_rejects_incomplete_prior(monkeypatch):
    """前季残缺（库内 S1 仅 1..10）时不得用合并季推断偏移，避免把 29 错换为 19。"""
    _on(monkeypatch)
    ex = {(1, e) for e in range(1, 11)} | {(2, e) for e in range(1, 10)}
    ep, remap_from, skipped = sub_magnet._normalize_episode(
        {"name": "剧", "season": 2}, 2, 29, {1: 38}, ex)
    assert ep == 29 and remap_from == 0 and skipped is False


def test_episode_merged_season_gate_out_of_total(monkeypatch):
    """合并季换算仍受总集数上限约束：39 超出 38 → 跳过。"""
    _on(monkeypatch)
    ex = {(1, e) for e in range(1, 29)} | {(2, e) for e in range(1, 11)}
    ep, remap_from, skipped = sub_magnet._normalize_episode(
        {"name": "剧", "season": 2}, 2, 39, {1: 38}, ex)
    assert ep == 39 and remap_from == 0 and skipped is True

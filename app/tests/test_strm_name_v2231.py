"""v2.31.36 strm 触发路径解析回归。

线上事故：订阅名「李熊猫」→ SmartStrm 收到 `/EMBY/国漫/李熊猫` → `Remote resource not found`
→ 生成 0 个 strm → SubHub 报「库内视频齐全但 strm 缺失，补齐失败」，fail_count 一路上涨。
修复：触发前把订阅名解析成库内真实目录名（「李熊猫 (2026)」）。
"""
import os

from integrations import pan
from services import strm


def _mk(root, cat, name):
    d = os.path.join(root, cat, name)
    os.makedirs(d, exist_ok=True)
    return d


def test_resolve_name_uses_local_strm_dir(tmp_path, monkeypatch):
    root = str(tmp_path)
    _mk(root, "国漫", "李熊猫 (2026)")
    monkeypatch.setitem(strm.config.ENV, "STRM_ROOT", root)
    assert strm.resolve_name("国漫", "李熊猫") == "李熊猫 (2026)"


def test_resolve_name_prefers_exact(tmp_path, monkeypatch):
    root = str(tmp_path)
    _mk(root, "日番", "死神")
    _mk(root, "日番", "死神少爷与黑女仆")
    monkeypatch.setitem(strm.config.ENV, "STRM_ROOT", root)
    assert strm.resolve_name("日番", "死神") == "死神"


def test_resolve_name_year_mismatch_not_matched(tmp_path, monkeypatch):
    root = str(tmp_path)
    _mk(root, "日番", "葬送的芙莉莲 (2023)")
    monkeypatch.setitem(strm.config.ENV, "STRM_ROOT", root)
    # 年份不同不能串（避免把 S2 的 strm 算到 S1 上）
    assert strm.resolve_name("日番", "葬送的芙莉莲 (2024)") is None


def test_resolve_name_falls_back_to_pan123(tmp_path, monkeypatch):
    monkeypatch.setitem(strm.config.ENV, "STRM_ROOT", str(tmp_path))  # 本地没有 strm 目录
    monkeypatch.setattr(strm, "_pick_name", strm._pick_name)

    class _P:
        @staticmethod
        def ensure_folder_path(pid, rel):
            return 111

        @staticmethod
        def _list_dir(cid):
            return [{"FileName": "李熊猫 (2026)", "Type": 1},
                    {"FileName": "其它剧", "Type": 1}]

    import integrations.pan123 as p123
    monkeypatch.setattr(p123, "ensure_folder_path", _P.ensure_folder_path, raising=False)
    monkeypatch.setattr(p123, "_list_dir", _P._list_dir, raising=False)
    assert strm.resolve_name("国漫", "李熊猫") == "李熊猫 (2026)"


def test_trigger_sends_resolved_path(tmp_path, monkeypatch):
    root = str(tmp_path)
    _mk(root, "国漫", "李熊猫 (2026)")
    monkeypatch.setitem(strm.config.ENV, "STRM_ROOT", root)
    seen = {}
    monkeypatch.setattr(pan, "ss_trigger_a_task", lambda p: seen.setdefault("path", p) or {"ok": True})
    strm.trigger("国漫", "李熊猫")
    assert seen["path"] == "/EMBY/国漫/李熊猫 (2026)"


def test_trigger_keeps_raw_name_when_unresolved(tmp_path, monkeypatch):
    monkeypatch.setitem(strm.config.ENV, "STRM_ROOT", str(tmp_path))
    monkeypatch.setattr(strm, "resolve_name", lambda c, n: None)
    seen = {}
    monkeypatch.setattr(pan, "ss_trigger_a_task", lambda p: seen.setdefault("path", p) or {"ok": True})
    strm.trigger("国漫", "某不存在剧")
    assert seen["path"] == "/EMBY/国漫/某不存在剧"


def test_strm_existing_parses_plain_e01_names(tmp_path, monkeypatch):
    """SmartStrm 沿用视频名的 strm（无 SxxExx）也要计入已有集数。"""
    from services import substat

    root = str(tmp_path)
    d = os.path.join(root, "国漫", "李熊猫 (2026)", "Season")
    os.makedirs(d, exist_ok=True)
    for ep in ("E01", "E02", "E03"):
        open(os.path.join(d, "李熊猫 %s 2160p.Panda.(mp4).strm" % ep), "w").close()
    open(os.path.join(d, "李熊猫 S01E04 2160p.MWeb.(mkv).strm"), "w").close()
    monkeypatch.setitem(substat.config.ENV, "STRM_ROOT", root)

    sub = {"name": "李熊猫", "keyword": "李熊猫", "category": "国漫", "media_type": "tv"}
    got = substat._strm_existing(sub, None)
    assert got == {(1, 1), (1, 2), (1, 3), (1, 4)}


def test_strm_existing_season_from_dir(tmp_path, monkeypatch):
    from services import substat

    root = str(tmp_path)
    d = os.path.join(root, "日番", "某剧 (2024)", "Season 2")
    os.makedirs(d, exist_ok=True)
    open(os.path.join(d, "某剧 E05 1080p.strm"), "w").close()
    monkeypatch.setitem(substat.config.ENV, "STRM_ROOT", root)

    sub = {"name": "某剧", "category": "日番", "media_type": "tv"}
    assert substat._strm_existing(sub, None) == {(2, 5)}

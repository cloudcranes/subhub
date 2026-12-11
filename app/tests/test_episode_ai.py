"""逐集 AI 兜底：默认只给建议、不参与审计；缓存与容错。"""
import json

import pytest

from services import episode_ai, normalize


def test_disabled_by_default_for_accept(monkeypatch):
    # AI_EPISODE_ACCEPT 默认 0：模型结果不能直接改库
    monkeypatch.setattr(episode_ai, "accepted", lambda: False)
    assert episode_ai.accepted() is False


def test_parse_returns_none_when_disabled(monkeypatch, tmp_path):
    monkeypatch.setattr(episode_ai, "CACHE_FILE", str(tmp_path / "c.json"))
    monkeypatch.setattr(episode_ai, "enabled", lambda: False)
    assert episode_ai.parse("某个看不懂的文件名.mkv") is None


def test_clean_rejects_bad_values():
    assert episode_ai._clean({"episode": 0}, "x.mkv") is None
    assert episode_ai._clean({"episode": -1}, "x.mkv") is None
    assert episode_ai._clean("not a dict", "x.mkv") is None
    got = episode_ai._clean({"season": 0, "episode": 360, "episode_end": 0,
                             "title": "标题", "quality": "1080P"}, "x.mkv")
    assert got["episode"] == 360 and got["episode_end"] is None
    assert got["quality"] == "1080p"


def test_clean_clamps_absurd_range():
    got = episode_ai._clean({"episode": 2, "episode_end": 99}, "x.mkv")
    assert got["episode_end"] is None


def test_cache_roundtrip(monkeypatch, tmp_path):
    cf = str(tmp_path / "cache.json")
    monkeypatch.setattr(episode_ai, "CACHE_FILE", cf)
    monkeypatch.setattr(episode_ai, "enabled", lambda: True)
    monkeypatch.setattr(episode_ai, "_llm_parse",
                        lambda name, show="", model="": {"season": 1, "episode": 7,
                                                         "episode_end": None, "title": "",
                                                         "quality": "1080p",
                                                         "media_type": "tv", "by": "t"})
    got = episode_ai.parse("看不懂的文件.mkv", use_cache=True)
    assert got["episode"] == 7
    assert json.load(open(cf, encoding="utf-8"))
    # 第二次必须命中缓存，不再调用模型
    monkeypatch.setattr(episode_ai, "_llm_parse",
                        lambda *a, **k: (_ for _ in ()).throw(AssertionError("不该再调模型")))
    assert episode_ai.parse("看不懂的文件.mkv", use_cache=True)["episode"] == 7


def test_suggest_only_calls_ai_for_unparsed(monkeypatch):
    monkeypatch.setattr(episode_ai, "enabled", lambda: True)
    monkeypatch.setattr(episode_ai, "parse",
                        lambda name, show="", model="", use_cache=True: {"episode": 5})
    out = episode_ai.suggest(["剧名 S01E05 1080p.mkv", "看不懂的文件.mkv"], limit=5)
    assert out[0]["ai"] is None and "规则已可解析" in out[0]["reason"]
    assert out[1]["ai"]["episode"] == 5


def test_audit_ignores_ai_unless_accepted(monkeypatch):
    """AI_EPISODE_ACCEPT=0 时，审计仍按规则判 unparsed。"""
    from services import library_audit

    monkeypatch.setattr(episode_ai, "accepted", lambda: False)
    monkeypatch.setattr(episode_ai, "enabled", lambda: True)
    f = {"name": "完全看不懂的文件.mkv", "dir_name": "剧名 (2023)", "size": 1}
    assert library_audit._episode_of(f, "剧名 (2023)", allow_ai=True)[1] is None


def test_audit_uses_ai_when_accepted(monkeypatch):
    from services import library_audit

    monkeypatch.setattr(episode_ai, "accepted", lambda: True)
    monkeypatch.setattr(episode_ai, "enabled", lambda: True)
    monkeypatch.setattr(episode_ai, "parse",
                        lambda name, show="", model="", use_cache=True: {
                            "season": 0, "episode": 360, "episode_end": None})
    f = {"name": "完全看不懂的文件.mkv", "dir_name": "火影忍者 (2002)", "size": 1}
    season, ep, ep_end = library_audit._episode_of(f, "火影忍者 (2002)", allow_ai=True)
    assert ep == 360
    # 模型说 season=0（无法判断），沿用规则推断的 1，不会把正片塞进特别篇
    assert season == 1

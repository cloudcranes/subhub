"""阶段 B：BTNull 第三源适配器（影子接入 + 降级 + 指标 + 连败告警）。

覆盖：
  1. 默认关闭；影子模式默认开；
  2. HTML 抽取只收 123/夸克直链，磁力/ED2K 一律忽略；
  3. 未配置站点根 / 抓取异常 / 解析为空 → 返回 [] 并计失败，不抛出；
  4. _btn_apply 影子模式只统计不合并；关闭时原样透传；提权模式按 shareCode 去重合并；
  5. 连续失败达阈值触发告警（并受冷却约束不重复刷）。
"""
import pytest

from core import config
from integrations import btnull
from services import transfer


@pytest.fixture()
def env(monkeypatch):
    """直接改 config.ENV，隔离真实 .env；用例结束自动还原。"""
    old = dict(config.ENV)
    config.ENV.clear()
    yield config.ENV
    config.ENV.clear()
    config.ENV.update(old)
    btnull._FAIL["consec"] = 0
    btnull._FAIL["last_alert_ts"] = 0


def test_default_off_and_shadow(env):
    assert btnull.enabled() is False
    assert btnull.shadow_mode() is True


def test_extract_only_pan_links(env):
    html = """
    <div>
      <a href="https://www.123pan.com/s/AbCdEf-1234">某剧 4K</a> 提取码：ab12
      <a href="https://pan.quark.cn/s/Qu4rkCode99">夸克版</a>
      <a href="magnet:?xt=urn:btih:deadbeef">磁力</a>
      <a href="ed2k://|file|x.mkv|1024|hash|/">电驴</a>
    </div>
    """
    links, ok = btnull._extract(html)
    assert ok is True
    pans = {(l["pan"], l["shareCode"]) for l in links}
    assert ("123", "AbCdEf-1234") in pans
    assert ("quark", "Qu4rkCode99") in pans
    # 磁力/电驴不出现
    assert all("magnet" not in l["url"].lower() and "ed2k" not in l["url"].lower() for l in links)
    # 提取码就近命中
    l123 = [l for l in links if l["pan"] == "123"][0]
    assert l123["receiveCode"] == "ab12"


def test_extract_empty_page(env):
    links, ok = btnull._extract("<html><body>无结果</body></html>")
    assert links == [] and ok is False


def test_search_disabled_returns_empty(env):
    assert btnull.search_links("某剧") == []


def test_search_no_base_degrades(env):
    env["BTNULL_ENABLE"] = "1"
    env.pop("BTNULL_BASE", None)
    assert btnull.search_links("某剧") == []  # 未配置站点根 → 降级


def test_search_fetch_error_degrades(env, monkeypatch):
    env["BTNULL_ENABLE"] = "1"
    # D3-P2：BTNULL_BASE 现在拒绝内网/回环，改用解析得到的公网地址，
    # 靠 monkeypatch._fetch 抛异常来模拟站点不可达。
    env["BTNULL_BASE"] = "https://example.com"
    env["BTNULL_TIMEOUT"] = "1"
    # 用会抛异常的 fetch 模拟站点不可达
    monkeypatch.setattr(btnull, "_is_private_host", lambda h: False)  # 桩掉 DNS 依赖（沙箱不可解析 example.com）
    monkeypatch.setattr(btnull, "_fetch", lambda url, t: (_ for _ in ()).throw(RuntimeError("boom")))
    assert btnull.search_links("某剧") == []
    assert btnull._FAIL["consec"] == 1


def test_shadow_apply_does_not_merge(env):
    env["BTNULL_ENABLE"] = "1"
    env["BTNULL_SHADOW"] = "1"
    base = [{"shareCode": "A1", "title": "已有"}]
    monkeypatch_links = [{"shareCode": "B2", "url": "u", "pwd": "", "note": "k"},
                         {"shareCode": "A1", "url": "u2", "pwd": "", "note": "dup"}]
    orig = btnull.search_links
    btnull.search_links = lambda kw, limit=None: monkeypatch_links
    try:
        out = transfer._btn_apply("k", list(base))
    finally:
        btnull.search_links = orig
    assert [c["shareCode"] for c in out] == ["A1"]  # 影子不合并


def test_promoted_apply_merges_dedup(env):
    env["BTNULL_ENABLE"] = "1"
    env["BTNULL_SHADOW"] = "0"
    base = [{"shareCode": "A1", "title": "已有"}]
    links = [{"shareCode": "B2", "url": "u", "pwd": "", "note": "k", "pan": "123"},
             {"shareCode": "A1", "url": "u2", "pwd": "", "note": "dup"}]
    orig = btnull.search_links
    btnull.search_links = lambda kw, limit=None: links
    try:
        out = transfer._btn_apply("k", list(base))
    finally:
        btnull.search_links = orig
    codes = [c["shareCode"] for c in out]
    assert "B2" in codes and codes.count("A1") == 1  # 提权且去重
    assert [c for c in out if c["shareCode"] == "B2"][0]["channel"] == "BTNull"


def test_disabled_apply_passthrough(env):
    base = [{"shareCode": "A1"}]
    assert transfer._btn_apply("k", list(base)) == base


def test_search_rejects_private_base(env, monkeypatch):
    env["BTNULL_ENABLE"] = "1"
    env["BTNULL_BASE"] = "http://127.0.0.1:1"
    assert btnull.search_links("某剧") == []


def test_search_rejects_metadata_ip(env, monkeypatch):
    env["BTNULL_ENABLE"] = "1"
    env["BTNULL_BASE"] = "http://169.254.169.254"
    assert btnull.search_links("某剧") == []


def test_consecutive_fail_alert(env, monkeypatch):
    env["BTNULL_ENABLE"] = "1"
    env["BTNULL_BASE"] = "https://example.com"
    env["BTNULL_ALERT_THRESHOLD"] = "2"
    env["BTNULL_ALERT_COOLDOWN"] = "3600"
    calls = []
    monkeypatch.setattr(btnull, "_is_private_host", lambda h: False)  # 桩掉 DNS 依赖（沙箱不可解析 example.com）
    monkeypatch.setattr(btnull, "_fetch", lambda url, t: (_ for _ in ()).throw(RuntimeError("boom")))
    monkeypatch.setattr(btnull, "_alert", lambda msg: calls.append(msg))
    btnull._FAIL["consec"] = 0
    btnull.search_links("a")   # consec=1 不告警
    btnull.search_links("b")   # consec=2 触发
    assert len(calls) == 1


def test_stats_shape(env):
    st = btnull.stats()
    assert set(["enabled", "shadow", "search_total", "parse_ok", "parse_fail",
                "links", "consec_fail", "ok_rate"]).issubset(st.keys())

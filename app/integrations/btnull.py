"""BTNull 第三源适配器（影子接入，默认关）。

定位（见 reports/designs/automation-system-review.md:37-39）：
  - BTNull 无公开 API，只能抓搜索结果页 HTML，选择器/结构易变，属"易碎源"。
  - 因此独立成模块 + `BTNULL_ENABLE` 开关，默认 off；开启后默认 **影子模式**
    （`BTNULL_SHADOW=1`，只统计命中率/有效率，不合并进候选池）。
  - 只解析网盘直链（123pan / 夸克），**绝不引入 magnet / ed2k 链接**。
  - 任何异常都降级为"该源无结果"（返回 []），绝不抛出打断聚合。
  - 指标：btn_search_total / btn_parse_ok / btn_parse_fail / btn_links，
    连续失败 btn_consec_fail 超阈值发一次告警（带冷却，避免刷屏）。

.env 键：
  BTNULL_ENABLE=0        总开关（0/1）
  BTNULL_SHADOW=1        影子模式（1=只统计不入队；0=提权后合并候选）
  BTNULL_BASE=           站点根 URL（必填，无默认，避免硬编码失效站点）
  BTNULL_SEARCH_PATH=/search?q={kw}
  BTNULL_TIMEOUT=12
  BTNULL_MAX=30
  BTNULL_ALERT_THRESHOLD=5   连续失败多少轮告警
  BTNULL_ALERT_COOLDOWN=3600 告警冷却秒数
"""
import re
import time
import urllib.parse
import ipaddress
import socket
import urllib.request

from core import config

# 只收网盘直链：123pan（分享码）与夸克（/s/<code>）。磁力/ED2K 一律忽略。
_123_RE = re.compile(r"https?://[^\s'\"<>]*(?:123\d*\.(?:com|cn)/s/|123pan\.cn/123pan/|123pan\.com/s/)([A-Za-z0-9_\-]{4,})")
_QUARK_RE = re.compile(r"https?://[^\s'\"<>]*pan\.quark\.cn/s/([A-Za-z0-9]{4,})")
_MAGNET_RE = re.compile(r"(?i)magnet:\?xt=|ed2k://")
_PWD_RE = re.compile(r"(?:提取码|密码|pwd)\s*[:：=]?\s*([A-Za-z0-9]{4})")

# 连续失败计数（进程内）。成功一次即清零。
_FAIL = {"consec": 0, "last_alert_ts": 0}


def enabled():
    return str(config.g("BTNULL_ENABLE", "0")).strip().lower() in ("1", "true", "yes", "on")


def shadow_mode():
    """影子模式：默认开。只有显式 BTNULL_SHADOW=0 才允许合并进候选池。"""
    return str(config.g("BTNULL_SHADOW", "1")).strip().lower() not in ("0", "false", "no", "off")


def _num(key, default, lo=1, hi=100000):
    # A-31：收敛到 services.common.num（带 lo/hi 夹取）。
    from services import common
    return common.num(key, default, lo=lo, hi=hi)


def _metrics():
    try:
        from core import metrics
        return metrics
    except Exception:
        return None


def _alert(msg):
    """连续失败告警：冷却窗口内只发一次，避免每轮刷屏。"""
    try:
        cd = _num("BTNULL_ALERT_COOLDOWN", 3600, 60, 86400)
    except Exception:
        cd = 3600
    now = time.time()
    if now - _FAIL["last_alert_ts"] < cd:
        return
    _FAIL["last_alert_ts"] = now
    try:
        from core import db
        db.add_notif("warn", msg, kind="btnull", target="search")
    except Exception:
        pass
    try:
        from services import notify
        notify.send(msg, "SubHub · BTNull")
    except Exception:
        pass


def _fetch(url, timeout):
    req = urllib.request.Request(url, method="GET")
    req.add_header("User-Agent", "Mozilla/5.0 (Windows NT 10.0; Win64; x64) "
                                 "AppleWebKit/537.36 (KHTML, like Gecko) Chrome/124.0 Safari/537.36")
    req.add_header("Accept-Language", "zh-CN,zh;q=0.9")
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8", "ignore")


def _extract(html):
    """从 HTML 里抽取网盘直链。返回 (links, ok)。

    ok=False 表示"页面拿到了但一个网盘链接都没解析出来"，用于区分
    "真无结果" 与 "抓取/结构变了" 两种失败，后者更适合触发告警。
    """
    html = html or ""
    out = []
    seen = set()

    def _push(m, pan, code):
        key = (pan, code)
        if key in seen:
            return
        seen.add(key)
        # 尽量就近抓提取码（同一行/前后 40 字符）
        s = max(0, m.start() - 40)
        pwd = ""
        pm = _PWD_RE.search(html[s:m.end() + 40])
        if pm:
            pwd = pm.group(1)
        out.append({"pan": pan, "shareCode": code, "receiveCode": pwd,
                    "url": m.group(0), "pwd": pwd})

    for m in _123_RE.finditer(html):
        _push(m, "123", m.group(1))
    for m in _QUARK_RE.finditer(html):
        _push(m, "quark", m.group(1))

    # 保险：若 HTML 里出现磁力/ed2k，说明页面结构可能已变（我们只认网盘），
    # 不把它当链接，但记录到判定里（由 ok 语义体现）。
    return out, bool(out)


def _ip_unsafe(ip):
    """B-P2-9：统一判定一个 ip_address 是否属于内网/回环/链路本地/保留/组播/未指定，
    并拆解 IPv4-mapped/6to4 等以堵 `::ffff:127.0.0.1` 之类绕过。"""
    try:
        if getattr(ip, "ipv4_mapped", None) is not None:
            ip = ip.ipv4_mapped
        if ip.is_private or ip.is_loopback or ip.is_link_local:
            return True
        # is_reserved 覆盖 0.0.0.0/8、240/4 等；is_multicast/is_unspecified 也一并拒绝
        if getattr(ip, "is_reserved", False) or ip.is_multicast or ip.is_unspecified:
            return True
        return False
    except Exception:
        return True


def _is_private_host(host):
    """回环/私有/链路本地/link-local/保留/映射地址判定（含 IP 字面量与 localhost）。"""
    h = (host or "").strip("[]").lower()
    if h in ("localhost", "::1", "0.0.0.0", "::"):
        return True
    try:
        ip = ipaddress.ip_address(h)
    except ValueError:
        # 域名：解析一次再判（解析失败按可疑处理，直接拒绝更安全）
        try:
            infos = socket.getaddrinfo(h, None)
        except Exception:
            return True
        for info in infos:
            try:
                if _ip_unsafe(ipaddress.ip_address(info[4][0])):
                    return True
            except Exception:
                return True
        return False
    return _ip_unsafe(ip)


def search_links(keyword, limit=None):
    """搜索 BTNull，返回网盘直链候选（123/夸克）。

    返回项：{url, pwd, note, shareCode, receiveCode, pan, source="btnull"}
    失败/未启用/解析为空 → 返回 []（绝不抛出，绝不打断聚合）。
    """
    mx = _metrics()
    kw = str(keyword or "").strip()
    if not kw or not enabled():
        return []
    limit = int(limit or _num("BTNULL_MAX", 30, 1, 200))
    base = str(config.g("BTNULL_BASE", "") or "").strip().rstrip("/")
    if not base:
        # 没有配置站点根：视为不可用，记一次失败但不告警（配置缺失不该刷告警）
        if mx:
            mx.inc("btn_search_total")
            mx.inc("btn_parse_fail")
        return []
    # D3-P2：旧实现直接把 BTNULL_BASE 拼到路径前，配置成 `evil.com`（缺协议）会被
    # requests 当非法 URL 抛错，配置成内网地址则变成服务端请求内网的入口（SSRF）。
    # 这里强制 http(s)（缺协议自动补 https），并拒绝回环/内网/链路本地地址。
    if not re.match(r"^https?://", base, re.I):
        base = "https://" + base
    try:
        _host = (urllib.parse.urlparse(base).hostname or "").lower()
    except Exception:
        _host = ""
    if not _host or _is_private_host(_host):
        if mx:
            mx.inc("btn_search_total")
            mx.inc("btn_parse_fail")
        _maybe_alert(_FAIL["consec"], "BTNULL_BASE 非法或指向内网，已拒绝：%s" % base)
        return []
    path = str(config.g("BTNULL_SEARCH_PATH", "/search?q={kw}") or "/search?q={kw}")
    url = base + path.replace("{kw}", urllib.parse.quote(kw))
    timeout = _num("BTNULL_TIMEOUT", 12, 2, 60)

    if mx:
        mx.inc("btn_search_total")
    try:
        html = _fetch(url, timeout)
    except Exception as e:
        if mx:
            mx.inc("btn_parse_fail")
        _FAIL["consec"] += 1
        if mx:
            mx.inc("btn_consec_fail")
        _maybe_alert(_FAIL["consec"], str(e))
        return []

    try:
        links, ok = _extract(html)
    except Exception:
        links, ok = [], False

    if not ok:
        if mx:
            mx.inc("btn_parse_fail")
        _FAIL["consec"] += 1
        if mx:
            mx.inc("btn_consec_fail")
        _maybe_alert(_FAIL["consec"], "解析为空（页面结构可能变化或该关键词无网盘资源）")
        return []

    # 成功解析
    _FAIL["consec"] = 0
    if mx:
        mx.inc("btn_parse_ok")
        mx.inc("btn_links", len(links))
    res = []
    for it in links[:limit]:
        res.append({
            "url": it["url"], "pwd": it.get("pwd", ""), "note": kw,
            "shareCode": it["shareCode"], "receiveCode": it.get("receiveCode", ""),
            "pan": it["pan"], "source": "btnull",
        })
    return res


def _maybe_alert(consec, reason):
    thr = int(_num("BTNULL_ALERT_THRESHOLD", 5, 1, 1000))
    if consec >= thr:
        _alert("BTNull 连续 %d 轮解析失败（%s），已降级为该源无结果；请检查站点结构/选择器。"
               % (consec, str(reason)[:120]))


def stats():
    """供 /api/metrics 读取的 BTNull 概况（进程内计数 + 开关状态）。"""
    mx = _metrics()
    c = (mx.snapshot()["counters"] if mx else {})
    return {
        "enabled": enabled(),
        "shadow": shadow_mode(),
        "search_total": int(c.get("btn_search_total", 0)),
        "parse_ok": int(c.get("btn_parse_ok", 0)),
        "parse_fail": int(c.get("btn_parse_fail", 0)),
        "links": int(c.get("btn_links", 0)),
        "consec_fail": int(_FAIL["consec"]),
        "ok_rate": (round(c.get("btn_parse_ok", 0) * 100.0 / c.get("btn_search_total", 1), 1)
                    if c.get("btn_search_total") else 0.0),
    }

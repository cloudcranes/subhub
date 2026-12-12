"""Phase B：cd2 protobuf 解码与鉴权回退的健壮性回归。

对应 D3 的 P2 真 bug：
- `_read_vi` 越界抛 IndexError、varint 长度无上限；
- `dec` 对 wire 3/4 与未知 wire 静默 break，调用方把半份字段当完整消息；
- `grpc_web` 的 sqlite 令牌回退用递归实现，可无限递归。
"""
import struct

import pytest

from integrations import cd2


# ---------------- varint 边界 ----------------

def test_read_vi_truncated_does_not_raise():
    assert cd2._read_vi(b"\x80", 0) == (0, 1)
    assert cd2._read_vi(b"", 0) == (0, 0)


def test_read_vi_rejects_overlong_varint():
    data = b"\x80" * 20 + b"\x01"
    n, i = cd2._read_vi(data, 0)
    assert n == 0
    assert i == len(data)


def test_read_vi_normal():
    assert cd2._read_vi(b"\x7f", 0) == (127, 1)
    assert cd2._read_vi(b"\xac\x02", 0) == (300, 2)


# ---------------- dec 损坏哨兵 ----------------

def test_dec_marks_group_wire_type():
    # field 1, wire 3
    out = cd2.dec(bytes([(1 << 3) | 3]))
    assert out and out[-1][0] == 0
    assert cd2.decode_ok(bytes([(1 << 3) | 3])) is False


def test_dec_marks_unknown_wire_type():
    out = cd2.dec(bytes([(2 << 3) | 6]))
    assert out[-1][0] == 0
    assert cd2.decode_ok(bytes([(2 << 3) | 6])) is False


def test_dec_truncated_length_prefixed_field_is_not_ok():
    # field 2, wire 2, length=10 但只有 2 字节
    data = bytes([(2 << 3) | 2, 10, 0x41, 0x42])
    cd2.dec(data)  # 不抛
    # 数据被截断：解析出的 payload 短于声明长度，必须被判为不完整
    assert cd2.decode_ok(data) is False


def test_dec_clean_message_is_ok():
    msg = cd2.enc_str(1, "hello") + cd2.enc_int(2, 7)
    assert cd2.decode_ok(msg) is True
    fields = cd2._msg_fields(msg)
    assert cd2._s(fields, 1) == "hello"
    assert cd2._i(fields, 2) == 7


def test_msg_fields_drops_sentinel():
    fields = cd2._msg_fields(bytes([(1 << 3) | 6]))
    assert fields == {}


# ---------------- grpc_web 回退只做一次 ----------------

def _resp(payload=b"", status="0", message=None):
    class _R(object):
        headers = {"grpc-status": status, "grpc-message": message or ""}

        def read(self):
            return b"\x00" + struct.pack(">I", len(payload)) + payload

    return _R()


def test_grpc_web_does_not_recurse_when_both_tokens_invalid(monkeypatch):
    monkeypatch.setattr(cd2, "TOKEN", "bad-token")
    monkeypatch.setattr(cd2, "_sqlite_token", lambda: "also-bad")

    calls = []

    def fake_urlopen(req, timeout=None, context=None):
        calls.append(req.headers.get("Authorization"))
        raise cd2.urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized",
            {"grpc-status": "16", "grpc-message": "Invalid%20auth%20token"}, None)

    monkeypatch.setattr(cd2.urllib.request, "urlopen", fake_urlopen)
    r = cd2.grpc_web("GetSystemInfo")
    assert r["status"] == "16"
    assert len(calls) == 2  # 原始 + 一次回退，不再递归


def test_grpc_web_fallback_succeeds_once(monkeypatch):
    monkeypatch.setattr(cd2, "TOKEN", "bad-token")
    monkeypatch.setattr(cd2, "_sqlite_token", lambda: "good-token")

    def fake_urlopen(req, timeout=None, context=None):
        if req.headers.get("Authorization") == "Bearer good-token":
            return _resp(cd2.enc_str(1, "ok"), status="0")
        raise cd2.urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized",
            {"grpc-status": "16", "grpc-message": "Invalid%20auth%20token"}, None)

    monkeypatch.setattr(cd2.urllib.request, "urlopen", fake_urlopen)
    r = cd2.grpc_web("GetSystemInfo")
    assert r["status"] == "0"
    assert cd2.decode_ok(r["data"][0]) is True


def test_grpc_web_no_fallback_when_token_explicit(monkeypatch):
    monkeypatch.setattr(cd2, "TOKEN", "cfg-token")
    monkeypatch.setattr(cd2, "_sqlite_token", lambda: "sqlite-token")
    calls = []

    def fake_urlopen(req, timeout=None, context=None):
        calls.append(req.headers.get("Authorization"))
        raise cd2.urllib.error.HTTPError(
            req.full_url, 401, "Unauthorized",
            {"grpc-status": "16", "grpc-message": "Invalid%20auth%20token"}, None)

    monkeypatch.setattr(cd2.urllib.request, "urlopen", fake_urlopen)
    r = cd2.grpc_web("GetSystemInfo", token="caller-token")
    assert r["status"] == "16"
    assert calls == ["Bearer caller-token"]


# ---------------- downloader：截断/同名/去重/416 ----------------

def test_check_123_marks_truncation(monkeypatch):
    from services import downloader
    tree = [{"name": "E%03d.mkv" % i, "size": 10, "fid": "f%d" % i, "rel": "E%03d.mkv" % i}
            for i in range(305)]
    monkeypatch.setattr(downloader.quark, "parse_share",
                        lambda u, p="": {"shareId": "sid", "pwd": ""})
    monkeypatch.setattr(downloader.quark, "preview_share",
                        lambda sid, pwd="": {"success": True, "stoken": "st", "tree": tree})
    monkeypatch.setattr(downloader.quark, "get_file_links",
                        lambda sid, st, vids: {str(v["fid"]): {"md5": "", "size": 10} for v in vids})
    from integrations import pan123 as _p123
    monkeypatch.setattr(_p123, "ensure_folder", lambda *a, **kw: 1)
    monkeypatch.setattr(_p123, "upload_request",
                        lambda *a, **kw: {"Reuse": False, "Info": {"FileId": "0"}})
    monkeypatch.setattr(downloader, "_trash_probe_folder", lambda *a, **kw: True)
    r = downloader.check_123("https://pan.quark.cn/s/x")
    assert r["ok"] is True
    assert r["total"] == 300
    assert r["truncated"] is True
    assert r["skipped_files"] == 5


def test_add_from_share_redownloads_when_size_differs(monkeypatch, tmp_path):
    from services import downloader
    f = tmp_path / "E01.mkv"
    f.write_bytes(b"x" * 5)
    monkeypatch.setattr(downloader, "root_dir", lambda: str(tmp_path))
    monkeypatch.setattr(downloader.quark, "parse_share",
                        lambda u, p="": {"shareId": "sid", "pwd": ""})
    monkeypatch.setattr(downloader.quark, "preview_share", lambda sid, pwd="": {
        "success": True, "stoken": "st",
        "tree": [{"name": "E01.mkv", "size": 99, "fid": "f1", "rel": "E01.mkv", "isDir": False}]})
    inserted = []
    monkeypatch.setattr(downloader, "_q", lambda sql, args=(): [])
    monkeypatch.setattr(downloader, "_exec", lambda sql, args=(): inserted.append(args) or 1)
    r = downloader.add_from_share("https://pan.quark.cn/s/x")
    assert r["added"] == 1
    assert len(inserted) == 1


def test_add_from_share_dedup_includes_error(monkeypatch, tmp_path):
    from services import downloader
    monkeypatch.setattr(downloader, "root_dir", lambda: str(tmp_path))
    monkeypatch.setattr(downloader.quark, "parse_share",
                        lambda u, p="": {"shareId": "sid", "pwd": ""})
    monkeypatch.setattr(downloader.quark, "preview_share", lambda sid, pwd="": {
        "success": True, "stoken": "st",
        "tree": [{"name": "E01.mkv", "size": 99, "fid": "f1", "rel": "E01.mkv", "isDir": False}]})
    seen = {}

    def fake_q(sql, args=()):
        seen["sql"] = sql
        return [{"id": 1}]

    monkeypatch.setattr(downloader, "_q", fake_q)
    monkeypatch.setattr(downloader, "_exec", lambda sql, args=(): 1)
    r = downloader.add_from_share("https://pan.quark.cn/s/x")
    assert r["added"] == 0
    assert r["skipped"] == 1
    assert "'error'" in seen["sql"]


# ---------------- fast123：is_123 不再吞掉任意网盘 ----------------

def test_is_123_accepts_official_hosts():
    from services import fast123
    for u in ("https://www.123pan.com/s/abc-def",
              "https://123684.com/s/xyz",
              "https://www.123865.com/s/xyz",
              "s/abc-def"):
        assert fast123.is_123(u) is True, u


def test_is_123_rejects_other_pans():
    from services import fast123
    for u in ("https://www.alipan.com/s/abcdef",
              "https://115.com/s/sw1234",
              "https://pan.quark.cn/s/abcdef",
              "https://www.caiyun.com/s/abc",
              "https://evil.example.com/?next=123pan.com/s/x",
              ""):
        assert fast123.is_123(u) is False, u


# ---------------- strm：成功判据与路径穿越 ----------------

def test_strm_dir_rejects_traversal(monkeypatch, tmp_path):
    from services import strm
    from core import config
    import core.categories as C
    monkeypatch.setattr(C, "rel", lambda cat: "测试")
    monkeypatch.setattr(config, "g", lambda k, d=None: str(tmp_path) if k == "STRM_ROOT" else d)
    assert strm._strm_dir_for("x", "../evil") is None
    assert strm._strm_dir_for("x", "..") is None
    assert strm._strm_dir_for("x", "a/../../b") is None
    assert strm._strm_dir_for("x", "") is None


def test_strm_ok_requires_target_dir_growth(monkeypatch, tmp_path):
    from services import strm
    from core import config
    import core.categories as C
    monkeypatch.setattr(C, "rel", lambda cat: "测试")
    monkeypatch.setattr(config, "g", lambda k, d=None: str(tmp_path) if k == "STRM_ROOT" else d)
    base = tmp_path / "测试"
    (base / "剧A").mkdir(parents=True)
    (base / "剧B").mkdir(parents=True)
    (base / "剧B" / "b1.strm").write_text("x")   # 别的剧已经有 strm

    # 目标剧 A 没有 strm，但如果只看 after>before 的「整库增长」会误判成功
    monkeypatch.setattr(strm, "trigger", lambda c, n: {"ok": True})
    monkeypatch.setattr(strm, "_strm_count_for",
                        lambda c, n, detail=None: 5)  # 假装整库有 5 个，before 也是 5
    # before=5 after=5 → after>before 不成立，本来就会失败；这里直接断言失败返回
    r = strm.trigger_and_wait("x", "剧A", timeout=5)
    assert r["ok"] is False


def test_strm_dir_growth_is_success(monkeypatch, tmp_path):
    from services import strm
    from core import config
    import core.categories as C
    monkeypatch.setattr(C, "rel", lambda cat: "测试")
    monkeypatch.setattr(config, "g", lambda k, d=None: str(tmp_path) if k == "STRM_ROOT" else d)
    base = tmp_path / "测试"
    d = base / "剧A"
    d.mkdir(parents=True)
    monkeypatch.setattr(strm, "trigger", lambda c, n: {"ok": True})
    counts = iter([0, 0, 3])  # before=0，监控里第 3 次冒出 3 个

    def fake_count(c, n, detail=None):
        try:
            return next(counts)
        except StopIteration:
            return 3

    monkeypatch.setattr(strm, "_strm_count_for", fake_count)
    # 真出片：目录里放一个 strm，让 _has_strm 为真
    (d / "e1.strm").write_text("x")
    r = strm.trigger_and_wait("x", "剧A", timeout=10)
    assert r["ok"] is True
    assert r["delta"] == 3


# ---------------- D3-P2：notify 飞书业务码 ----------------

def test_notify_feishu_business_error_is_not_success(monkeypatch):
    from services import notify
    from core import config
    monkeypatch.setattr(config, "g", lambda k, d="": {
        "NOTIFY_FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/x",
    }.get(k, d))
    monkeypatch.setattr(notify, "_post_json",
                        lambda url, payload, timeout=8: '{"code":19024,"msg":"Key Words Not Found"}')
    r = notify._send_sync("hi")
    assert r["ok"] is False
    assert any("feishu:code=19024" in e for e in r["errors"])


def test_notify_feishu_zero_code_is_success(monkeypatch):
    from services import notify
    from core import config
    monkeypatch.setattr(config, "g", lambda k, d="": {
        "NOTIFY_FEISHU_WEBHOOK": "https://open.feishu.cn/open-apis/bot/v2/hook/x",
    }.get(k, d))
    monkeypatch.setattr(notify, "_post_json",
                        lambda url, payload, timeout=8: '{"code":0,"msg":"success"}')
    r = notify._send_sync("hi")
    assert r["ok"] is True
    assert r["sent"] == 1


# ---------------- D3-P2：tmdb 负缓存 ----------------

def test_tmdb_negative_cache_short_circuits(monkeypatch):
    from services import tmdb
    tmdb._NEG.clear()
    calls = []

    def boom(*a, **kw):
        calls.append(1)
        raise RuntimeError("network down")

    monkeypatch.setattr(tmdb.requests, "get", boom)
    monkeypatch.setattr(tmdb.time, "sleep", lambda s: None)
    assert tmdb._get("/tv/1", {}) is None
    n_after_first = len(calls)
    assert n_after_first == tmdb._TRIES
    # 第二次应立即返回 None，不再打网络
    assert tmdb._get("/tv/1", {}) is None
    assert len(calls) == n_after_first


def test_tmdb_negative_cache_disabled(monkeypatch):
    from services import tmdb
    from core import config
    tmdb._NEG.clear()
    calls = []
    real_g = config.g
    monkeypatch.setattr(config, "g", lambda k, d="": "0" if k == "TMDB_NEG_TTL" else real_g(k, d))

    def boom(*a, **kw):
        calls.append(1)
        raise RuntimeError("down again")

    monkeypatch.setattr(tmdb.requests, "get", boom)
    monkeypatch.setattr(tmdb.time, "sleep", lambda s: None)
    tmdb._get("/tv/2", {})
    tmdb._get("/tv/2", {})
    assert len(calls) == 2 * tmdb._TRIES


def test_tmdb_header_auth_used_when_enabled(monkeypatch):
    from services import tmdb
    from core import config
    real_g = config.g
    monkeypatch.setattr(config, "g", lambda k, d="": {
        "TMDB_USE_HEADER": "1", "TMDB_API_KEY": "v4token",
    }.get(k, real_g(k, d)))
    seen = {}

    class _R(object):
        status_code = 200

        def json(self):
            return {"ok": 1}

    def fake_get(url, timeout=None, **kw):
        seen.update(kw)
        return _R()

    monkeypatch.setattr(tmdb.requests, "get", fake_get)
    assert tmdb._get("/movie/1", {}) == {"ok": 1}
    assert "api_key" not in seen.get("params", {})
    assert seen.get("headers", {}).get("Authorization") == "Bearer v4token"


# ---------------- D3-P2：pan.SHARE_RE 收敛 ----------------

def test_share_re_accepts_official_hosts():
    from integrations import pan
    ok = [
        ("https://www.123pan.com/s/abc-123", "abc-123"),
        ("https://123pan.com/s/xyz", "xyz"),
        ("https://123684.com/s/Q1w2", "Q1w2"),
        ("https://www.123pan.cn/123pan/zzz", "zzz"),
    ]
    for u, exp in ok:
        m = pan.SHARE_RE.search(u)
        assert m and m.group(1) == exp, u


def test_share_re_rejects_lookalike_hosts():
    from integrations import pan
    for u in ["https://123abc.com/s/fake", "https://12306.cn/s/x",
              "https://pan.quark.cn/s/abcd", "https://evil-123pan.com.evil.com/s/x"]:
        assert pan.SHARE_RE.search(u) is None, u


def test_cs_tok_locked_single_login(monkeypatch):
    """并发下 token 过期时只登录一次。"""
    import threading as _t
    from integrations import pan
    pan._cs_token["t"] = None
    pan._cs_token["ts"] = 0
    logins = []

    def fake_login():
        logins.append(1)
        pan._cs_token["t"] = "T"
        pan._cs_token["ts"] = pan.time.time()

    monkeypatch.setattr(pan, "cs_login", fake_login)
    results = []
    threads = [_t.Thread(target=lambda: results.append(pan.cs_tok())) for _ in range(8)]
    for th in threads:
        th.start()
    for th in threads:
        th.join()
    assert results == ["T"] * 8
    assert len(logins) == 1


# ---------------- D3-P2：jiaofu PoW / _norm_123 / search_links 兜底 ----------------

def test_norm_123_rejects_lookalike_hosts():
    from integrations import jiaofu
    assert jiaofu._norm_123("https://123abc.com/s/fake") == (None, "")
    assert jiaofu._norm_123("https://12306.cn/123pan/x") == (None, "")
    assert jiaofu._norm_123("https://evil.com/123pan/zzz") == (None, "")


def test_norm_123_accepts_official():
    from integrations import jiaofu
    assert jiaofu._norm_123("https://123pan.com/123pan/xyz")[0].endswith("/s/xyz")
    url, pwd = jiaofu._norm_123("https://www.123pan.com/s/Q1w2?pwd=abcd")
    assert url.endswith("/s/Q1w2") and pwd == "abcd"


def test_search_links_swallows_inner_failure(monkeypatch):
    from integrations import jiaofu
    monkeypatch.setattr(jiaofu, "_search_shows", lambda kw: (_ for _ in ()).throw(RuntimeError("site down")))
    assert jiaofu.search_links("某剧") == []


def test_get_raw_propagates_pow_failure(monkeypatch):
    from integrations import jiaofu

    class _R(object):
        def __init__(self, text):
            self.text = text
            self.ok = True

    class _S(object):
        def __init__(self):
            self.gets = 0

        def get(self, url, timeout=None):
            self.gets += 1
            return _R("浏览器安全验证")

    monkeypatch.setattr(jiaofu, "_base", lambda: "https://x")
    monkeypatch.setattr(jiaofu, "_timeout", lambda: 5)
    monkeypatch.setattr(jiaofu, "_solve_pow", lambda s, r: False)
    s = _S()
    r = jiaofu._get_raw(s, "/search?q=a")
    assert "浏览器安全验证" in r.text
    assert s.gets == 1  # 求解失败不再重复 GET


# ---------------- D3-P2：quark 分页 ----------------

def test_quark_detail_pages_through_all(monkeypatch):
    from integrations import quark
    pages = {
        1: ([{"fid": i} for i in range(100)], 250),
        2: ([{"fid": i} for i in range(100, 200)], 250),
        3: ([{"fid": i} for i in range(200, 250)], 250),
    }
    calls = []

    def fake_raw(share_id, stoken, pdir_fid="0", page=1, size=None):
        calls.append(page)
        return pages[page]

    monkeypatch.setattr(quark, "_detail_raw", fake_raw)
    out = quark._detail("s", "t", "0")
    assert len(out) == 250
    assert calls == [1, 2, 3]
    assert quark.last_list_truncated() is False


def test_quark_detail_marks_truncation_at_page_cap(monkeypatch):
    from integrations import quark

    def fake_raw(share_id, stoken, pdir_fid="0", page=1, size=None):
        # 每页都满 100，total 声明 999999
        return ([{"fid": (page - 1) * 100 + i} for i in range(100)], 999999)

    monkeypatch.setattr(quark, "_detail_raw", fake_raw)
    out = quark._detail("s", "t", "0")
    assert len(out) == quark._MAX_PAGES * 100
    assert quark.last_list_truncated() is True


def test_quark_detail_single_page_clean(monkeypatch):
    from integrations import quark
    monkeypatch.setattr(quark, "_detail_raw",
                        lambda *a, **kw: ([{"fid": i} for i in range(30)], 30))
    out = quark._detail("s", "t", "0")
    assert len(out) == 30
    assert quark.last_list_truncated() is False


# ---------------- D3-P2：aliyun token / batch / 截断 ----------------

def test_aliyun_env_refresh_token_does_not_clobber_rotated(monkeypatch, tmp_path):
    from integrations import aliyun
    import json as _json
    tokfile = tmp_path / "aliyun_token.json"
    tokfile.write_text(_json.dumps({"refresh_token": "ROTATED_NEW", "drive_id": "d1"}))
    monkeypatch.setattr(aliyun, "_TOKEN_FILE", str(tokfile))
    monkeypatch.setenv("ALIYUN_REFRESH_TOKEN", "STALE_ENV")
    aliyun._state.update({"refresh_token": "", "access_token": "", "expires_at": 0, "drive_id": ""})
    aliyun._load_cache()
    assert aliyun._state["refresh_token"] == "ROTATED_NEW"


def test_aliyun_env_refresh_token_bootstraps_when_empty(monkeypatch, tmp_path):
    from integrations import aliyun
    import json as _json
    tokfile = tmp_path / "aliyun_token.json"
    tokfile.write_text(_json.dumps({}))
    monkeypatch.setattr(aliyun, "_TOKEN_FILE", str(tokfile))
    monkeypatch.setenv("ALIYUN_REFRESH_TOKEN", "BOOT_TOKEN")
    aliyun._state.update({"refresh_token": "", "access_token": "", "expires_at": 0, "drive_id": ""})
    aliyun._load_cache()
    assert aliyun._state["refresh_token"] == "BOOT_TOKEN"


def test_aliyun_save_share_flags_partial_failure(monkeypatch):
    from integrations import aliyun
    monkeypatch.setattr(aliyun, "_auth_headers", lambda: {})
    monkeypatch.setattr(aliyun, "share_token", lambda *a, **kw: {"share_token": "st"})
    monkeypatch.setattr(aliyun, "refresh", lambda force=False: {"drive_id": "did"})
    monkeypatch.setattr(aliyun, "_req", lambda *a, **kw: (
        200, {"responses": [{"id": "1", "status": 200},
                            {"id": "2", "status": 409, "body": {"message": "already exists"}}]}))
    r = aliyun.save_share("s", "", ["a", "b"], "parent")
    assert r["ok"] is False
    assert r["failed"] and r["failed"][0]["id"] == "2"


def test_aliyun_save_share_all_ok(monkeypatch):
    from integrations import aliyun
    monkeypatch.setattr(aliyun, "_auth_headers", lambda: {})
    monkeypatch.setattr(aliyun, "share_token", lambda *a, **kw: {"share_token": "st"})
    monkeypatch.setattr(aliyun, "refresh", lambda force=False: {"drive_id": "did"})
    monkeypatch.setattr(aliyun, "_req", lambda *a, **kw: (
        200, {"responses": [{"id": "1", "status": 200}]}))
    r = aliyun.save_share("s", "", ["a"], "parent")
    assert r["ok"] is True


def test_aliyun_share_list_all_marks_truncation(monkeypatch):
    from integrations import aliyun
    monkeypatch.setattr(aliyun, "share_list_page",
                        lambda *a, **kw: {"ok": True, "items": [{"name": "f"}], "next_marker": "next"})
    monkeypatch.setattr(aliyun, "_MAX_LIST_PAGES", 3)
    r = aliyun.share_list_all("s", "t", "root")
    assert r["ok"] is True
    assert r["truncated"] is True


# ---------------- D3-P2：btnull 基址校验 ----------------

def test_btnull_rejects_private_and_loopback(monkeypatch):
    from integrations import btnull
    from core import config
    real_g = config.g
    for bad in ["127.0.0.1", "http://127.0.0.1/x", "http://192.168.1.5",
                "http://10.0.0.1", "http://169.254.169.254", "localhost",
                "http://[::1]"]:
        monkeypatch.setattr(config, "g", lambda k, d="", _b=bad: _b if k == "BTNULL_BASE" else real_g(k, d))
        monkeypatch.setattr(btnull, "enabled", lambda: True)
        assert btnull.search_links("x") == [], bad


def test_btnull_adds_https_scheme(monkeypatch):
    from integrations import btnull
    from core import config
    real_g = config.g
    monkeypatch.setattr(config, "g",
                        lambda k, d="": "example.com" if k == "BTNULL_BASE" else real_g(k, d))
    monkeypatch.setattr(btnull, "enabled", lambda: True)
    monkeypatch.setattr(btnull, "_is_private_host", lambda h: False)  # 桩掉 DNS 依赖（沙箱不可解析 example.com）
    seen = {}

    def fake_fetch(url, timeout=None):
        seen["url"] = url
        return "<html></html>"

    monkeypatch.setattr(btnull, "_fetch", fake_fetch)
    monkeypatch.setattr(btnull, "_extract", lambda h: ([], True))
    btnull.search_links("x")
    assert seen["url"].startswith("https://example.com/")


def test_is_private_host_basic():
    from integrations import btnull
    assert btnull._is_private_host("10.1.2.3") is True
    assert btnull._is_private_host("127.0.0.1") is True
    assert btnull._is_private_host("169.254.169.254") is True
    assert btnull._is_private_host("::1") is True
    # 公网域名（不做 DNS 也可能返回，允许 True（解析失败保守拒绝）或 False；
    # 用 IP 字面量做稳定断言）
    assert btnull._is_private_host("8.8.8.8") is False


# ---------------- Phase C 潜伏项加固 ----------------

def test_save_share_rejects_unsafe_s3_host():
    from integrations import pan123
    assert pan123._safe_s3_host("abc123-xyz") == "abc123"
    assert pan123._safe_s3_host("../evil-1") == ""
    assert pan123._safe_s3_host("evil.com-x") == ""
    assert pan123._safe_s3_host("") == ""
    assert pan123._safe_s3_host("a b-1") == ""


def test_add_offline_rejects_local_and_injected_urls(monkeypatch):
    from integrations import cd2
    sent = {}

    def fake_grpc(method, msg, token=None, **kw):
        sent["method"] = method
        sent["msg"] = msg
        return {"status": "0", "data": [], "raw_frames": 0, "errmsg": None}

    monkeypatch.setattr(cd2, "grpc_web", fake_grpc)
    # file:// 与换行注入 + 一条合法 magnet
    r = cd2.add_offline(["file:///etc/passwd", "magnet:?xt=urn:btih:abc\nhttps://evil"],
                        "/slot")
    # 合法项是 "magnet:?xt=urn:btih:abc\nhttps://evil" 含换行 → 整条被拒 → 无合法项
    assert r.get("ok") is False
    assert "method" not in sent


def test_add_offline_accepts_http_and_magnet(monkeypatch):
    from integrations import cd2
    sent = {}

    def fake_grpc(method, msg, token=None, **kw):
        sent["method"] = method
        return {"status": "0", "data": [], "raw_frames": 0, "errmsg": None}

    monkeypatch.setattr(cd2, "grpc_web", fake_grpc)
    cd2.add_offline(["https://example.com/a.torrent", "magnet:?xt=urn:btih:deadbeef"], "/slot")
    assert sent["method"] == "AddOfflineFiles"


def test_qbt_local_errors_hide_password(monkeypatch, fresh_db):
    """原 aria2 worker 的 _redact 用例随模块删除；同一诉求由本机 qB 链路承接：
    任何错误文本都不得带出 QBT_LOCAL_PASS。"""
    from core import config
    from services import qbt_local
    secret = "test-pw-OnlyForUnitTest"
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_ENABLED", "1")
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_PASS", secret)
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_TRANSFER_DIR", "")
    out = qbt_local.run_job(1, "magnet:?xt=urn:btih:a", "n", "电影")
    assert out["ok"] is False
    assert secret not in str(out)


def test_bp28_strm_dir_for_rejects_category_traversal():
    # B-P2-8：异常分类（含 ..）不得把 strm 写出 STRM_ROOT 之外
    from services import strm
    assert strm._strm_dir_for("../../etc", "剧名") is None
    assert strm._strm_dir_for("a/../../b", "剧名") is None

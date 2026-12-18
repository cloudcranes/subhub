# -*- coding: utf-8 -*-
"""E/F 组：本机 qBittorrent 服务（qbt_local）正常流、边界与错误。

对应规格第 7 节 E1–E12、F1–F17，以及 D7（进度字段）、D9（重复哈希）、D10（remote_id）
和 6.4 的孤儿临时目录清理。
"""
import errno
import io
import json
import os
import shutil
import time
import urllib.error
import urllib.parse
import urllib.request

import pytest

from core import config, db
from services import qbt_local

HASH = "a" * 40
MAGNET = "magnet:?xt=urn:btih:" + HASH
PLAN = {"show": "Show", "year": "2025", "season": 2, "episode": 5,
        "quality": "1080p", "ext": "mkv", "target_name": "Show.S02E05.mkv"}

_REAL_QBT_CLIENT = qbt_local._QbtClient


# ---------------------------------------------------------------- 环境/工具
def _env(monkeypatch, tmp_path, **over):
    dl = tmp_path / "dl"
    tr = tmp_path / "transfer"
    dl.mkdir(exist_ok=True)
    tr.mkdir(exist_ok=True)
    vals = {
        "QBT_LOCAL_ENABLED": "1",
        "QBT_LOCAL_URL": "http://127.0.0.1:8079",
        "QBT_LOCAL_USER": "admin",
        "QBT_LOCAL_PASS": "secret-value",
        "QBT_LOCAL_CATEGORY": "subhub",
        "QBT_LOCAL_SAVE_DIR": "/downloads",
        "QBT_LOCAL_DOWNLOAD_DIR": str(dl),
        "QBT_LOCAL_TRANSFER_DIR": str(tr),
        "QBT_LOCAL_TIMEOUT": "600",
        "QBT_LOCAL_STALL": "600",
        "QBT_LOCAL_POLL": "2",
        "QBT_LOCAL_META_TIMEOUT": "60",
        "QBT_LOCAL_TEMP_TTL_HOURS": "72",
    }
    vals.update(over)
    for k, v in vals.items():
        monkeypatch.setitem(config.ENV, k, v)
    return dl, tr


def _row(jid):
    j = db.get_job(jid) or {}
    d = j.get("detail")
    if isinstance(d, str):
        try:
            d = json.loads(d or "{}")
        except Exception:
            d = {}
    return j, (d or {})


def _use_fake(monkeypatch, fake):
    monkeypatch.setattr(qbt_local, "_QbtClient", lambda *a, **k: fake)


def _capture_updates(monkeypatch):
    calls = []
    real = qbt_local.db.update_job  # noqa: F841  保持签名参考

    def rec(jid, status, message, detail=None, **kw):
        calls.append({"jid": jid, "status": status, "message": message,
                      "detail": detail})
        return None

    monkeypatch.setattr(qbt_local.db, "update_job", rec)
    return calls


class FakeQbt(object):
    """最小 qB 客户端替身。pre-add 的 info() 返回 existing（查重用），add 后按 returns/状态轮询。"""

    def __init__(self, progress=1.0, state="uploading", size=1000, dlspeed=0,
                 files=None, existing=None, add_result="Ok.", login_error=None,
                 returns=None, on_poll=None, pieces_have=0):
        self.progress = progress
        self.state = state
        self.size = size
        self.dlspeed = dlspeed
        self.files_list = list(files or [])
        self.existing = existing
        self.add_result = add_result
        self.login_error = login_error
        self.returns = returns
        self.on_poll = on_poll
        self.pieces_have_value = pieces_have
        self.added = []
        self.stopped = []
        self.started = []
        self.deleted = []
        self.polls = 0
        self.save_path = ""

    def login(self):
        if self.login_error:
            raise self.login_error

    def add(self, url, savepath, category="subhub"):
        self.added.append({"url": url, "savepath": savepath, "category": category})
        self.save_path = savepath
        return self.add_result

    def info(self, info_hash):
        if not self.added:
            if self.existing and self.stopped:
                return dict(self.existing, state=self.state, progress=self.progress)
            return self.existing
        self.polls += 1
        if self.on_poll:
            self.on_poll(self)
        if self.returns is not None:
            item = self.returns.pop(0) if len(self.returns) > 1 else self.returns[0]
            if item is None:
                return None
            return dict(item, hash=info_hash, save_path=self.save_path)
        return {"hash": info_hash, "progress": self.progress, "state": self.state,
                "size": self.size, "dlspeed": self.dlspeed,
                "save_path": self.save_path}

    def list_info(self):
        out = []
        if self.existing:
            out.append(dict(self.existing))
        if self.added and self.save_path:
            out.append({"hash": HASH, "save_path": self.save_path, "state": self.state})
        return out

    def files(self, info_hash):
        return list(self.files_list)

    def pieces_have(self, info_hash):
        return self.pieces_have_value

    def stop(self, info_hash):
        self.stopped.append(info_hash)
        self.state = "stoppedUP"
        self.progress = 1.0
        self.returns = None

    def start(self, info_hash):
        self.started.append(info_hash)

    def delete(self, info_hash, delete_files=False):
        self.deleted.append((info_hash, delete_files))


def _job(fresh_db):
    return fresh_db.add_job("magnet", "test-target", "queued", "任务已提交")


def _place(dl, jid, name, data=b"0123456789"):
    jd = dl / ("job_%d" % jid)
    p = jd / name
    p.parent.mkdir(parents=True, exist_ok=True)
    p.write_bytes(data)
    return jd, p


# ---------------------------------------------------------------- 假 HTTP 层
class _Headers(object):
    def __init__(self, d=None):
        self._d = dict(d or {})

    def get(self, key, default=None):
        for k, v in self._d.items():
            if k.lower() == str(key).lower():
                return v
        return default

    def get_all(self, key):
        v = self.get(key)
        return [] if v is None else [v]


class _Resp(object):
    def __init__(self, body="", status=200, headers=None):
        self.status = status
        self.body = body.encode("utf-8") if isinstance(body, str) else body
        self.headers = _Headers(headers or {})

    def read(self):
        return self.body

    def getcode(self):
        return self.status

    def getheader(self, name, default=None):
        return self.headers.get(name, default)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class _Opener(object):
    def __init__(self, routes):
        self.routes = routes
        self.requests = []

    def open(self, req, timeout=None):
        self.requests.append(req)
        path = urllib.parse.urlparse(req.full_url).path
        for suffix, resp in self.routes.items():
            if path.endswith(suffix):
                if isinstance(resp, Exception):
                    raise resp
                if callable(resp):
                    return resp(req)
                return resp
        raise urllib.error.HTTPError(req.full_url, 404, "Not Found",
                                     _Headers({}), io.BytesIO(b""))


def _http_error(url, code=404):
    return urllib.error.HTTPError(url, code, "Not Found", _Headers({}), io.BytesIO(b""))


def _use_real(monkeypatch, opener):
    # 原始类必须在模块级保存：同一用例多次调用时，qbt_local._QbtClient 已被上一次
    # 装上的 lambda 替换，再从模块属性取会重复传 opener（TypeError）。
    real = _REAL_QBT_CLIENT
    monkeypatch.setattr(qbt_local, "_QbtClient",
                        lambda *a, **k: real(*a, opener=opener, **k))


# ---------------------------------------------------------------- E1
def test_qbt_login_ok():
    opener = _Opener({"/api/v2/auth/login": _Resp(
        "Ok.", headers={"Set-Cookie": "SID=abc123; path=/"})})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    c.login()
    c._open(urllib.request.Request("http://qb:8080/api/v2/app/version"))
    sent = opener.requests[-1]
    assert sent.full_url.endswith("/api/v2/app/version")
    assert sent.get_header("Referer") == "http://qb:8080/"
    assert "SID=abc123" in (sent.get_header("Cookie") or "")


def test_qbt_login_204_ok():
    """qB 5.2.0 起登录成功返回 204 空 body；会话 Cookie 名为 QBT_SID_<port>。"""
    sid = "QBT" + "_SID_" + "8080" + "=" + "abc"
    opener = _Opener({"/api/v2/auth/login": _Resp(
        "", status=204, headers={"Set-Cookie": sid + "; path=/"})})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    assert c.login() is True
    assert c._cookie == sid


def test_qbt_login_204_without_cookie_ok():
    """AuthSubnetWhitelist 绕过时 204 无 Set-Cookie，也应登录成功。"""
    opener = _Opener({"/api/v2/auth/login": _Resp("", status=204)})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    assert c.login() is True
    assert c._cookie == ""


def test_qbt_login_fails_on_403():
    opener = _Opener({"/api/v2/auth/login": _Resp("Fails.", status=403)})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    try:
        c.login()
    except qbt_local._QbtError:
        pass
    else:
        raise AssertionError("403 must fail login")


def test_qbt_login_fails_on_empty_401_and_403():
    """空 body 的 401/403 不得因「空 body」而放行。"""
    for code in (401, 403):
        opener = _Opener({"/api/v2/auth/login": _Resp("", status=code)})
        c = qbt_local._QbtClient("http://qb:8080")
        c.opener = opener
        try:
            c.login()
        except qbt_local._QbtError:
            pass
        else:
            raise AssertionError("%d must fail login" % code)


def test_qbt_login_fails_on_redirect():
    """307/308 空 body 不是登录成功（反代 http→https 常见）。"""
    for code in (307, 308):
        opener = _Opener({"/api/v2/auth/login": _http_error(
            "http://qb:8080/api/v2/auth/login", code)})
        c = qbt_local._QbtClient("http://qb:8080")
        c.opener = opener
        try:
            c.login()
        except qbt_local._QbtError:
            pass
        else:
            raise AssertionError("%d must fail login" % code)


def test_qbt_login_fails_on_200_empty_body():
    """旧版 200 成功必须有 "Ok."；空 body 不得放行。"""
    opener = _Opener({"/api/v2/auth/login": _Resp("", status=200)})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    try:
        c.login()
    except qbt_local._QbtError:
        pass
    else:
        raise AssertionError("200 empty body must fail login")


def test_qbt_login_fails_when_status_unknown():
    """状态码不可得时 fail-closed，不得按 200 放行。"""
    class _NoStatus(object):
        headers = _Headers({})

        def read(self):
            return b""

        def close(self):
            pass

        def getcode(self):
            return None

    opener = _Opener({"/api/v2/auth/login": _NoStatus()})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    try:
        c.login()
    except qbt_local._QbtError:
        pass
    else:
        raise AssertionError("unknown status must fail login")


# ---------------------------------------------------------------- E2
def test_qbt_add_form_fields():
    opener = _Opener({"/api/v2/auth/login": _Resp("Ok."),
                      "/api/v2/torrents/add": _Resp("Ok.")})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    c.login()
    assert c.add(MAGNET, "/downloads/job_7", "subhub") == "Ok."
    req = opener.requests[-1]
    assert req.full_url == "http://qb:8080/api/v2/torrents/add"
    form = urllib.parse.parse_qs((req.data or b"").decode("utf-8"))
    assert form.get("urls") == [MAGNET]
    assert form.get("savepath") == ["/downloads/job_7"]
    assert form.get("category") == ["subhub"]
    assert form.get("autoTMM") == ["false"]
    assert form.get("paused") == ["false"]


# ---------------------------------------------------------------- E3
def test_qbt_pieces_have_endpoint_and_parse():
    """pieces_have 走 /api/v2/torrents/properties?hash=... 并解析整数。"""
    opener = _Opener({"/api/v2/auth/login": _Resp("Ok."),
                      "/api/v2/torrents/properties": _Resp(
                          json.dumps({"pieces_have": 3, "pieces_num": 100}))})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    c.login()
    assert c.pieces_have(HASH) == 3
    req = opener.requests[-1]
    assert req.full_url == "http://qb:8080/api/v2/torrents/properties?hash=" + HASH


@pytest.mark.parametrize("body", ["{}", "[]", '{"pieces_have": "x"}', '"nope"'])
def test_qbt_pieces_have_missing_or_invalid_returns_none(body):
    opener = _Opener({"/api/v2/auth/login": _Resp("Ok."),
                      "/api/v2/torrents/properties": _Resp(body)})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    c.login()
    assert c.pieces_have(HASH) is None


def test_qbt_pieces_have_http_error_raises():
    opener = _Opener({"/api/v2/auth/login": _Resp("Ok."),
                      "/api/v2/torrents/properties": _http_error(
                          "http://qb:8080/api/v2/torrents/properties", 404)})
    c = qbt_local._QbtClient("http://qb:8080")
    c.opener = opener
    c.login()
    try:
        c.pieces_have(HASH)
    except qbt_local._QbtHttpError as e:
        assert e.status == 404
    else:
        raise AssertionError("properties 404 must raise _QbtHttpError")


def test_qbt_parse_info_hash_hex_and_base32():
    assert qbt_local._parse_info_hash("magnet:?xt=urn:btih:" + "A" * 40) == HASH
    b32 = "AEAQCAIBAEAQCAIBAEAQCAIBAEAQCAIB"
    assert qbt_local._parse_info_hash("magnet:?xt=urn:btih:" + b32) == "01" * 20
    assert qbt_local._parse_info_hash("magnet:?dn=Show") == ""


# ---------------------------------------------------------------- E5 / E6 / E12
def _success_case(fresh_db, monkeypatch, tmp_path, category="欧美剧"):
    dl, tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(progress=1.0, state="uploading", size=10)
    fake.files_list = [{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}]
    _use_fake(monkeypatch, fake)
    _jd, src = _place(dl, jid, "Show.S02E05.mkv")
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", category,
                          plan=dict(PLAN))
    return r, fake, dl, tr, jid, src


def test_qbt_complete_stop_move_delete(fresh_db, monkeypatch, tmp_path):
    r, fake, dl, tr, jid, _src = _success_case(fresh_db, monkeypatch, tmp_path)
    assert r.get("ok") is True, r
    assert fake.added and fake.added[0]["savepath"] == "/downloads/job_%d" % jid
    assert fake.added[0]["category"] == "subhub"
    assert fake.stopped == [HASH]
    assert fake.deleted == [(HASH, False)]
    dest = tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv"
    assert dest.exists()
    assert not (dl / ("job_%d" % jid)).exists()
    row, _det = _row(jid)
    assert row.get("status") == "done"


def test_qbt_single_destination(fresh_db, monkeypatch, tmp_path):
    r, _fake, _dl, tr, _jid, _src = _success_case(fresh_db, monkeypatch, tmp_path)
    assert r.get("ok") is True
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()


def test_qbt_done_message_and_detail(fresh_db, monkeypatch, tmp_path):
    r, _fake, _dl, tr, _jid, _src = _success_case(fresh_db, monkeypatch, tmp_path)
    assert r.get("msg") == "已移入转移目录，等待 CD2 上传 123"
    det = r.get("detail") or {}
    assert det.get("phase") == "qbt_done"
    assert os.path.normcase(os.path.normpath(str(det.get("transfer_path")))) == \
        os.path.normcase(os.path.normpath(str(tr)))
    assert det.get("files")


# ---------------------------------------------------------------- E7
def test_qbt_pack_destination_and_labels(fresh_db, monkeypatch, tmp_path):
    dl, tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(progress=1.0, state="uploading", size=10)
    fake.files_list = [{"name": "E01.mkv", "size": 10, "progress": 1},
                       {"name": "E02.mkv", "size": 10, "progress": 1},
                       {"name": "extra.txt", "size": 1, "progress": 1}]
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "E01.mkv")
    _place(dl, jid, "E02.mkv")
    _place(dl, jid, "extra.txt", b"x")
    name_map = [{"src": "E01.mkv", "dst": "Show.S02E01.mkv", "label": "S02E01"},
                {"src": "E02.mkv", "dst": "Show.S02E02", "label": "S02E02"}]
    plan = dict(PLAN, season=2, episode=0, target_name="")
    r = qbt_local.run_job(jid, MAGNET, "Show.S02", "欧美剧",
                          plan=plan, name_map=name_map, pack=True)
    assert r.get("ok") is True, r
    assert r.get("labels") == ["S02E01", "S02E02"]
    base = tr / "欧美剧" / "Show (2025)" / "Season 2"
    assert (base / "Show.S02E01.mkv").is_file()
    assert (base / "Show.S02E02.mkv").is_file()
    # 不在 name_map 的字幕/说明文件也要随包移入转移目录，否则 CD2 永远传不到 123。
    assert (base / "extra.txt").is_file()


# ---------------------------------------------------------------- E8
def test_qbt_pack_missing_file_reports_failed(fresh_db, monkeypatch, tmp_path):
    dl, tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(progress=1.0, state="uploading", size=10)
    fake.files_list = [{"name": "E01.mkv", "size": 10, "progress": 1},
                       {"name": "E02.mkv", "size": 10, "progress": 1}]
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "E01.mkv")
    _place(dl, jid, "E02.mkv")
    name_map = [{"src": "E01.mkv", "dst": "Show.S02E01.mkv", "label": "S02E01"},
                {"src": "E02.mkv", "dst": "Show.S02E02.mkv", "label": "S02E02"},
                {"src": "E03.mkv", "dst": "Show.S02E03.mkv", "label": "S02E03"}]
    plan = dict(PLAN, season=2, episode=0, target_name="")
    r = qbt_local.run_job(jid, MAGNET, "Show.S02", "欧美剧",
                          plan=plan, name_map=name_map, pack=True)
    assert r.get("ok") is True
    assert r.get("labels") == ["S02E01", "S02E02"]
    failed = r.get("failed") or []
    assert len(failed) == 1
    assert failed[0].get("src") == "E03.mkv"
    # 规格第 12 节注明「以此为准」；第 7 节 E8 为简写
    assert failed[0].get("error") == "种子内未找到 name_map 指定的文件：E03.mkv"
    assert "部分文件未找到" in str(r.get("msg") or "")


# ---------------------------------------------------------------- E9 / E10 / E11
def test_qbt_move_reuse_same_size(tmp_path):
    src = tmp_path / "src.mkv"
    dest = tmp_path / "dest.mkv"
    src.write_bytes(b"same-bytes")
    dest.write_bytes(b"same-bytes")
    r = qbt_local._move_file(str(src), str(dest))
    assert r.get("how") == "reuse"
    assert not src.exists()
    assert dest.read_bytes() == b"same-bytes"


def test_qbt_move_conflict_suffix(tmp_path):
    src = tmp_path / "src.mkv"
    dest = tmp_path / "Show.S01E01.mkv"
    src.write_bytes(b"new")
    dest.write_bytes(b"old-content")
    qbt_local._move_file(str(src), str(dest))
    assert dest.read_bytes() == b"old-content"
    assert (tmp_path / "Show.S01E01 (2).mkv").read_bytes() == b"new"


def test_qbt_move_cross_device_part_then_replace(tmp_path, monkeypatch):
    src = tmp_path / "src.mkv"
    dest = tmp_path / "dest.mkv"
    src.write_bytes(b"payload")
    real_replace = os.replace
    calls = []

    def fake_replace(a, b):
        calls.append((str(a), str(b)))
        if len(calls) == 1:
            raise OSError(errno.EXDEV, "Invalid cross-device link")
        return real_replace(a, b)

    monkeypatch.setattr(qbt_local.os, "replace", fake_replace)
    qbt_local._move_file(str(src), str(dest))
    assert dest.read_bytes() == b"payload"
    assert not os.path.exists(str(dest) + ".part")
    assert calls[0][1] == str(dest)
    assert calls[1][0] == str(dest) + ".part"


def test_qbt_move_cross_device_failure_cleans_part(tmp_path, monkeypatch):
    src = tmp_path / "src.mkv"
    dest = tmp_path / "dest.mkv"
    src.write_bytes(b"payload")

    def always_exdev(a, b):
        raise OSError(errno.EXDEV, "Invalid cross-device link")

    def bad_copy(a, b, *args, **kwargs):
        with open(b, "wb") as f:
            f.write(b"partial")
        raise OSError(28, "No space left on device")

    monkeypatch.setattr(qbt_local.os, "replace", always_exdev)
    monkeypatch.setattr(qbt_local.shutil, "copyfile", bad_copy)
    with pytest.raises(OSError):
        qbt_local._move_file(str(src), str(dest))
    assert not os.path.exists(str(dest) + ".part")
    assert src.exists()


# ---------------------------------------------------------------- E4 / D7
def _progress_case(fresh_db, monkeypatch, tmp_path):
    calls = _capture_updates(monkeypatch)
    dl, tr = _env(monkeypatch, tmp_path)
    jid = fresh_db.add_job("magnet", "test-target", "queued", "任务已提交")
    fake = FakeQbt(returns=[
        {"progress": 0.42, "state": "downloading", "size": 1000, "dlspeed": 500},
        {"progress": 1.0, "state": "uploading", "size": 1000, "dlspeed": 0},
    ], files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}])
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "Show.S02E05.mkv")
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧",
                          plan=dict(PLAN))
    return calls, r


def test_qbt_progress_message(fresh_db, monkeypatch, tmp_path):
    calls, r = _progress_case(fresh_db, monkeypatch, tmp_path)
    assert r.get("ok") is True
    prog = [c for c in calls if "本机 qBittorrent 下载中" in str(c.get("message") or "")]
    assert prog, "应有一次下载中进度消息：%s" % calls
    msg = str(prog[0]["message"])
    assert "42%" in msg and "500B/s" in msg
    det = prog[0]["detail"] or {}
    assert det.get("progress") == 42
    assert det.get("size") == 1000
    assert det.get("speed_bps") == 500


def test_qbt_progress_updates_job(fresh_db, monkeypatch, tmp_path):
    calls, r = _progress_case(fresh_db, monkeypatch, tmp_path)
    assert r.get("ok") is True
    prog = [c for c in calls if c.get("status") == "running"
            and "本机 qBittorrent 下载中" in str(c.get("message") or "")]
    assert prog, calls
    det = prog[0]["detail"] or {}
    assert det.get("phase") == "qbt_download"
    assert 0 <= float(det.get("progress")) <= 100


# ---------------------------------------------------------------- D9
def test_qbt_duplicate_hash_skipped(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": str(dl / ("job_%d" % jid)),
                "state": "downloading", "progress": 0.2, "size": 10, "dlspeed": 1}
    fake = FakeQbt(existing=existing)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("skipped") is True
    assert r.get("error") == "该磁力已在 qBittorrent 队列，跳过重复提交"
    assert fake.added == []


# ---------------------------------------------------------------- D10
def test_qbt_sets_remote_id(fresh_db, monkeypatch, tmp_path):
    r, _fake, _dl, _tr, jid, _src = _success_case(fresh_db, monkeypatch, tmp_path)
    assert r.get("ok") is True
    row, _det = _row(jid)
    assert row.get("remote_id") == "qbt:" + HASH


# ---------------------------------------------------------------- F1
def test_qbt_unreachable_infra_error(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(login_error=urllib.error.URLError("boom"))
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is True
    msg = str(r.get("error") or "")
    assert "无法连接本机 qBittorrent" in msg
    assert "http://127.0.0.1:8079" in msg and "boom" in msg
    row, _det = _row(jid)
    assert row.get("status") == "fail"


# ---------------------------------------------------------------- F2
def test_qbt_login_fails_clear_error(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    _use_real(monkeypatch, _Opener({"/api/v2/auth/login": _Resp("Fails.")}))
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("error") == "qBittorrent 登录失败（请检查 QBT_LOCAL_USER / QBT_LOCAL_PASS）"


# ---------------------------------------------------------------- F3
def test_qbt_add_rejected(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    _use_real(monkeypatch, _Opener({
        "/api/v2/auth/login": _Resp("Ok."),
        "/api/v2/torrents/add": _Resp("Fails."),
        "/api/v2/torrents/info": _Resp("[]"),
    }))
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert "qBittorrent 拒绝添加磁力：Fails." in str(r.get("error") or "")


def test_qbt_add_json_success_with_list_race(fresh_db, monkeypatch, tmp_path):
    """qB 5.3.1 /torrents/add 返回 JSON；紧随其后的 info 还没列出种子也不得误判拒绝。"""
    dl, tr = _env(monkeypatch, tmp_path, QBT_LOCAL_POLL="1", QBT_LOCAL_META_TIMEOUT="10")
    jid = _job(fresh_db)
    body = json.dumps({"added_torrent_ids": [HASH], "failure_count": 0,
                       "pending_count": 0, "success_count": 1})
    fake = FakeQbt(add_result=body,
                   returns=[None, {"progress": 1.0, "state": "uploading",
                                   "size": 10, "dlspeed": 0}])
    fake.files_list = [{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}]
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "Show.S02E05.mkv")
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()


def test_qbt_add_empty_body_verified_by_info(fresh_db, monkeypatch, tmp_path):
    dl, tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(add_result="", progress=1.0, state="uploading", size=10)
    fake.files_list = [{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}]
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "Show.S02E05.mkv")
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()


def test_qbt_add_json_failure_rejected(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    body = json.dumps({"added_torrent_ids": [], "failure_count": 1,
                       "pending_count": 0, "success_count": 0})
    _use_real(monkeypatch, _Opener({
        "/api/v2/auth/login": _Resp("", status=204),
        "/api/v2/torrents/add": _Resp(body),
        "/api/v2/torrents/info": _Resp("[]"),
    }))
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert "qBittorrent 拒绝添加磁力" in str(r.get("error") or "")
    assert "success_count" in str(r.get("error") or "")


def test_qbt_add_409_other_job_skipped(fresh_db, monkeypatch, tmp_path):
    """同一 hash 已被其他任务添加时 qB 返回 409：按重复跳过，不作环境故障。"""
    _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    calls = {"n": 0}

    def info(_req):
        calls["n"] += 1
        if calls["n"] == 1:
            return _Resp("[]")
        return _Resp(json.dumps([{"hash": HASH, "save_path": "/downloads/job_999",
                                  "state": "downloading", "progress": 0.1}]))

    _use_real(monkeypatch, _Opener({
        "/api/v2/auth/login": _Resp("", status=204),
        "/api/v2/torrents/add": _http_error(
            "http://127.0.0.1:8079/api/v2/torrents/add", 409),
        "/api/v2/torrents/info": info,
    }))
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("skipped") is True
    assert r.get("infra") is not True
    assert "该磁力已在 qBittorrent 队列的其他任务中，跳过重复提交" == r.get("error")
    row, det = _row(jid)
    assert row.get("status") == "skipped"
    assert det.get("phase") == "qbt_duplicate"
    assert det.get("existing_save_path") == "/downloads/job_999"


def test_qbt_duplicate_hash_other_job_skipped(fresh_db, monkeypatch, tmp_path):
    """预检发现同 hash 已在其他任务目录：不发 add，直接跳过。"""
    _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_999",
                "state": "downloading", "progress": 0.2, "size": 10, "dlspeed": 1}
    fake = FakeQbt(existing=existing)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("skipped") is True
    assert "该磁力已在 qBittorrent 队列的其他任务中，跳过重复提交" == r.get("error")
    assert fake.added == []


# ---------------------------------------------------------------- F4
def test_qbt_magnet_without_btih(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    monkeypatch.setattr(qbt_local, "_QbtClient",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("无 btih 不应连接 qB")))
    r = qbt_local.run_job(jid, "magnet:?dn=Show", "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("error") == "无法从磁力链接解析 info_hash（缺少 btih）"


# ---------------------------------------------------------------- F5
def test_qbt_metadata_timeout(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, QBT_LOCAL_META_TIMEOUT="1", QBT_LOCAL_POLL="2")
    jid = _job(fresh_db)
    fake = FakeQbt(returns=[None])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is False
    assert r.get("dead") is True
    assert r.get("error") == "qBittorrent 未在 1 秒内获取到磁力元数据（磁力可能已失效）"
    assert (HASH, True) in fake.deleted


# ---------------------------------------------------------------- F6
def test_qbt_download_timeout(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, QBT_LOCAL_TIMEOUT="1", QBT_LOCAL_POLL="2")
    jid = _job(fresh_db)
    fake = FakeQbt(returns=[{"progress": 0.1, "state": "downloading",
                             "size": 1000, "dlspeed": 100}],
                   files=[{"name": "a.mkv", "size": 1000, "progress": 0.1}])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is True
    assert r.get("error") == "qBittorrent 下载超时（QBT_LOCAL_TIMEOUT=1 秒）"
    assert (HASH, True) in fake.deleted


# ---------------------------------------------------------------- F7
def test_qbt_stall_timeout(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, QBT_LOCAL_STALL="1", QBT_LOCAL_POLL="2")
    jid = _job(fresh_db)
    fake = FakeQbt(returns=[{"progress": 0.1, "state": "downloading",
                             "size": 1000, "dlspeed": 0}],
                   files=[{"name": "a.mkv", "size": 1000, "progress": 0.1}])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is True
    assert r.get("error") == "qBittorrent 下载停滞（超过 QBT_LOCAL_STALL=1 秒无进度）"
    assert (HASH, True) in fake.deleted


# ---------------------------------------------------------------- F8
def test_qbt_error_state(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, QBT_LOCAL_POLL="2")
    jid = _job(fresh_db)
    fake = FakeQbt(returns=[{"progress": 0.1, "state": "error",
                             "size": 1000, "dlspeed": 0}])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is True
    assert "error" in str(r.get("error") or "")
    assert (HASH, True) in fake.deleted


# ---------------------------------------------------------------- F9
def test_qbt_host_dir_missing(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(progress=1.0, state="uploading", size=10)
    fake.files_list = [{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}]
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    msg = str(r.get("error") or "")
    assert msg.startswith("qBittorrent 报告下载完成，但宿主机下载目录不存在：")
    assert "job_%d" % jid in msg
    assert msg.endswith("（请检查 QBT_LOCAL_SAVE_DIR / QBT_LOCAL_DOWNLOAD_DIR 映射）")
    assert fake.deleted == [], "保留 qB 种子以便排查"


# ---------------------------------------------------------------- F10 / F11
def test_qbt_transfer_dir_preflight(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    missing = tmp_path / "no-transfer"
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_TRANSFER_DIR", str(missing))
    jid = _job(fresh_db)
    made = []
    monkeypatch.setattr(qbt_local, "_QbtClient",
                        lambda *a, **k: made.append(1) or FakeQbt())
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is not True
    assert r.get("error") == "转移目录不可用：%s（请检查 QBT_LOCAL_TRANSFER_DIR）" % missing
    assert made == [], "预检失败不应连接/添加种子"


def test_qbt_download_dir_preflight(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    missing = tmp_path / "no-download"
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_DOWNLOAD_DIR", str(missing))
    jid = _job(fresh_db)
    made = []
    monkeypatch.setattr(qbt_local, "_QbtClient",
                        lambda *a, **k: made.append(1) or FakeQbt())
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is not True
    assert r.get("error") == "下载目录不可用：%s（请检查 QBT_LOCAL_DOWNLOAD_DIR）" % missing
    assert made == []


# ---------------------------------------------------------------- F12
def test_qbt_move_permission_error(fresh_db, monkeypatch, tmp_path):
    dl, tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(progress=1.0, state="uploading", size=10)
    fake.files_list = [{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}]
    _use_fake(monkeypatch, fake)
    jd, src = _place(dl, jid, "Show.S02E05.mkv")

    def _denied(a, b):
        raise PermissionError("denied")

    monkeypatch.setattr(qbt_local, "_move_file", _denied)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert "移动到转移目录失败" in str(r.get("error") or "")
    assert src.exists(), "移动失败不得删除源文件"
    assert fake.deleted == [], "移动失败不得删除 qB 种子"
    assert jd.exists(), "移动失败应保留临时目录"


# ---------------------------------------------------------------- F13
def test_qbt_multi_video_single_mode_rejected(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(progress=1.0, state="uploading", size=10)
    fake.files_list = [{"name": "E01.mkv", "size": 10, "progress": 1},
                       {"name": "E02.mkv", "size": 10, "progress": 1}]
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "E01.mkv")
    _place(dl, jid, "E02.mkv")
    r = qbt_local.run_job(jid, MAGNET, "Show.S02", "欧美剧",
                          plan=dict(PLAN, target_name="Show.S02E01.mkv"), pack=False)
    assert r.get("ok") is False
    assert r.get("error") == "种子含 2 个视频文件，但本次按单集提交；请改用整季包模式或换源"


# ---------------------------------------------------------------- F14
def test_qbt_cancel_during_download(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    state = {"n": 0}
    fake = FakeQbt(returns=[{"progress": 0.1, "state": "downloading",
                             "size": 1000, "dlspeed": 100}],
                   files=[{"name": "a.mkv", "size": 1000, "progress": 0.1}],
                   on_poll=lambda f: state.__setitem__("n", state["n"] + 1))
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "a.mkv", b"partial")
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN),
                          cancel=lambda: state["n"] >= 1)
    assert r.get("ok") is False
    assert r.get("stopped") is True
    assert (HASH, True) in fake.deleted
    assert not (dl / ("job_%d" % jid)).exists()
    row, _det = _row(jid)
    assert row.get("status") == "stopped"
    assert "已停止" in str(row.get("message") or "")


# ---------------------------------------------------------------- F15
def test_qbt_cancel_after_move_ignored(fresh_db, monkeypatch, tmp_path):
    dl, tr = _env(monkeypatch, tmp_path)
    jid = _job(fresh_db)
    fake = FakeQbt(progress=1.0, state="uploading", size=10)
    fake.files_list = [{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}]
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "Show.S02E05.mkv")
    flag = {"v": False}
    real_move = qbt_local._move_file

    def _move_then_cancel(a, b):
        out = real_move(a, b)
        flag["v"] = True
        return out

    monkeypatch.setattr(qbt_local, "_move_file", _move_then_cancel)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN),
                          cancel=lambda: flag["v"])
    assert r.get("ok") is True
    dest = tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv"
    assert dest.is_file(), "移动完成后收到取消也不得删除转移目录文件"
    row, _det = _row(jid)
    assert row.get("status") == "done"


# ---------------------------------------------------------------- F16
def test_qbt_stop_pause_fallback():
    opener = _Opener({
        "/api/v2/auth/login": _Resp("Ok."),
        "/api/v2/torrents/stop": _http_error("http://qb/api/v2/torrents/stop"),
        "/api/v2/torrents/pause": _Resp("Ok."),
        "/api/v2/torrents/start": _http_error("http://qb/api/v2/torrents/start"),
        "/api/v2/torrents/resume": _Resp("Ok."),
    })
    c = qbt_local._QbtClient("http://qb")
    c.opener = opener
    c.login()
    c.stop(HASH)
    c.start(HASH)
    paths = [urllib.parse.urlparse(r.full_url).path for r in opener.requests]
    assert paths[-4:] == ["/api/v2/torrents/stop", "/api/v2/torrents/pause",
                          "/api/v2/torrents/start", "/api/v2/torrents/resume"]


# ---------------------------------------------------------------- F17
def _assert_no_secret(r, jid):
    blob = json.dumps(r, ensure_ascii=False, default=str)
    assert "secret-value" not in blob
    row, det = _row(jid)
    assert "secret-value" not in json.dumps(row, ensure_ascii=False, default=str)
    assert "secret-value" not in json.dumps(det, ensure_ascii=False, default=str)


def test_qbt_never_logs_secret(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path)
    # 1) 登录失败
    jid = _job(fresh_db)
    _use_real(monkeypatch, _Opener({"/api/v2/auth/login": _Resp("Fails.")}))
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    _assert_no_secret(r, jid)
    # 2) 添加失败
    jid2 = _job(fresh_db)
    _use_real(monkeypatch, _Opener({
        "/api/v2/auth/login": _Resp("Ok."),
        "/api/v2/torrents/add": _Resp("Fails."),
        "/api/v2/torrents/info": _Resp("[]"),
    }))
    r2 = qbt_local.run_job(jid2, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    _assert_no_secret(r2, jid2)
    # 3) 下载超时
    jid3 = _job(fresh_db)
    fake = FakeQbt(returns=[{"progress": 0.1, "state": "downloading",
                             "size": 1000, "dlspeed": 100}],
                   files=[{"name": "a.mkv", "size": 1000, "progress": 0.1}])
    _use_fake(monkeypatch, fake)
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_TIMEOUT", "1")
    r3 = qbt_local.run_job(jid3, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    _assert_no_secret(r3, jid3)


# ---------------------------------------------------------------- 6.4 清理
def test_qbt_cleanup_temp_ttl(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_TEMP_TTL_HOURS="1")
    jid_run = fresh_db.add_job("magnet", "t", "running", "m")
    jid_done = fresh_db.add_job("magnet", "t", "done", "m")
    dir_run = dl / ("job_%d" % jid_run)
    dir_done = dl / ("job_%d" % jid_done)
    orphan = dl / "job_999999"
    for p in (dir_run, dir_done, orphan):
        p.mkdir()
        (p / "x.bin").write_bytes(b"x")
    old = time.time() - 3 * 3600
    os.utime(str(dir_done), (old, old))
    os.utime(str(orphan), (old, old))
    old_ts = time.strftime("%Y-%m-%d %H:%M:%S", time.localtime(old))
    with fresh_db.connx() as c:
        c.execute("UPDATE job SET ts=? WHERE id=?", (old_ts, jid_done))
    _use_fake(monkeypatch, FakeQbt())
    assert qbt_local.cleanup_temp_ttl() == 2
    assert dir_run.exists(), "运行中的 job 目录不得清理"
    assert not dir_done.exists()
    assert not orphan.exists()
    monkeypatch.setitem(config.ENV, "QBT_LOCAL_DOWNLOAD_DIR", str(tmp_path / "nope"))
    assert qbt_local.cleanup_temp_ttl() == 0


# ---------------------------------------------------------------- 孤儿任务接管
class _AdoptFake(FakeQbt):
    """预检与锁内复核返回 existing（孤儿种子），接管后不再 add，按 returns 轮询。"""

    def __init__(self, existing, returns, files=None, recheck=None, **kw):
        super(_AdoptFake, self).__init__(existing=existing, returns=returns,
                                         files=files, **kw)
        self._pre = 2
        self._recheck = recheck

    def info(self, info_hash):
        if self._pre > 0:
            self._pre -= 1
            if self._pre == 0 and self._recheck is not None:
                return self._recheck
            return self.existing
        if self.stopped:
            return {"hash": info_hash, "progress": 1.0, "state": self.state,
                    "size": self.size, "dlspeed": 0,
                    "save_path": self.existing.get("save_path")}
        self.polls += 1
        if self.on_poll:
            self.on_poll(self)
        item = self.returns.pop(0) if len(self.returns) > 1 else self.returns[0]
        if item is None:
            return None
        return dict(item, hash=info_hash, save_path=self.existing.get("save_path"))


def _orphan_job(fresh_db, dl, jid, hash_=HASH, status="orphaned", rid=None, place=True):
    fresh_db.update_job(jid, status, "x")
    fresh_db.set_job_remote(jid, remote_id=("qbt:" + hash_) if rid is None else rid)
    if place:
        _place(dl, jid, "Show.S02E05.mkv")
    return jid


def test_qbt_adopts_orphaned_job_torrent(fresh_db, monkeypatch, tmp_path):
    dl, tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.2, "size": 10, "dlspeed": 1}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading",
                                  "size": 10, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert fake.added == [], "接管不得重复 add"
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()
    assert (HASH, False) in fake.deleted
    assert not (dl / ("job_%d" % old)).exists()
    row, det = _row(jid)
    assert row.get("status") == "done"
    assert row.get("remote_id") == "qbt:" + HASH
    assert det.get("adopted_from") == old


def test_qbt_adopt_resumes_paused_torrent(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, status="interrupted", rid="qbt:" + HASH)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "pausedDL", "progress": 0.2, "size": 10, "dlspeed": 0}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading",
                                  "size": 10, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert fake.started == [HASH]
    assert fake.added == []


def test_qbt_no_adopt_when_old_job_not_orphaned(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, status="running")
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.2, "size": 10, "dlspeed": 1}
    fake = FakeQbt(existing=existing)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert r.get("error") == "该磁力已在 qBittorrent 队列的其他任务中，跳过重复提交"
    assert fake.added == []


@pytest.mark.parametrize("case", ["remote_mismatch", "other_root"])
def test_qbt_no_adopt_guard_cases(fresh_db, monkeypatch, tmp_path, case):
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    if case == "remote_mismatch":
        _orphan_job(fresh_db, dl, old, rid="qbt:" + "b" * 40)
        save_path = "/downloads/job_%d" % old
    else:
        _orphan_job(fresh_db, dl, old)
        save_path = "/mnt/other/job_%d" % old
    jid = _job(fresh_db)
    fake = FakeQbt(existing={"hash": HASH, "save_path": save_path,
                             "state": "downloading", "progress": 0.2,
                             "size": 10, "dlspeed": 1})
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True, case
    assert fake.added == []


def test_qbt_adopts_zero_piece_orphan_without_host_dir(fresh_db, monkeypatch, tmp_path):
    """零分片孤儿：qB 未落盘建 job_<N> 目录时仍接管，首片写出后正常完成转移。"""
    dl, tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    old_dir = dl / ("job_%d" % old)
    assert not old_dir.exists()
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "stalledDL", "progress": 0.0, "downloaded": 0,
                "size": 10, "dlspeed": 0}
    fake = _AdoptFake(existing, [{"progress": 0.0, "state": "downloading", "size": 10,
                                  "downloaded": 0, "dlspeed": 1},
                                 {"progress": 1.0, "state": "uploading", "size": 10,
                                  "downloaded": 10, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}])

    def _on_poll(_f):
        if _f.polls >= 2 and not old_dir.exists():
            _place(dl, old, "Show.S02E05.mkv")

    fake.on_poll = _on_poll
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert fake.added == [], "接管零分片孤儿不得重复 add"
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()
    assert (HASH, False) in fake.deleted
    row, det = _row(jid)
    assert row.get("status") == "done"
    assert row.get("remote_id") == "qbt:" + HASH
    assert det.get("adopted_from") == old
    assert det.get("download_path") == str(old_dir)
    assert det.get("save_path") == "/downloads/job_%d" % old


def test_qbt_adopts_zero_piece_interrupted_empty_remote_without_host_dir(
        fresh_db, monkeypatch, tmp_path):
    """interrupted + 空 remote_id 的零分片孤儿（add 后未落 remote_id 即崩溃）同样可接管。"""
    dl, tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, status="interrupted", rid="", place=False)
    old_dir = dl / ("job_%d" % old)
    assert not old_dir.exists()
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "metaDL", "progress": 0.0, "downloaded": 0,
                "size": 0, "dlspeed": 0}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading", "size": 10,
                                  "downloaded": 10, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}])

    def _on_poll(_f):
        if not old_dir.exists():
            _place(dl, old, "Show.S02E05.mkv")

    fake.on_poll = _on_poll
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert fake.added == []
    row, det = _row(jid)
    assert row.get("status") == "done"
    assert det.get("adopted_from") == old
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()


@pytest.mark.parametrize("progress", [0.0, 0.2])
def test_qbt_pruned_row_without_dir_still_skips(fresh_db, monkeypatch, tmp_path, progress):
    """旧行已裁剪且旧目录不存在：无法确认是孤儿种子，仍按其他任务跳过。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    with fresh_db.connx() as c:
        c.execute("DELETE FROM job WHERE id=?", (old,))
    assert fresh_db.get_job(old) is None
    jid = _job(fresh_db)
    fake = FakeQbt(existing={"hash": HASH, "save_path": "/downloads/job_%d" % old,
                             "state": "downloading", "progress": progress,
                             "size": 10, "dlspeed": 1})
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert "其他任务中" in str(r.get("error"))
    assert fake.added == []


def test_qbt_adopts_orphan_with_existing_dir_and_pieces(fresh_db, monkeypatch, tmp_path):
    """旧目录存在且已有分片（pieces_have>0）的普通孤儿照常接管续传。"""
    dl, tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.5, "downloaded": 5,
                "size": 10, "dlspeed": 1}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading", "size": 10,
                                  "downloaded": 10, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}],
                      pieces_have=5)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert fake.added == []
    row, det = _row(jid)
    assert row.get("status") == "done"
    assert det.get("adopted_from") == old
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()


@pytest.mark.parametrize("state", ["error", "missingFiles"])
def test_qbt_no_adopt_error_state_orphan(fresh_db, monkeypatch, tmp_path, state):
    """出错态（error/missingFiles）孤儿不接管，避免接管后 _cleanup_fail 删文件。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    jid = _job(fresh_db)
    fake = FakeQbt(existing={"hash": HASH, "save_path": "/downloads/job_%d" % old,
                             "state": state, "progress": 0.5, "size": 10,
                             "downloaded": 5, "dlspeed": 0}, pieces_have=5)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert "其他任务中" in str(r.get("error"))
    assert fake.added == []
    assert fake.deleted == []


@pytest.mark.parametrize("state", ["pausedUP", "uploading"])
def test_qbt_no_adopt_complete_orphan_missing_dir(fresh_db, monkeypatch, tmp_path, state):
    """已完成（progress>=1、已有分片）却缺目录的孤儿种子不接管，避免反复 qbt_host_dir_missing。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    jid = _job(fresh_db)
    fake = FakeQbt(existing={"hash": HASH, "save_path": "/downloads/job_%d" % old,
                             "state": state, "progress": 1.0, "size": 10,
                             "downloaded": 10, "dlspeed": 0}, pieces_have=10)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert "其他任务中" in str(r.get("error"))
    assert fake.added == []


def test_qbt_no_adopt_partial_orphan_missing_dir(fresh_db, monkeypatch, tmp_path):
    """已有分片（pieces_have>0）却缺目录的孤儿种子不接管，避免带缺失分片续传或误移。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    jid = _job(fresh_db)
    fake = FakeQbt(existing={"hash": HASH, "save_path": "/downloads/job_%d" % old,
                             "state": "downloading", "progress": 0.2, "size": 10,
                             "downloaded": 2, "dlspeed": 1}, pieces_have=2)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert "其他任务中" in str(r.get("error"))
    assert fake.added == []


def test_qbt_adopts_zero_piece_orphan_with_partial_bytes(
        fresh_db, monkeypatch, tmp_path):
    """零分片但有部分字节进度（未凑满一个分片）的孤儿仍接管（如真实 job 5271）。"""
    dl, tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    old_dir = dl / ("job_%d" % old)
    assert not old_dir.exists()
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "stalledDL", "progress": 0.000221, "downloaded": 2790524,
                "size": 11338677534, "dlspeed": 0}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading",
                                  "size": 11338677534,
                                  "downloaded": 11338677534, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}],
                      pieces_have=0)

    def _on_poll(_f):
        if not old_dir.exists():
            _place(dl, old, "Show.S02E05.mkv")

    fake.on_poll = _on_poll
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert fake.added == []
    row, det = _row(jid)
    assert row.get("status") == "done"
    assert det.get("adopted_from") == old
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()


@pytest.mark.parametrize("progress,expected", [(0.0, True), (0.2, False)])
def test_qbt_missing_dir_pieces_have_unavailable_uses_progress(
        fresh_db, monkeypatch, tmp_path, progress, expected):
    """qB 未提供 pieces_have（老版本/端点失败）时：仅 progress<=0 允许缺目录接管。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": progress,
                "downloaded": 0 if progress == 0 else 2, "size": 10, "dlspeed": 1}
    if expected:
        fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading", "size": 10,
                                      "downloaded": 10, "dlspeed": 0}],
                          files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}],
                          pieces_have=None)
        old_dir = dl / ("job_%d" % old)

        def _on_poll(_f):
            if not old_dir.exists():
                _place(dl, old, "Show.S02E05.mkv")

        fake.on_poll = _on_poll
    else:
        fake = FakeQbt(existing=existing, pieces_have=None)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    if expected:
        assert r.get("ok") is True, r
    else:
        assert r.get("skipped") is True
        assert "其他任务中" in str(r.get("error"))
    assert fake.added == []


def test_qbt_zero_piece_orphan_stall_cleans_up(fresh_db, monkeypatch, tmp_path):
    """零分片孤儿接管后仍按停滞判定清理：删种、落 fail、无目录可删不报错。"""
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_STALL="1", QBT_LOCAL_POLL="1")
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "stalledDL", "progress": 0.0, "downloaded": 0,
                "size": 10, "dlspeed": 0}
    fake = _AdoptFake(existing, [{"progress": 0.0, "state": "stalledDL", "size": 10,
                                  "downloaded": 0, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 0}])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is True
    assert r.get("skipped") is not True
    assert r.get("error") == "qBittorrent 下载停滞（超过 QBT_LOCAL_STALL=1 秒无进度）"
    assert fake.added == []
    assert (HASH, True) in fake.deleted
    row, det = _row(jid)
    assert row.get("status") == "fail"
    assert det.get("adopted_from") == old


def test_qbt_adopt_pieces_have_errors_return_none():
    """pieces_have 查询抛 HTTP/网络/未知异常时按不可用处理（返回 None），不得外泄。"""
    class _Err(object):
        def __init__(self, exc):
            self.exc = exc

        def pieces_have(self, info_hash):
            raise self.exc

    for exc in (qbt_local._QbtHttpError(404), urllib.error.URLError("down"),
                RuntimeError("boom")):
        assert qbt_local._adopt_pieces_have(_Err(exc), HASH) is None


def test_qbt_adopted_meta_dl_timeout_cleans_up(fresh_db, monkeypatch, tmp_path):
    """接管 metaDL 孤儿后元数据超时：按 dead 清理（删种 deleteFiles=true、落 fail）。"""
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_META_TIMEOUT="1", QBT_LOCAL_POLL="1")
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "metaDL", "progress": 0.0, "downloaded": 0,
                "size": 0, "dlspeed": 0}
    fake = _AdoptFake(existing, [{"progress": 0.0, "state": "metaDL", "size": 0,
                                  "downloaded": 0, "dlspeed": 0}], pieces_have=0)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("dead") is True
    assert r.get("error") == "qBittorrent 未在 1 秒内获取到磁力元数据（磁力可能已失效）"
    assert (HASH, True) in fake.deleted
    row, det = _row(jid)
    assert row.get("status") == "fail"
    assert det.get("adopted_from") == old


def test_qbt_cancel_before_adopt_leaves_orphan_untouched(fresh_db, monkeypatch, tmp_path):
    """接管前取消：只落 stopped，不删孤儿种子、不动孤儿目录。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    old_dir = dl / ("job_%d" % old)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.2, "size": 10,
                "downloaded": 2, "dlspeed": 1}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading", "size": 10,
                                  "downloaded": 10, "dlspeed": 0}], pieces_have=2)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN),
                          cancel=lambda: True)
    assert r.get("stopped") is True
    assert fake.stopped == []
    assert fake.deleted == []
    assert old_dir.is_dir()
    row, _det = _row(jid)
    assert row.get("status") == "stopped"


def test_qbt_cancel_during_adopted_download_cleans_orphan(fresh_db, monkeypatch, tmp_path):
    """接管后下载中取消：停删孤儿种子并清理孤儿目录，detail 保留 adopted_from。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    old_dir = dl / ("job_%d" % old)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.2, "size": 10,
                "downloaded": 2, "dlspeed": 1}
    fake = _AdoptFake(existing, [{"progress": 0.2, "state": "downloading", "size": 10,
                                  "downloaded": 2, "dlspeed": 1}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 0.2}],
                      pieces_have=2)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN),
                          cancel=lambda: fake.polls >= 1)
    assert r.get("stopped") is True
    assert (HASH, True) in fake.deleted
    assert not old_dir.exists()
    row, det = _row(jid)
    assert row.get("status") == "stopped"
    assert det.get("adopted_from") == old


def test_qbt_no_double_adopt_when_active_adopter_exists(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    fresh_db.add_job("magnet", "busy", "running", "m", detail={"adopted_from": old})
    jid = _job(fresh_db)
    fake = FakeQbt(existing={"hash": HASH, "save_path": "/downloads/job_%d" % old,
                             "state": "downloading", "progress": 0.2, "size": 10,
                             "dlspeed": 1})
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert "其他任务中" in str(r.get("error"))


def test_qbt_cleanup_temp_ttl_protects_adopted_dir(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_TEMP_TTL_HOURS="1")
    old = fresh_db.add_job("magnet", "old", "running", "m")
    fresh_db.update_job(old, "orphaned", "x")
    path = dl / ("job_%d" % old)
    path.mkdir()
    (path / "x.bin").write_bytes(b"x")
    old_ts = time.time() - 3 * 3600
    os.utime(str(path), (old_ts, old_ts))
    user = fresh_db.add_job("magnet", "new", "running", "m", detail={"adopted_from": old})
    _use_fake(monkeypatch, FakeQbt())
    assert qbt_local.cleanup_temp_ttl() == 0
    assert path.exists(), "被活跃任务接管的目录不得按 TTL 清理"
    fresh_db.update_job(user, "done", "x")
    assert qbt_local.cleanup_temp_ttl() == 1
    assert not path.exists()


# ---------------------------------------------------------------- 停滞按进度判定
def test_qbt_stall_when_speed_noise_but_no_progress(fresh_db, monkeypatch, tmp_path):
    _env(monkeypatch, tmp_path, QBT_LOCAL_STALL="1", QBT_LOCAL_POLL="1")
    jid = _job(fresh_db)
    fake = FakeQbt(returns=[{"progress": 0.1, "state": "downloading", "size": 1000,
                             "downloaded": 100, "dlspeed": 3}],
                   files=[{"name": "a.mkv", "size": 1000, "progress": 0.1}])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is False
    assert r.get("infra") is True
    assert r.get("error") == "qBittorrent 下载停滞（超过 QBT_LOCAL_STALL=1 秒无进度）"
    assert (HASH, True) in fake.deleted


def test_qbt_progress_growth_resets_stall_timer(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_STALL="1", QBT_LOCAL_POLL="1")
    jid = _job(fresh_db)
    fake = FakeQbt(returns=[
        {"progress": 0.2, "state": "downloading", "size": 10, "downloaded": 2, "dlspeed": 0},
        {"progress": 0.6, "state": "downloading", "size": 10, "downloaded": 6, "dlspeed": 0},
        {"progress": 1.0, "state": "uploading", "size": 10, "downloaded": 10, "dlspeed": 0},
    ], files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}])
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "Show.S02E05.mkv")
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r


def test_qbt_adopt_pruned_row_allowed(fresh_db, monkeypatch, tmp_path):
    """旧 job 行已被 prune_history 裁剪：仍按孤儿目录接管，不得永久跳过。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    with fresh_db.connx() as c:
        c.execute("DELETE FROM job WHERE id=?", (old,))
    assert fresh_db.get_job(old) is None
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.2, "size": 10, "dlspeed": 1}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading",
                                  "size": 10, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}])
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert fake.added == []
    row, det = _row(jid)
    assert row.get("status") == "done"
    assert det.get("adopted_from") == old


class _StaleAdoptFake(FakeQbt):
    """预检看到孤儿种子；锁内复核时种子已被前一接管者删除（info 返回 None）。"""

    def __init__(self, existing, **kw):
        super(_StaleAdoptFake, self).__init__(existing=existing, **kw)
        self.infos = 0

    def info(self, info_hash):
        self.infos += 1
        return self.existing if self.infos == 1 else None


def test_qbt_adopt_recheck_torrent_gone_skips(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    jid = _job(fresh_db)
    fake = _StaleAdoptFake({"hash": HASH, "save_path": "/downloads/job_%d" % old,
                            "state": "downloading", "progress": 0.2, "size": 10,
                            "dlspeed": 1})
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert "其他任务中" in str(r.get("error"))
    assert fake.added == []
    row, _det = _row(jid)
    assert row.get("status") == "skipped"


def test_qbt_adopt_recheck_row_changed_skips(fresh_db, monkeypatch, tmp_path):
    """预检后旧任务行状态被改写（不再是 orphaned/interrupted）→ 锁内复核拒绝接管。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.2, "size": 10, "dlspeed": 1}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading",
                                  "size": 10, "dlspeed": 0}])
    _use_fake(monkeypatch, fake)

    def _changed_after_precheck():
        fresh_db.update_job(old, "running", "x")
        return set()

    monkeypatch.setattr(qbt_local, "_active_adopted_ids", _changed_after_precheck)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert fake.added == []


def test_qbt_adopt_recheck_dir_removed_still_adopts(fresh_db, monkeypatch, tmp_path):
    """预检后旧目录被删（零分片或尚未落盘）：qB 种子仍正常时不因缺目录放弃接管。"""
    dl, tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    old_dir = dl / ("job_%d" % old)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.1, "size": 10, "downloaded": 1,
                "dlspeed": 1}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading", "size": 10,
                                  "downloaded": 10, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}])
    _use_fake(monkeypatch, fake)

    def _rm_dir_after_precheck():
        shutil.rmtree(str(old_dir), ignore_errors=True)
        return set()

    def _on_poll(_f):
        if _f.polls >= 1 and not old_dir.exists():
            _place(dl, old, "Show.S02E05.mkv")

    fake.on_poll = _on_poll
    monkeypatch.setattr(qbt_local, "_active_adopted_ids", _rm_dir_after_precheck)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert fake.added == []
    row, det = _row(jid)
    assert row.get("status") == "done"
    assert det.get("adopted_from") == old
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()


def test_qbt_adopt_recheck_pieces_appeared_skips(fresh_db, monkeypatch, tmp_path):
    """预检时零分片缺目录，锁内复核时 qB 已有分片且仍缺目录 → 拒绝接管。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, place=False)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.2, "size": 10, "downloaded": 2,
                "dlspeed": 1}
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading", "size": 10,
                                  "downloaded": 10, "dlspeed": 0}], pieces_have=0)
    _use_fake(monkeypatch, fake)

    def _pieces_appeared():
        fake.pieces_have_value = 2
        return set()

    monkeypatch.setattr(qbt_local, "_active_adopted_ids", _pieces_appeared)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert "其他任务中" in str(r.get("error"))
    assert fake.added == []
    row, _det = _row(jid)
    assert row.get("status") == "skipped"


def test_qbt_adopt_recheck_paused_resumes_with_fresh_state(fresh_db, monkeypatch, tmp_path):
    """预检时下载中、锁内复核时已暂停：按复核状态补调 start 恢复下载。"""
    dl, tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.5, "size": 10,
                "downloaded": 5, "dlspeed": 1}
    recheck = dict(existing, state="pausedDL")
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading", "size": 10,
                                  "downloaded": 10, "dlspeed": 0}],
                      files=[{"name": "Show.S02E05.mkv", "size": 10, "progress": 1}],
                      recheck=recheck, pieces_have=5)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05.1080p.mkv", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r
    assert HASH in fake.started
    assert fake.added == []
    row, det = _row(jid)
    assert row.get("status") == "done"
    assert det.get("adopted_from") == old
    assert (tr / "欧美剧" / "Show (2025)" / "Season 2" / "Show.S02E05.mkv").is_file()


@pytest.mark.parametrize("state", ["error", "missingFiles"])
def test_qbt_adopt_recheck_error_state_skips(fresh_db, monkeypatch, tmp_path, state):
    """预检后种子转入 error/missingFiles → 锁内复核拒绝接管，不删文件。"""
    dl, _tr = _env(monkeypatch, tmp_path)
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    old_dir = dl / ("job_%d" % old)
    jid = _job(fresh_db)
    existing = {"hash": HASH, "save_path": "/downloads/job_%d" % old,
                "state": "downloading", "progress": 0.5, "size": 10,
                "downloaded": 5, "dlspeed": 1}
    recheck = dict(existing, state=state)
    fake = _AdoptFake(existing, [{"progress": 1.0, "state": "uploading", "size": 10,
                                  "downloaded": 10, "dlspeed": 0}],
                      recheck=recheck, pieces_have=5)
    _use_fake(monkeypatch, fake)
    r = qbt_local.run_job(jid, MAGNET, "Show.S02E05", "欧美剧", plan=dict(PLAN))
    assert r.get("skipped") is True
    assert "其他任务中" in str(r.get("error"))
    assert fake.added == []
    assert fake.deleted == []
    assert old_dir.is_dir()


def test_qbt_cleanup_ttl_protects_orphan_with_live_torrent(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_TEMP_TTL_HOURS="1")
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    path = dl / ("job_%d" % old)
    old_ts = time.time() - 3 * 3600
    os.utime(str(path), (old_ts, old_ts))
    fake = FakeQbt(existing={"hash": HASH, "save_path": "/downloads/job_%d" % old,
                             "state": "downloading", "progress": 0.3, "size": 10,
                             "dlspeed": 1})
    _use_fake(monkeypatch, fake)
    assert qbt_local.cleanup_temp_ttl() == 0
    assert path.exists(), "qB 种子仍在下载的孤儿目录不得按 TTL 清理"
    fake.existing = None  # 种子里已不存在 → 可清理
    assert qbt_local.cleanup_temp_ttl() == 1
    assert not path.exists()


def test_qbt_cleanup_ttl_skips_when_torrent_query_fails(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_TEMP_TTL_HOURS="1")
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    path = dl / ("job_%d" % old)
    old_ts = time.time() - 3 * 3600
    os.utime(str(path), (old_ts, old_ts))

    class _BoomQbt(FakeQbt):
        def list_info(self):
            raise qbt_local._QbtError("boom")

    _use_fake(monkeypatch, _BoomQbt())
    assert qbt_local.cleanup_temp_ttl() == 0
    assert path.exists()


def test_qbt_cleanup_ttl_keeps_dir_when_qbt_login_fails(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_TEMP_TTL_HOURS="1")
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    path = dl / ("job_%d" % old)
    old_ts = time.time() - 3 * 3600
    os.utime(str(path), (old_ts, old_ts))
    _use_fake(monkeypatch, FakeQbt(login_error=qbt_local._QbtError("login failed")))
    assert qbt_local.cleanup_temp_ttl() == 0
    assert path.exists(), "qB 登录失败无法确认种子状态时不得删目录"


def test_qbt_cleanup_ttl_protects_interrupted_empty_remote(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_TEMP_TTL_HOURS="1")
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old, status="interrupted", rid="")
    path = dl / ("job_%d" % old)
    old_ts = time.time() - 3 * 3600
    os.utime(str(path), (old_ts, old_ts))
    fake = FakeQbt(existing={"hash": HASH, "save_path": "/downloads/job_%d" % old,
                             "state": "downloading", "progress": 0.3, "size": 10,
                             "dlspeed": 1})
    _use_fake(monkeypatch, fake)
    assert qbt_local.cleanup_temp_ttl() == 0
    assert path.exists()
    fake.existing = None
    assert qbt_local.cleanup_temp_ttl() == 1
    assert not path.exists()


def test_qbt_cleanup_ttl_protects_pruned_row_with_live_torrent(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_TEMP_TTL_HOURS="1")
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    with fresh_db.connx() as c:
        c.execute("DELETE FROM job WHERE id=?", (old,))
    path = dl / ("job_%d" % old)
    old_ts = time.time() - 3 * 3600
    os.utime(str(path), (old_ts, old_ts))
    fake = FakeQbt(existing={"hash": HASH, "save_path": "/downloads/job_%d" % old,
                             "state": "downloading", "progress": 0.3, "size": 10,
                             "dlspeed": 1})
    _use_fake(monkeypatch, fake)
    assert qbt_local.cleanup_temp_ttl() == 0
    assert path.exists()
    fake.existing = None
    assert qbt_local.cleanup_temp_ttl() == 1
    assert not path.exists()


def test_qbt_cleanup_ttl_sees_adopter_registered_mid_scan(fresh_db, monkeypatch, tmp_path):
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_TEMP_TTL_HOURS="1")
    old = _job(fresh_db)
    _orphan_job(fresh_db, dl, old)
    path = dl / ("job_%d" % old)
    old_ts = time.time() - 3 * 3600
    os.utime(str(path), (old_ts, old_ts))
    real_active = qbt_local._job_active

    def _active_then_adopt(jid):
        if jid == old:
            fresh_db.add_job("magnet", "new", "running", "m",
                             detail={"adopted_from": old})
        return real_active(jid)

    monkeypatch.setattr(qbt_local, "_job_active", _active_then_adopt)
    assert qbt_local.cleanup_temp_ttl() == 0
    assert path.exists()


def test_qbt_progress_fallback_without_downloaded_field(fresh_db, monkeypatch, tmp_path):
    """qB 未给 downloaded（或滞后）时按 progress*size 判定进度增长，不误判停滞。"""
    dl, _tr = _env(monkeypatch, tmp_path, QBT_LOCAL_STALL="1", QBT_LOCAL_POLL="1")
    jid = _job(fresh_db)
    fake = FakeQbt(returns=[
        {"progress": 0.2, "state": "downloading", "size": 100, "dlspeed": 0},
        {"progress": 0.6, "state": "downloading", "size": 100, "dlspeed": 0},
        {"progress": 1.0, "state": "uploading", "size": 100, "dlspeed": 0},
    ], files=[{"name": "Show.S02E05.mkv", "size": 100, "progress": 1}])
    _use_fake(monkeypatch, fake)
    _place(dl, jid, "Show.S02E05.mkv")
    r = qbt_local.run_job(jid, MAGNET, "Show", "欧美剧", plan=dict(PLAN))
    assert r.get("ok") is True, r

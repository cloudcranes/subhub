"""v2.30.1：123 分片上传失败重试（requests_put + upload_file 片级重试）。

低带宽链路上单次预签名 PUT 偶发超时/断连，不能直接判整文件失败。
"""
import io
import os

from integrations import pan123


class _Resp:
    def __init__(self, status):
        self.status = status

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_requests_put_retries_then_succeeds(monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        assert timeout == pan123._PUT_TIMEOUT
        if calls["n"] < 3:
            raise OSError("connection reset")
        return _Resp(200)

    monkeypatch.setattr(pan123.time, "sleep", lambda s: None)
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert pan123.requests_put("http://x/put", b"abc") == 200
    assert calls["n"] == 3


def test_requests_put_all_fail_returns_none(monkeypatch):
    calls = {"n": 0}

    def fake_urlopen(req, timeout=None):
        calls["n"] += 1
        raise TimeoutError("timed out")

    monkeypatch.setattr(pan123.time, "sleep", lambda s: None)
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    assert pan123.requests_put("http://x/put", b"abc") is None
    assert calls["n"] == 3
    assert "timed out" in pan123._LAST_PUT_ERROR["error"]


def _fake_req_factory(complete_file_id="777"):
    def fake_req(url, body=None, auth=True, timeout=30):
        if url.endswith("/s3_upload_object/auth") or url.endswith("s3_repare_upload_parts_batch"):
            return {"code": 0, "data": {"presignedUrls": {"1": "http://x/part1"}}}
        if url.endswith("/b/api/file/upload_complete/v2"):
            return {"code": 0, "data": {"file_info": {"FileId": complete_file_id}}}
        raise AssertionError("unexpected _req %s" % url)

    return fake_req


def test_upload_file_recovers_from_transient_put_failure(monkeypatch, tmp_path):
    p = tmp_path / "ep02.mkv"
    p.write_bytes(b"x" * 1024)

    monkeypatch.setattr(pan123, "upload_request",
                        lambda *a, **k: {"Key": "k", "StorageNode": "n",
                                         "Bucket": "b", "UploadId": "u"})
    monkeypatch.setattr(pan123, "_req", _fake_req_factory("777"))

    # 保留真实 requests_put，仅让底层 urlopen 首次抛错：验证片级重试在
    # upload_file 视角下把一次瞬时失败吞掉，最终仍上传成功。
    seq = {"n": 0}

    def fake_urlopen(req, timeout=None):
        assert req.get_method() == "PUT"
        seq["n"] += 1
        if seq["n"] == 1:
            raise OSError("transient reset")
        return _Resp(200)

    monkeypatch.setattr(pan123.time, "sleep", lambda s: None)
    import urllib.request
    monkeypatch.setattr(urllib.request, "urlopen", fake_urlopen)

    ok, fid, msg = pan123.upload_file(str(p), 0, name="ep02.mkv")
    assert ok is True and fid == "777"
    assert seq["n"] == 2


def test_upload_file_reports_retry_exhausted(monkeypatch, tmp_path):
    p = tmp_path / "ep02.mkv"
    p.write_bytes(b"y" * 1024)

    monkeypatch.setattr(pan123, "upload_request",
                        lambda *a, **k: {"Key": "k", "StorageNode": "n",
                                         "Bucket": "b", "UploadId": "u"})
    monkeypatch.setattr(pan123, "_req", _fake_req_factory())
    monkeypatch.setattr(pan123, "requests_put", lambda url, data, tries=3: None)

    ok, fid, msg = pan123.upload_file(str(p), 0, name="ep02.mkv")
    assert ok is False and fid == ""
    assert "第 1 片上传失败" in msg
    assert "已重试 %d 次" % pan123._PUT_TRIES in msg

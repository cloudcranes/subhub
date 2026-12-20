# -*- coding: utf-8 -*-
"""教父资源站客户端通用行为（保留 123 分享搜索所需的底层能力）。"""
from integrations import jiaofu


def test_get_retry_retries_timeout_then_succeeds(monkeypatch):
    calls = []

    class _R:
        status_code = 200
        text = "ok"

    def fake_get(s, path):
        calls.append(path)
        if len(calls) == 1:
            raise TimeoutError("timed out")
        return _R()

    monkeypatch.setattr(jiaofu, "_get", fake_get)
    monkeypatch.setattr(jiaofu.time, "sleep", lambda _x: None)
    r = jiaofu._get_retry(object(), "/search?q=x", tries=2)
    assert r.text == "ok"
    assert len(calls) == 2

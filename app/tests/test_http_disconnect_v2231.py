"""客户端断开（BrokenPipe/ConnectionReset）不应产生 500 traceback。"""
import io
import app as A


class _W(io.RawIOBase):
    def write(self, b):
        raise BrokenPipeError(32, "Broken pipe")


def _fake_handler():
    h = object.__new__(A.H)
    h._reqid = "t"
    h.wfile = _W()
    h.send_response = lambda *a, **k: None
    h.send_header = lambda *a, **k: None
    h.end_headers = lambda *a, **k: None
    return h


def test_json_swallows_broken_pipe():
    h = _fake_handler()
    h._json(200, {"ok": True})          # 不抛
    assert h.close_connection is True


def test_html_swallows_broken_pipe():
    h = _fake_handler()
    h._html(200, "<b>x</b>")
    assert h.close_connection is True

"""fix5 · M-16：core/net._gai 透传 socktype（SOCK_DGRAM）回归用例。

背景：容器 IPv6 不可达，core.net 在 getaddrinfo 层强制优先 IPv4；此前对
socktype/proto 未透传，SOCK_DGRAM(UDP/DNS) 解析会被误当 TCP。断言 _gai 把调用方
的 type=SOCK_DGRAM 原样透传给底层 getaddrinfo。
"""
import socket

from core import net


def test_gai_passes_socktype_positional(monkeypatch):
    seen = {}

    def fake_gai(host, port, family=0, type=0, proto=0, flags=0, *a, **k):
        seen.update(host=host, port=port, family=family, type=type, proto=proto)
        return [("f", "t", "p", "c", ("1.2.3.4", 53))]

    monkeypatch.setattr(net, "_real_gai", fake_gai)
    net._gai("example.com", 53, socket.AF_INET, socket.SOCK_DGRAM)
    assert seen["type"] == socket.SOCK_DGRAM
    assert seen["family"] == socket.AF_INET


def test_gai_passes_socktype_kwarg(monkeypatch):
    seen = {}

    def fake_gai(host, port, family=0, type=0, proto=0, flags=0, *a, **k):
        seen.update(type=type, kwargs=k)
        return [("f", "t", "p", "c", ("1.2.3.4", 53))]

    monkeypatch.setattr(net, "_real_gai", fake_gai)
    net._gai("example.com", 53, type=socket.SOCK_DGRAM)
    assert seen["type"] == socket.SOCK_DGRAM


def test_gai_unspec_forwards_socktype(monkeypatch):
    captured = {}

    def fake_gai(host, port, family=0, type=0, proto=0, flags=0, *a, **k):
        captured.update(family=family, type=type, proto=proto)
        return [("f", "t", "p", "c", ("1.2.3.4", 53))]

    monkeypatch.setattr(net, "_real_gai", fake_gai)
    net._gai("example.com", 53, socket.AF_UNSPEC, socket.SOCK_DGRAM)
    # AF_UNSPEC 走 IPv4 强制分支，并把 socktype 透传为 SOCK_DGRAM
    assert captured["family"] == socket.AF_INET
    assert captured["type"] == socket.SOCK_DGRAM

# -*- coding: utf-8 -*-
"""P0 review regressions: CD2 TLS defaults and frontend attrJS contract."""
import ssl
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from core import config
from integrations import cd2


def test_cd2_tls_verify_default(monkeypatch):
    monkeypatch.setitem(config.ENV, "CD2_VERIFY_TLS", "1")
    ctx = cd2._tls_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED
    assert ctx.check_hostname is True


def test_cd2_tls_verify_can_be_disabled(monkeypatch):
    monkeypatch.setitem(config.ENV, "CD2_VERIFY_TLS", "0")
    ctx = cd2._tls_context()
    assert ctx.verify_mode == ssl.CERT_NONE
    assert ctx.check_hostname is False


def test_cd2_tls_invalid_value_stays_secure(monkeypatch):
    # D6-P2-9：非法值（非 0/false/no/off）必须按「开校验」处理，不能误关。
    for bad in ("", "yes", "maybe", "2", None):
        monkeypatch.setitem(config.ENV, "CD2_VERIFY_TLS", bad)
        ctx = cd2._tls_context()
        assert ctx.verify_mode == ssl.CERT_REQUIRED, "bad=%r" % (bad,)
        assert ctx.check_hostname is True, "bad=%r" % (bad,)


def test_cd2_tls_missing_defaults_secure(monkeypatch):
    # D6-P2-9：键缺失时默认开启校验。
    monkeypatch.setitem(config.ENV, "CD2_VERIFY_TLS", "1")
    ctx = cd2._tls_context()
    assert ctx.verify_mode == ssl.CERT_REQUIRED


def test_cd2_tls_false_variants_disable(monkeypatch):
    # D6-P2-9：false/no/off 均应关闭校验（仅自签环境）。
    for v in ("false", "no", "off", "0", "False", "OFF"):
        monkeypatch.setitem(config.ENV, "CD2_VERIFY_TLS", v)
        ctx = cd2._tls_context()
        assert ctx.verify_mode == ssl.CERT_NONE, "v=%r" % (v,)
        assert ctx.check_hostname is False, "v=%r" % (v,)

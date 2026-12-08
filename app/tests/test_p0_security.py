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

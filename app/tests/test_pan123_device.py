import json
import os
import sys

import pytest

from integrations import pan123


@pytest.mark.skipif(sys.platform == "win32", reason="POSIX 0600 权限位断言，Windows 不适用")
def test_device_uuid_persists_and_is_sent_on_login_headers(tmp_path, monkeypatch):
    env = tmp_path / ".env"
    env.write_text("", encoding="utf-8")
    monkeypatch.setenv("SUBHUB_ENV", str(env))
    monkeypatch.setattr(pan123, "_UUID", "")

    first = pan123._device_uuid()
    assert first
    saved = json.loads((tmp_path / "pan123_device.json").read_text(encoding="utf-8"))
    assert saved["uuid"] == first
    assert (tmp_path / "pan123_device.json").stat().st_mode & 0o777 == 0o600

    monkeypatch.setattr(pan123, "_UUID", "")
    assert pan123._device_uuid() == first
    assert pan123._headers(auth=False)["LoginUuid"] == first


def test_forced_login_has_cooldown(monkeypatch):
    monkeypatch.setattr(pan123, "_TOKEN", {"token": "tok", "ts": 0.0, "exp": 9e12})
    monkeypatch.setattr(pan123, "_LAST_LOGIN", __import__("time").time())
    monkeypatch.setattr(pan123, "_req", lambda *a, **k: (_ for _ in ()).throw(AssertionError("must not relogin")))
    assert pan123.login(force=True) == "tok"

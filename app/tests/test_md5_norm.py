"""MD5 归一化：hex32 / base64(16字节) / 别名字段，覆盖 quark 与 pan123，防跨云秒传漏命中。"""
import base64

from integrations import pan123, quark
from services import fast123


HEX = "d41d8cd98f00b204e9800998ecf8427e"
B64 = base64.b64encode(bytes.fromhex(HEX)).decode()   # '1B2M2Y8AsgTpgAmY7PhCfg=='


def test_hex_passthrough():
    assert pan123.decode_md5(HEX) == HEX
    assert quark._decode_md5(HEX) == HEX
    assert fast123._norm_md5(HEX) == HEX


def test_uppercase_lowered():
    assert pan123.decode_md5(HEX.upper()) == HEX
    assert quark._decode_md5(HEX.upper()) == HEX


def test_base64_decoded_to_hex():
    assert "==" in B64
    assert pan123.decode_md5(B64) == HEX
    assert quark._decode_md5(B64) == HEX
    assert fast123._norm_md5(B64) == HEX


def test_len32_non_hex_kept():
    # 123 etag 恰为 32 位，保持旧行为（不因非 hex 被丢弃）
    s = "z" * 32
    assert pan123.decode_md5(s) == s
    assert quark._decode_md5(s) == s


def test_invalid_and_empty():
    for bad in ("", None, "abc", "not-a-md5-value-xyz"):
        assert pan123.decode_md5(bad) == ""
        assert quark._decode_md5(bad) == ""


def test_consistency_between_modules():
    cases = [HEX, HEX.upper(), B64, "", "abc", "z" * 32]
    for c in cases:
        assert pan123.decode_md5(c) == quark._decode_md5(c)

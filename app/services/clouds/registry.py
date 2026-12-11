"""适配器注册表：统一暴露已注册的云端适配器与固定回退顺序。"""
from .quark import QuarkAdapter
from .aliyun import AliAdapter
from .xunlei import XlAdapter
from .dest123 import Dest123

ADAPTERS = {a.key: a for a in (QuarkAdapter(), AliAdapter(), XlAdapter())}

FALLBACK_ORDER = ("quark", "xunlei", "aliyun")

_DEST = Dest123()


def dest():
    """123 目标侧适配器单例。"""
    return _DEST


def get(key):
    return ADAPTERS.get(key)


def all():
    return list(ADAPTERS.values())


def enabled():
    return [a for a in all() if a.enabled()]


def fallback_adapters():
    return [ADAPTERS[k] for k in FALLBACK_ORDER if k in ADAPTERS]

"""云端转存适配器包（Phase A：只做抽象封装，零行为变更）。"""
from .base import CloudAdapter
from .dest123 import Dest123
from . import registry

__all__ = ["CloudAdapter", "Dest123", "registry"]

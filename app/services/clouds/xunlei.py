"""迅雷源适配器：委托 transfer 的 _xl_* / _apply_xl（无候选概念）。"""
from .base import CloudAdapter


class XlAdapter(CloudAdapter):
    key = "xunlei"
    label = "迅雷源"
    via = "xunlei"
    msg_prefix = "迅雷源转存"
    default_limit = 0
    supports_candidates = False

    def enabled(self):
        from services import transfer
        return transfer._xl_enabled()

    def primary(self):
        return False

    def stage_trees(self, sub, target_name, needed=None):
        from services import transfer
        return transfer._xl_stage_trees(sub, target_name, needed)

    def copy_group(self, t, picks, category, target_name):
        from services import transfer
        return transfer._copy_xl_group(t, picks, category, target_name)

    def apply(self, sub, target_name, need_labels=None):
        from services import transfer
        return transfer._apply_xl(sub, target_name, need_labels)

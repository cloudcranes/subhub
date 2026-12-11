"""夸克网盘适配器：委托 transfer 的 _quark_* / _apply_quark。"""
from .base import CloudAdapter


class QuarkAdapter(CloudAdapter):
    key = "quark"
    label = "夸克网盘"
    via = "quark"
    msg_prefix = "夸克网盘转存"
    default_limit = 6
    supports_candidates = True

    def enabled(self):
        from services import transfer
        return transfer._quark_enabled()

    def primary(self):
        from services import transfer
        return transfer._quark_primary()

    def candidates(self, sub, limit=None):
        from services import transfer
        return transfer._quark_candidates(sub, limit or 6)

    def stage_trees(self, sub, target_name, needed=None):
        from services import transfer
        return transfer._quark_stage_trees(sub, target_name, needed)

    def plan_payload(self, sub, tn, apply, ranking_pub):
        from services import transfer
        return transfer._quark_plan_payload(sub, tn, apply, ranking_pub)

    def find_target(self, cat, target_name):
        from services import transfer
        return transfer._quark_find_target(cat, target_name)

    def copy_group(self, t, picks, category, target_name):
        from services import transfer
        return transfer._copy_quark_group(t, picks, category, target_name)

    def apply(self, sub, target_name, need_labels=None):
        from services import transfer
        return transfer._apply_quark(sub, target_name, need_labels)

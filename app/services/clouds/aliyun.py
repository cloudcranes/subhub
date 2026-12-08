"""阿里云盘适配器：委托 transfer 的 _ali_* / _apply_ali。"""
from .base import CloudAdapter


class AliAdapter(CloudAdapter):
    key = "aliyun"
    label = "阿里云盘"
    via = "aliyun"
    msg_prefix = "阿里云盘转存"
    default_limit = 4
    supports_candidates = True

    def enabled(self):
        from services import transfer
        return transfer._ali_enabled()

    def primary(self):
        return False

    def candidates(self, sub, limit=None):
        from services import transfer
        return transfer._ali_candidates(sub, limit or 4)

    def stage_trees(self, sub, target_name, needed=None):
        from services import transfer
        return transfer._ali_stage_trees(sub, target_name, needed)

    def plan_payload(self, sub, tn, apply, ranking_pub):
        from services import transfer
        return transfer._ali_plan_payload(sub, tn, apply, ranking_pub)

    def find_target(self, cat, target_name):
        from services import transfer
        return transfer._ali_find_target(cat, target_name)

    def copy_group(self, t, picks, category, target_name):
        from services import transfer
        return transfer._copy_ali_group(t, picks, category, target_name)

    def apply(self, sub, target_name, need_labels=None):
        from services import transfer
        return transfer._apply_ali(sub, target_name, need_labels)

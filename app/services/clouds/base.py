"""云端转存适配器抽象基类。

设计要点：transfer.py 顶层会 ``from services.clouds import registry``，因此本包
所有对 transfer 的调用都必须在方法体内懒导入（``from services import transfer``），
避免 import 期的循环依赖。
"""


class CloudAdapter:
    """单个云盘源的转存适配器。子类覆盖类属性并实现对应的委托方法。"""

    key = ""
    label = ""
    via = ""
    msg_prefix = ""
    default_limit = 0
    supports_candidates = False

    def enabled(self):
        raise NotImplementedError

    def primary(self):
        return False

    def candidates(self, sub, limit=None):
        return []

    def stage_trees(self, sub, target_name, needed=None):
        return []

    # —— 完整生命周期协议（P2-3 二阶段）：以下默认未实现，由支持该阶段的子类覆盖 ——

    def plan_payload(self, sub, tn, apply, ranking_pub):
        """仅用本云源生成预演结果（无可用树返回 None）。子类覆盖。"""
        raise NotImplementedError

    def find_target(self, cat, target_name):
        """在 123 定位/创建目标剧目录，返回 (展示名, path|folder_id)。子类覆盖。"""
        raise NotImplementedError

    def copy_group(self, t, picks, category, target_name):
        """把单组 picks 从本云源转存到 123。子类覆盖。"""
        raise NotImplementedError

    def apply(self, sub, target_name, need_labels=None):
        raise NotImplementedError

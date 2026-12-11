"""123 云盘目标侧适配器（P2-3 三阶段：主链路抽象）。

把 123 目标侧（候选聚合 / 建组保存 / 落盘搬移）抽为 Dest123 适配器，
transfer.py 调用边统一走 `registry.dest().<method>(...)`。
被委托函数体（_candidates/_save_pan123_group/_move_picks_from_tmp）零改动；
方法体内懒 `from services import transfer` 以保持无循环导入。
"""


class Dest123:
    key = "pan123"
    label = "123云盘"
    role = "destination"

    def candidates(self, sub):
        """123 候选聚合（CloudSaver+PanSou 合并后的统一入口）。"""
        from services import transfer
        return transfer._candidates(sub)

    def save_group(self, t, picks, category, target_name):
        from services import transfer
        return transfer._save_pan123_group(t, picks, category, target_name)

    def move_group(self, tmp_path, category, target_name, picks, apply,
                   needed_bytes=0, share_hash="", source="cloudsaver"):
        from services import transfer
        return transfer._move_picks_from_tmp(
            tmp_path, category, target_name, picks, apply,
            needed_bytes=needed_bytes, share_hash=share_hash, source=source)

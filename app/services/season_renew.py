"""上下季自动续订（v2.57.0 起停用）。

v2.57.0 架构调整：MoviePilot 是订阅的唯一来源，新一季由 MoviePilot 订阅管理；
SubHub 不再自动创建下一季订阅，也不再因“等待下一季”而暂缓归档已补齐的订阅。
归档前判定入口保留为兼容层：始终允许归档，不查询 TMDB、不写库、不发续订通知。
"""
DEFAULT_SETTINGS = {
    "enabled": False,
    "auto_create_next": False,
    "prevent_early_archive": False,
}
_DISABLED_MSG = "订阅统一由 MoviePilot 管理，SubHub 已停用上下季自动续订"


def _int(v, default=0):
    try:
        return int(v)
    except Exception:
        return default


def get_settings():
    """返回停用态设置（保留接口与字段，兼容旧前端/脚本）。"""
    return dict(DEFAULT_SETTINGS)


def save_settings(patch):
    """拒绝修改：续订开关已移除；返回 (settings, error)。"""
    return get_settings(), _DISABLED_MSG


def _base_result(sub):
    return {
        "allow_archive": True,
        "reason": "",
        "want_season": _int((sub or {}).get("season"), 0),
        "status": "",
        "ongoing": False,
        "pending_seasons": [],
        "next_season": 0,
        "next_sid": 0,
        "next_status": "",
        "created": False,
        "error": "",
    }


def before_archive(sub, completion=None, detail=None, now=None):
    """归档前评估：MoviePilot 托管模式下始终允许归档，不再生成下一季订阅。"""
    info = _base_result(sub)
    if not sub:
        info["reason"] = "missing"
        return info
    if str(sub.get("media_type") or "tv").strip().lower() == "movie":
        info["reason"] = "movie"
        return info
    info["reason"] = "mp_managed"
    return info


def _ensure_next(sub, detail, next_sn, next_obj, today, now_ts=None):
    """兼容旧调用点：不再创建订阅，直接返回禁用状态。"""
    return 0, False, "disabled", _DISABLED_MSG

"""本机 qBittorrent 磁力下载服务（测试先行的最小桩）。

正式实现（Build 步骤）将在这里提供：
- `_QbtClient`：qB WebUI v2 客户端（登录、add、info、files、stop/start、delete）；
- `run_job`：添加 magnet → 轮询进度 → 停种 → 移入转移目录 → 删除种子；
- `_parse_info_hash`、`_move_file`、`cleanup_temp_ttl` 等辅助函数。

本桩只保留测试需要的名字与注入缝，全部行为抛 NotImplementedError：
- `_QbtClient(base, user, passwd, opener=None)`；测试通过给实例赋 `opener`
  注入假 HTTP 层（响应对象需兼容 urllib：`.status`、`.read()`、`.headers.get()`，
  4xx/5xx 由 opener 抛 `urllib.error.HTTPError`）。
- `_QbtClient.add(url, savepath, category)` 返回 qB 响应文本（成功为 `"Ok."`）。
- `run_job(job_id, url, name, category, plan=None, name_map=None, pack=False, cancel=None)`
  返回 `{ok, msg/error, detail, ...}`，具体契约见规格第 6 节。
"""

import os
import shutil

from core import config, db  # noqa: F401  测试与实现都通过模块属性 monkeypatch


class _QbtClient(object):
    """qBittorrent WebUI v2 客户端（桩）。"""

    def __init__(self, base=None, user=None, passwd=None, opener=None):
        self.base = str(base if base is not None
                         else config.g("QBT_LOCAL_URL", "")).rstrip("/")
        self.user = user if user is not None else config.g("QBT_LOCAL_USER", "")
        self.passwd = passwd if passwd is not None else config.g("QBT_LOCAL_PASS", "")
        self.opener = opener

    def _open(self, req, timeout=30):
        raise NotImplementedError("qbt_local 尚未实现（测试先行）")

    def login(self):
        raise NotImplementedError("qbt_local 尚未实现（测试先行）")

    def add(self, url, savepath, category="subhub"):
        raise NotImplementedError("qbt_local 尚未实现（测试先行）")

    def info(self, info_hash):
        raise NotImplementedError("qbt_local 尚未实现（测试先行）")

    def files(self, info_hash):
        raise NotImplementedError("qbt_local 尚未实现（测试先行）")

    def stop(self, info_hash):
        raise NotImplementedError("qbt_local 尚未实现（测试先行）")

    def start(self, info_hash):
        raise NotImplementedError("qbt_local 尚未实现（测试先行）")

    def delete(self, info_hash, delete_files=False):
        raise NotImplementedError("qbt_local 尚未实现（测试先行）")


def enabled():
    """QBT_LOCAL_ENABLED=1 才启用；默认关闭。"""
    raise NotImplementedError("qbt_local 尚未实现（测试先行）")


def check_required_config():
    """返回缺失的必需键名列表（空表示齐备）。"""
    raise NotImplementedError("qbt_local 尚未实现（测试先行）")


def require_config():
    """配置缺失时抛 RuntimeError，消息含缺失键名。"""
    raise NotImplementedError("qbt_local 尚未实现（测试先行）")


def _parse_info_hash(magnet):
    """从 magnet 解析 40 位小写 hex info_hash；无 btih 返回空串。"""
    raise NotImplementedError("qbt_local 尚未实现（测试先行）")


def _move_file(src, dest):
    """把 src 移/复制到 dest，返回 {src, dest, how}；跨文件系统用 .part 原子落地。"""
    raise NotImplementedError("qbt_local 尚未实现（测试先行）")


def run_job(job_id, url, name, category, plan=None, name_map=None, pack=False, cancel=None):
    """本机 qBittorrent 下载到转移目录的后台任务入口。"""
    raise NotImplementedError("qbt_local 尚未实现（测试先行）")


def cleanup_temp_ttl(max_age_hours=None):
    """清理孤儿临时下载目录，返回清理数量。"""
    raise NotImplementedError("qbt_local 尚未实现（测试先行）")

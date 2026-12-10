"""subhub 配置：从同目录 .env 读取（密钥全部运行时取，不硬编码）。"""
import os

_ENV_PATH = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), ".env")

# 可选的本地默认值：即使 .env 没有该键，设置页也能首次保存（否则 POST 会被忽略）。
_DEFAULTS = {
    # R1：迅雷云盘转存链路已废弃（PAN_XL=0 / CD2_OFFLINE_ENABLED=0），默认值不再带上 xunlei，
    # 否则新装或 .env 丢失时会把已废弃链路重新打开。旧 .env 里显式写了 xunlei 的不受影响。
    "PAN_TRANSFER_SOURCES": "123",
    "XUNLEI_CLOUD_TOKEN": "",
    "XUNLEI_TRASH_AUTO": "0",
    "XUNLEI_TRASH_THRESHOLD_GB": "200",
    "XUNLEI_TRASH_INTERVAL_H": "24",
    "MAGNET_SEARCH_ENABLED": "1",
    "MAGNET_SEARCH_SOURCES": "jiaofu",
    # v2.29.0：PanSou 源可见性与排除（无服务端过滤，客户端按 item.source 后过滤）
    "PANSOU_EXCLUDE_SOURCES": "dy4k,kkv",
    "PANSOU_HEALTH_TTL": "60",
    "MAGNET_SEARCH_TIMEOUT": "6",
    # v2.28.1：教父登录态复用。Cookie 文件统一一份（多进程/多环境共用），
    # 并对真实登录加冷却 + 总开关，避免在教父后台不断新增登录设备。
    "JIAOFU_COOKIE_FILE": "",
    "JIAOFU_LOGIN_MIN_INTERVAL": "900",
    "JIAOFU_LOGIN_DISABLED": "0",
    "XUNLEI_LOCAL_DOWNLOAD_ENABLED": "0",
    # Phase8：迅雷云盘 CD2 离线路径（CD2 离线到迅雷云盘 → 复制到 123）默认停用，
    # 需显式置 1 才允许 magnet_download 在 qbt 失败后回退。
    # D-10：123 原生离线（PAN123_OFFLINE_*）已停用且不恢复，相关键与模块一并删除。
    "CD2_OFFLINE_ENABLED": "0",
    # CD2 gRPC-web 走 HTTPS 时默认校验证书；自签证书环境可显式设 0。
    "CD2_VERIFY_TLS": "1",
    # R2：VPS qBittorrent 链路默认关闭；外连凭据（主机/用户/私钥）不再内置，
    # 必须由部署方在 .env 里显式提供，缺失时 services.qbt_vps 抛清晰 RuntimeError。
    "QBT_VPS_ENABLED": "0",
    "QBT_VPS_SSH_HOST": "",
    "QBT_VPS_SSH_PORT": "10022",
    "QBT_VPS_SSH_USER": "",
    "QBT_VPS_SSH_KEY": "",
    "QBT_VPS_WORKER": "/opt/qbt/qbt_job.py",
    "QBT_VPS_QBT_URL": "http://127.0.0.1:8091",
    "QBT_VPS_QBT_USER": "admin",
    "QBT_VPS_QBT_SAVE_ROOT": "/opt/qbt/downloads",
    "QBT_VPS_DOWNLOAD_ROOT": "/opt/qbt/downloads",
    "QBT_VPS_QBT_PASS": "",
    "QBT_VPS_TIMEOUT": "21600",
    "QBT_VPS_STALL": "1800",
    "QBT_VPS_POLL": "5",
    "QBT_VPS_STAGING": "EMBY/_subhub_qbt",
    # v2.27.0：VPS aria2-pro 磁力链路（下载→重命名→123 原生直传）。默认关闭；
    # 外连凭据同样不内置，缺 ARIA2_VPS_SSH_HOST/USER/KEY 时给出可读错误。
    "ARIA2_VPS_ENABLED": "0",
    "ARIA2_VPS_SSH_HOST": "",
    "ARIA2_VPS_SSH_PORT": "10022",
    "ARIA2_VPS_SSH_USER": "",
    "ARIA2_VPS_SSH_KEY": "",
    "ARIA2_VPS_RPC_URL": "http://127.0.0.1:6800",
    "ARIA2_VPS_RPC_SECRET_FILE": "/opt/aria2/rpc-secret",
    "ARIA2_VPS_DOWNLOAD_ROOT": "/opt/aria2/downloads",
    "ARIA2_VPS_WORKER": "/opt/aria2/aria2_job.py",
    "ARIA2_VPS_TIMEOUT": "21600",
    "ARIA2_VPS_POLL": "5",
    # v2.30.2：上传方式（cd2 复制 / pan123 直传）
    "ARIA2_VPS_UPLOAD_MODE": "cd2",
    "ARIA2_VPS_CD2_BASE": "http://127.0.0.1:19798",
    "ARIA2_VPS_CD2_TOKEN": "",
    "ARIA2_VPS_CD2_ROOT": "/123云盘/EMBY",
    "ARIA2_VPS_CD2_TIMEOUT": "900",
    "ARIA2_VPS_CD2_LOCAL_ROOT": "/aria2-downloads",
    "XUNLEI_LOCAL_MIN_MBPS": "2",
    "XUNLEI_LOCAL_SLOW_SEC": "300",
    "XUNLEI_LOCAL_EXPECT_SEC": "1800",
    "XUNLEI_CD2_MOUNT": "/vol02/1000-1-e7c09730/EMBY",
    # R4：此前只存在于代码里的 config.g(...) fallback，POST /api/settings 因 k not in ENV 被
    # 静默忽略、UI 也调不了；这里补进 _DEFAULTS，让设置页可读可写。
    "SUBHUB_ENABLE_LEGACY_DOWNLOADER": "0",
    "SUBHUB_BATCH_PLAN_WAIT": "8",
    "SUBHUB_META_WARM_INTERVAL": "600",
    "STRM_WAIT_TIMEOUT": "300",
    "SUBHUB_SOCK_TIMEOUT": "30",
    # 监听地址：默认仍只绑回环；需要局域网访问时可在设置页改为 0.0.0.0（改后需重启应用）。
    "SUBHUB_BIND": "127.0.0.1",
    # 安全默认：除本机回环/unix 外，访问 /api/* 需要访问令牌。
    # 旧安装没有 .env 时也 fail-closed，不再依赖 .env.example 才开启。
    "SUBHUB_REQUIRE_AUTH": "1",
    # 显式信任局域网写操作（默认关闭）：仅放开非管理面业务写（如订阅执行/停止），
    # /api/settings、/api/reap、/api/cloud 等管理/破坏性路径仍要求回环或令牌。
    "SUBHUB_TRUST_LAN_WRITES": "0",
    # 访问令牌明文下发闸门：loopback（默认）只允许回环 TCP 直连，unix 网关路径拒绝；
    # local 恢复旧行为（网关路径也下发），仅在需要飞牛桌面端显示令牌时启用。
    "SUBHUB_TOKEN_DISCLOSURE": "loopback",
    # TMDB（v2.25.2）：Key 与 API 地址可在设置页「高级设置→服务连接」维护。
    # BASE 可改 http:// 以绕开某些环境下的出站 HTTPS 抖动（SSL_ERROR_SYSCALL）。
    "TMDB_API_KEY": "",
    "TMDB_API_BASE": "https://api.themoviedb.org/3",
}

def _load(path):
    d = {}
    try:
        with open(path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line or line.startswith("#") or "=" not in line:
                    continue
                k, v = line.split("=", 1)
                d[k.strip()] = v.strip()
    except FileNotFoundError:
        pass
    return d

ENV = dict(_DEFAULTS)
ENV.update(_load(_ENV_PATH))

# 可选：从额外的 .env 覆盖（例如 fnOS 打包后放在数据目录 TRIM_PKGVAR/.env，便于用户持久化修改）
_extra = os.environ.get("SUBHUB_ENV")
if _extra:
    try:
        _e = _load(_extra)
        if _e:
            ENV.update(_e)
    except Exception:
        pass

def g(key, default=""):
    return ENV.get(key, os.environ.get(key, default))


def safe_int(key, default, min=None, max=None):
    """A-18：导入期安全取整。坏配置（非数字）不阻断启动，回退 default 并落日志。

    读取顺序与 g() 一致：ENV（.env）优先，其次 os.environ。最终结果夹到 [min,max]。
    """
    raw = ENV.get(key, os.environ.get(key, None))
    try:
        if raw is None or str(raw).strip() == "":
            val = int(default)
        else:
            val = int(float(str(raw).strip()))
    except Exception as e:
        try:
            from core import log as _log
            _log.err("config.safe_int", e, "%s=%r -> default %r" % (key, raw, default))
        except Exception:
            pass
        try:
            val = int(default)
        except Exception:
            val = 0
    if min is not None and val < min:
        val = min
    if max is not None and val > max:
        val = max
    return val


def reload():
    """重新读取 .env（含 SUBHUB_ENV 数据目录覆盖），并同步 os.environ。

    P2-12：对「上次载入、本次 .env 已删除」的键做差集清理，从 ENV 中移除；
    os.environ 仅在其中的值仍等于旧 .env 值时才移除，避免误删外部注入的变量。
    """
    global EMBY_CID
    d = dict(_DEFAULTS)
    d.update(_load(_ENV_PATH))
    _extra = os.environ.get("SUBHUB_ENV")
    if _extra:
        d.update(_load(_extra))
    # 差集：ENV 中存在但新 .env 已移除的旧键
    _stale = [k for k in list(ENV.keys()) if k not in d]
    if _stale:
        _old = {k: ENV.get(k) for k in _stale}
        for k in _stale:
            ENV.pop(k, None)
            if os.environ.get(k) == _old.get(k):
                os.environ.pop(k, None)
    ENV.update(d)
    EMBY_CID = g("EMBY_CID", "6543013")
    for k, v in ENV.items():
        os.environ[k] = v
    return ENV

# 分类 -> 123 EMBY 子目录 cid（父=EMBY 6543013）
CATEGORY_CID = {
    "短剧": "44014905", "纪录片": "38850348", "未分类": "35996318",
    "电影": "33726928", "欧美剧": "33725634", "日韩剧": "33725629",
    "国漫": "33725522", "国产剧": "33725498", "日番": "33725391",
    "tissue": "25827835", "BiliBili": "24330005",
    # 电影子类
    "电影/华语电影": "33726976", "电影/外语电影": "33726976", "电影/动画电影": "33726928",
}
EMBY_CID = g("EMBY_CID", "6543013")

# 让 cd2.py 等按 os.environ 读取的模块也能拿到 .env 里的值
import os as _os
for _k, _v in ENV.items():
    _os.environ.setdefault(_k, _v)

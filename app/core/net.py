"""出网兼容层：容器内 IPv6 路由不通，强制优先 IPv4。

背景：容器 DNS 对 api.aliyundrive.com / pan.quark.cn 等域名同时返回 AAAA 与 A 记录，
但本机 IPv6 路由不可达 —— socket.connect(IPv6) 会一直等到超时：
  - urllib.request.urlopen：每个地址 30s，4 个 AAAA 地址 → 单次请求可挂 2 分钟
  - requests/urllib3：无默认超时 → 可能长时间挂起，表现为「token 校验异常」或整体卡死
本模块在 getaddrinfo 层过滤出 IPv4，使所有出网请求立即走 IPv4。
"""
import socket

_real_gai = socket.getaddrinfo
_patched = False


def _gai(host, port, *args, **kwargs):
    # M-16：透传调用方的 socktype/proto（SOCK_DGRAM/IPPROTO_UDP 也要正确解析），
    # 未指定时（0/None）仍默认 TCP(SOCK_STREAM/IPPROTO_TCP)，与历史行为一致。
    family = kwargs.get("family")
    socktype = kwargs.get("type")
    proto = kwargs.get("proto")
    flags = kwargs.get("flags")
    if family is None and len(args) >= 1:
        family = args[0]
    if socktype is None and len(args) >= 2:
        socktype = args[1]
    if proto is None and len(args) >= 3:
        proto = args[2]
    if flags is None and len(args) >= 4:
        flags = args[3]
    if family in (0, socket.AF_UNSPEC):
        _st = int(socktype or 0) or socket.SOCK_STREAM
        _pr = int(proto or 0)
        _extra = (int(flags),) if flags is not None else ()
        try:
            infos = _real_gai(host, port, socket.AF_INET, _st, _pr, *_extra)
            if infos:
                return infos
        except Exception:
            pass
    if args:
        return _real_gai(host, port, *args, **kwargs)
    return _real_gai(host, port, **kwargs)


def force_ipv4():
    """安装 IPv4 优先的 getaddrinfo（幂等）。"""
    global _patched
    if _patched:
        return
    socket.getaddrinfo = _gai
    _patched = True


def ipv4_only():
    return _patched

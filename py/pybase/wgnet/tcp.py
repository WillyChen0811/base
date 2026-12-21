"""显式 TCP：经 wgtund SOCKS5 CONNECT，域名原样交出，本机不解析。"""

from __future__ import annotations

import socket

from .. import socks5
from .config import is_local, route


def tcp(host: str, port: int, timeout: float = 10, *, strict: bool = False) -> socket.socket:
    """建到 host:port 的 TCP 连接。本机目的直连；其余经 wgtund，连不上抛 OSError，不回落直连。
    strict=True 时非回环目的必须使用代理。返回的套接字应由调用方设置后续读写超时。"""
    proxy = route(host, strict=strict)
    if proxy is None:
        if strict and is_local(host) and host.lower().rstrip(".").endswith("localhost"):
            # 即使本机名称解析配置异常，严格请求也只能发往回环地址。
            try:
                return socket.create_connection(("127.0.0.1", port), timeout=timeout)
            except ConnectionRefusedError:
                return socket.create_connection(("::1", port), timeout=timeout)
        return socket.create_connection((host, port), timeout=timeout)
    return socks5.connect(proxy, host, port, timeout)

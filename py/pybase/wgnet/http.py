"""显式 HTTP/HTTPS：http.client 的连接类，底层 socket 来自 wgnet.tcp。不依赖 requests；像 urllib 一样跟随重定向（最多 5 次）。"""

from __future__ import annotations

import http.client
import json
import socket
import ssl
import threading
import time
from concurrent.futures import Future, InvalidStateError
from typing import Dict, Optional
from urllib.parse import urljoin, urlsplit

from .tcp import tcp


class ConnectError(OSError):
    """TCP/SOCKS 连接未建立，HTTP 请求尚未发送。"""


class _Deadline:
    def __init__(self, end):
        self.end = end
        self._socket = self._timer = None

    def remaining(self):
        remaining = self.end - time.monotonic()
        if remaining <= 0:
            raise TimeoutError("HTTP 请求期限已到")
        return remaining

    def dial(self, host, port, timeout, strict):
        # 系统解析和 SOCKS 握手也占用同一预算。期限已到时处理迟到的套接字，
        # 它不会进入 TLS 握手或发送 HTTP 请求。
        timeout = min(timeout, self.remaining())
        future = Future()

        def connect():
            try:
                sock = tcp(host, port, timeout, strict=strict)
            except Exception as exc:
                try:
                    future.set_exception(exc)
                except InvalidStateError:
                    pass
                return
            try:
                future.set_result(sock)
            except InvalidStateError:
                sock.close()

        threading.Thread(target=connect, daemon=True).start()
        try:
            return future.result(timeout=self.remaining())
        except TimeoutError:
            if not future.cancel() and future.done() and future.exception() is None:
                future.result().close()
            raise

    def watch(self, sock):
        # TLS 会接管原 fd，HTTPConnection 也可能把套接字交给响应。
        # 持有一个副本才能在任何阶段打断底层读写，包括慢速响应头。
        remaining = self.remaining()
        self._socket = sock.dup()
        self._timer = threading.Timer(remaining, self._shutdown, (self._socket,))
        self._timer.daemon = True
        self._timer.start()

    @staticmethod
    def _shutdown(sock):
        try:
            sock.shutdown(socket.SHUT_RDWR)
        except OSError:
            pass

    def close(self):
        if self._timer is not None:
            self._timer.cancel()
            self._socket.close()


class _SocketConnection:
    strict = False
    deadline = None

    def _dial(self):
        if self.deadline is None and not self.strict:
            return tcp(self.host, self.port, self.timeout)
        try:
            if self.deadline is not None:
                return self.deadline.dial(self.host, self.port, self.timeout, self.strict)
            return tcp(self.host, self.port, self.timeout, strict=True)
        except TimeoutError:
            raise
        except OSError as exc:
            if isinstance(exc.__cause__, TimeoutError):
                raise TimeoutError("连接超时") from exc
            raise ConnectError("连接未建立") from exc

    def _open_socket(self):
        sock = self._dial()
        try:
            if self.deadline is not None:
                self.deadline.watch(sock)
                sock.settimeout(min(self.timeout, self.deadline.remaining()))
            else:
                sock.settimeout(self.timeout)
        except BaseException:
            sock.close()
            raise
        return sock


class _Conn(_SocketConnection, http.client.HTTPConnection):
    def connect(self) -> None:
        self.sock = self._open_socket()


class _SConn(_SocketConnection, http.client.HTTPSConnection):
    def connect(self) -> None:
        raw = self._open_socket()
        try:
            self.sock = self._context.wrap_socket(raw, server_hostname=self.host)   # SNI 用原主机名
        except BaseException:
            raw.close()
            raise


class Response:
    """status/reason/headers 立即可用；body 读全部，read(n) 流式读；用完 close()。"""

    def __init__(self, conn, resp) -> None:
        self._conn, self._resp = conn, resp
        self.status, self.reason, self.headers = resp.status, resp.reason, resp.headers
        self._body: Optional[bytes] = None

    def read(self, n: int = -1) -> bytes:
        return self._read(self._resp.read, *(() if n < 0 else (n,)))

    def _read(self, reader, *args):
        deadline = self._conn.deadline
        if deadline is None:
            return reader(*args)
        deadline.remaining()
        try:
            result = reader(*args)
        except (OSError, http.client.HTTPException):
            deadline.remaining()
            raise
        deadline.remaining()
        return result

    @property
    def body(self) -> bytes:
        if self._body is None:
            self._body = self.read()
            self.close()
        return self._body

    def readline(self) -> bytes:
        return self._read(self._resp.readline)

    def __iter__(self):
        return iter(self.readline, b"")

    def json(self):
        return json.loads(self.body.decode("utf-8"))

    @property
    def text(self) -> str:
        return self.body.decode("utf-8", errors="replace")

    def close(self) -> None:
        try:
            self._resp.close()      # Connection: close / HTTP/1.0 时套接字归响应持有
        finally:
            self._conn.close()
            if self._conn.deadline is not None:
                self._conn.deadline.close()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        self.close()


_REDIRECT = (301, 302, 303, 307, 308)
MAX_REDIRECTS = 5


def request(method: str, url: str, headers: Optional[Dict[str, str]] = None, body=None,
            timeout: float = 30, stream: bool = False, context: Optional[ssl.SSLContext] = None,
            *, follow_redirects: bool = True, strict: bool = False,
            deadline: Optional[float] = None) -> Response:
    """发一次请求。stream=False 先读完 body 并关连接；stream=True 由调用方 read()/close()。
    context 只用于 https（缺省系统证书校验）。跟随重定向同 urllib：303 及 POST 遇 301/302 改 GET 去掉正文，
    307/308 原样重发。follow_redirects=False 时直接交出重定向响应。
    strict=True 禁止非回环直连。deadline 是包含流式读取的 monotonic 绝对期限。"""
    for _ in range(MAX_REDIRECTS + 1):
        r = _once(method, url, headers, body, timeout, stream, context, strict, deadline)
        loc = r.headers.get("Location")
        if not follow_redirects or r.status not in _REDIRECT or not loc:
            return r
        r.close()
        url = urljoin(url, loc)
        if r.status == 303 or (r.status in (301, 302) and method.upper() == "POST"):
            method, body = "GET", None
    raise OSError(f"重定向超过 {MAX_REDIRECTS} 次：{url}")


def _once(method, url, headers, body, timeout, stream, context, strict, deadline) -> Response:
    u = urlsplit(url)
    if u.scheme not in ("http", "https") or not u.hostname:
        raise ValueError(f"只支持 http/https URL：{url!r}")
    port = u.port or (443 if u.scheme == "https" else 80)
    if u.scheme == "https":
        conn = _SConn(u.hostname, port, timeout=timeout, context=context or ssl.create_default_context())
    else:
        conn = _Conn(u.hostname, port, timeout=timeout)
    conn.strict = strict
    conn.deadline = _Deadline(deadline) if deadline is not None else None
    target = (u.path or "/") + (f"?{u.query}" if u.query else "")
    r = None
    try:
        conn.request(method.upper(), target, body=body, headers=headers or {})
        r = Response(conn, conn.getresponse())
        if conn.deadline is not None:
            conn.deadline.remaining()
        if not stream:
            if r.status >= 400:
                try:
                    r.body
                except TimeoutError:
                    if conn.deadline is not None:
                        raise
                    r._body = b""
                    r.close()
                except (OSError, http.client.HTTPException):   # 错误响应的正文读不全也照样交出状态码，别报成连接错误
                    r._body = b""
                    r.close()
            else:
                r.body
        return r
    except BaseException:
        if r is not None:
            r.close()       # 套接字可能归响应持有（Connection: close），只关连接关不到
        conn.close()
        if conn.deadline is not None:
            conn.deadline.close()
            conn.deadline.remaining()
        raise


def get(url: str, headers=None, **kw) -> Response:
    return request("GET", url, headers, **kw)


def post(url: str, body=None, headers=None, **kw) -> Response:
    return request("POST", url, headers, body, **kw)

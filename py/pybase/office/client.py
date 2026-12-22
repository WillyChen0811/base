"""通过严格 wgnet 路由访问 Office 转换服务。"""

import http.client
import json
import math
import re
import ssl
import time
from dataclasses import dataclass, field
from typing import Optional
from urllib.parse import unquote, urlencode, urlsplit

from .. import wgnet
from .errors import (
    AuthenticationError,
    ConnectionUnavailableError,
    ConversionFailedError,
    ConversionTimeoutError,
    ForbiddenError,
    OfficeClientError,
    OfficeProtocolError,
    PayloadTooLargeError,
    RateLimitError,
    ServiceBusyError,
)

_MAX_INPUT = 32 * 1024**2
_MAX_OUTPUT = 64 * 1024**2
_MAX_JSON = 64 * 1024
_FORMATS = {("docx", "pdf"), ("docx", "docx"), ("xlsx", "pdf"), ("pptx", "pdf"), ("ppt", "pptx")}
_MEDIA_TYPES = {
    "pdf": "application/pdf",
    "docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "pptx": "application/vnd.openxmlformats-officedocument.presentationml.presentation",
}
_ZIP = b"PK\x03\x04"
_OLE = bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1")
_STATUS_ERRORS = {
    401: AuthenticationError,
    413: PayloadTooLargeError,
    503: ServiceBusyError,
    504: ConversionTimeoutError,
}


@dataclass
class OfficeConvertResult:
    data: bytes = field(repr=False)
    page_count: Optional[int]
    warnings: list[str] = field(default_factory=list, repr=False)


@dataclass
class ConvertResult:
    """旧 WordPdfClient 的转换结果。"""
    pdf_bytes: bytes = field(repr=False)
    page_count: int
    warnings: list = field(default_factory=list, repr=False)


def _endpoint(value, *, tls_required):
    try:
        parts = urlsplit(value)
        schemes = ("https",) if tls_required else ("https", "http")
        if (
            parts.scheme in schemes and parts.hostname and parts.username is None
            and parts.port != 0 and not any(c in value for c in "?#\\")
            and all(32 < ord(c) < 127 for c in value)
        ):
            return value.rstrip("/")
    except (ValueError, TypeError):
        pass
    raise OfficeProtocolError("Office 服务地址无效")


def _timeout(value):
    if (
        isinstance(value, bool) or not isinstance(value, (int, float))
        or not math.isfinite(value) or value <= 0
    ):
        raise OfficeProtocolError("Office 超时必须是有限正数")
    return value


def _remaining(deadline):
    remaining = deadline - time.monotonic()
    if remaining <= 0:
        raise ConversionTimeoutError("Office 请求期限已到")
    return remaining


def _read(response, limit, *, require_length=False):
    lengths = response.headers.get_all("Content-Length", [])
    length = None
    if lengths:
        if len(lengths) != 1 or not re.fullmatch(r"[0-9]{1,20}", lengths[0]):
            raise OfficeProtocolError("Office 响应长度无效")
        length = int(lengths[0])
        if length > limit:
            raise PayloadTooLargeError("Office 响应超过大小上限")
    if require_length and (length is None or response.headers.get("Transfer-Encoding") is not None):
        raise OfficeProtocolError("Office 响应缺少有效的 Content-Length")
    body = response.read(limit + 1)
    if len(body) > limit:
        raise PayloadTooLargeError("Office 响应超过大小上限")
    if length is not None and length != len(body):
        raise OfficeProtocolError("Office 响应不完整")
    return body


def _json_object(body):
    try:
        value = json.loads(body)
        if isinstance(value, dict):
            return value
    except (ValueError, RecursionError):
        pass
    raise OfficeProtocolError("Office JSON 响应无效")


def _warnings(response, *, legacy):
    values = response.headers.get_all("X-Warnings", [])
    if not values:
        return []
    try:
        if not legacy and len(values) != 1:
            raise ValueError
        parsed = json.loads(unquote(values[0], errors="strict"))
        if isinstance(parsed, list) and (legacy or all(isinstance(item, str) for item in parsed)):
            return parsed
        if legacy:
            return [str(parsed)]
    except (ValueError, RecursionError):
        pass
    if legacy:
        return []
    raise OfficeProtocolError("Office 警告响应头无效")


def _pages(response, *, legacy, paginated=True):
    values = response.headers.get_all("X-Page-Count", [])
    if legacy:
        try:
            return int(values[0]) if values else 0
        except ValueError:
            return 0
    if not paginated and not values:
        return None
    if paginated and len(values) == 1 and re.fullmatch(r"[0-9]{1,20}", values[0]):
        count = int(values[0])
        if count > 0:
            return count
    raise OfficeProtocolError("Office 页数响应头无效")


class _Client:
    def __init__(self, endpoint, token, timeout, max_retries, ca_file, *, legacy):
        self._legacy = legacy
        self.endpoint = _endpoint(endpoint, tls_required=not legacy)
        if not (legacy and token in (None, "")) and (
            not isinstance(token, str) or not re.fullmatch(r"[!-~]+", token)
        ):
            raise OfficeProtocolError("Office 凭据格式无效")
        self.token = token
        self.timeout = _timeout(timeout)
        if type(max_retries) is not int or max_retries < 0:
            raise OfficeProtocolError("Office 重试次数必须是非负整数")
        self.max_retries = max_retries
        try:
            self._context = ssl.create_default_context(cafile=ca_file) if self.endpoint.startswith("https:") else None
        except (OSError, ValueError, TypeError):
            raise OfficeProtocolError("无法加载 Office TLS 信任配置") from None

    def _headers(self):
        if not self.token:
            return {}
        if self._legacy:
            return {"X-Office-Token": self.token}
        return {"Authorization": f"Bearer {self.token}"}

    def _map_error(self, response):
        status = response.status
        message = f"Office 服务返回 HTTP {status}"
        if not self._legacy:
            if status == 403:
                return ForbiddenError(message)
            if status == 429:
                retry_after = response.headers.get("Retry-After", "")
                seconds = int(retry_after) if re.fullmatch(r"[0-9]{1,20}", retry_after) else None
                return RateLimitError(message, retry_after=seconds)
        cls = _STATUS_ERRORS.get(status)
        if cls is None:
            cls = ConversionFailedError if status >= 500 else OfficeProtocolError
            if self._legacy and cls is OfficeProtocolError:
                try:
                    code = _json_object(_read(response, _MAX_JSON)).get("error")
                except (OfficeClientError, OSError, http.client.HTTPException):
                    pass
                else:
                    if code == "conversion_failed":
                        cls = ConversionFailedError
        return cls(message)

    def _retry_busy(self, response):
        if self._legacy:
            return True
        if self._media_type(response) != "application/json":
            return False
        try:
            code = _json_object(_read(response, _MAX_JSON)).get("error")
        except TimeoutError:
            raise
        except (OfficeProtocolError, PayloadTooLargeError, OSError, http.client.HTTPException):
            return False
        return code in ("busy", "not_ready")

    def _request(self, method, path, deadline=None, data=None, dst=None):
        url = f"{self.endpoint}/{path}"
        retries = self.max_retries if method == "POST" else 0
        for attempt in range(retries + 1):
            attempt_deadline = time.monotonic() + self.timeout if deadline is None else deadline
            remaining = _remaining(attempt_deadline)
            headers = self._headers()
            if method == "POST" and not self._legacy:
                headers["Content-Type"] = "application/octet-stream"
                headers["X-Timeout-Ms"] = str(int(min(600, max(1, remaining - 5)) * 1000))
            try:
                with wgnet.http.request(
                    method, url, headers, data, timeout=remaining, stream=True,
                    context=self._context, follow_redirects=False, strict=not self._legacy,
                    deadline=attempt_deadline,
                ) as response:
                    if response.status == 200:
                        result = self._success(response, dst)
                        _remaining(attempt_deadline)
                        return result
                    error = self._map_error(response)
                    if response.status != 503 or attempt == retries or not self._retry_busy(response):
                        raise error
            except TimeoutError:
                raise ConversionTimeoutError("Office 请求期限已到") from None
            except wgnet.http.ConnectError:
                error = ConnectionUnavailableError("无法建立 Office 服务连接")
                if attempt == retries:
                    raise error from None
            except ssl.SSLError:
                raise OfficeProtocolError("Office TLS 握手或传输失败") from None
            except (OSError, http.client.HTTPException, ValueError):
                raise OfficeProtocolError("Office HTTP 传输失败") from None

            delay = self.retry_interval if self._legacy else 2 ** min(attempt, 3)
            if deadline is not None and delay >= _remaining(deadline):
                raise error
            time.sleep(delay)

    def health(self) -> dict:
        deadline = None if self._legacy else time.monotonic() + self.timeout
        return self._request("GET", "health", deadline)

    def _success(self, response, dst):
        if dst is None:
            if not self._legacy and self._media_type(response) != "application/json":
                raise OfficeProtocolError("Office 健康响应类型无效")
            return _json_object(_read(response, _MAX_JSON))
        if self._legacy:
            return ConvertResult(
                _read(response, _MAX_OUTPUT), _pages(response, legacy=True),
                _warnings(response, legacy=True),
            )
        if self._media_type(response) != _MEDIA_TYPES[dst]:
            raise OfficeProtocolError("Office 转换响应类型无效")
        body = _read(response, _MAX_OUTPUT, require_length=True)
        if not body.startswith(b"%PDF-" if dst == "pdf" else _ZIP):
            raise OfficeProtocolError("Office 转换响应文件签名无效")
        return OfficeConvertResult(
            body, _pages(response, legacy=False, paginated=dst != "pptx"),
            _warnings(response, legacy=False),
        )

    @staticmethod
    def _media_type(response):
        values = response.headers.get_all("Content-Type", [])
        return values[0].split(";", 1)[0].strip().lower() if len(values) == 1 else None


class OfficeClient(_Client):
    """通用 HTTPS 客户端，endpoint 含部署指定的服务前缀。

    timeout 覆盖连接、读写和退避。max_retries 是首次尝试之外的重试上限。
    """

    def __init__(self, endpoint, token, timeout=180, max_retries=3, ca_file=None):
        super().__init__(endpoint, token, timeout, max_retries, ca_file, legacy=False)

    def convert(self, data, src, dst, update_fields=None, timeout=None) -> OfficeConvertResult:
        deadline = time.monotonic() + (self.timeout if timeout is None else _timeout(timeout))
        if not isinstance(src, str) or not isinstance(dst, str) or (src, dst) not in _FORMATS:
            raise OfficeProtocolError("Office 转换格式组合无效")
        params = {"src": src, "dst": dst}
        if update_fields is not None:
            if type(update_fields) is not bool or src != "docx" or (dst == "docx" and not update_fields):
                raise OfficeProtocolError("Office 转换参数 update_fields 无效")
            params["update_fields"] = "1" if update_fields else "0"
        if not isinstance(data, bytes):
            raise OfficeProtocolError("Office 转换输入必须是 bytes")
        if len(data) > _MAX_INPUT:
            raise PayloadTooLargeError("Office 转换输入超过大小上限")
        if not data.startswith(_OLE if src == "ppt" else _ZIP):
            raise OfficeProtocolError("Office 转换输入文件签名无效")
        return self._request("POST", f"convert?{urlencode(params)}", deadline, data, dst)


class WordPdfClient(_Client):
    """旧 Word PDF 客户端，timeout 是单次请求上限，重试各自取得完整预算。"""

    def __init__(self, endpoint, token=None, timeout=180.0, max_retries=3, retry_interval=2.0, *, ca_file=None):
        super().__init__(endpoint, token, timeout, max_retries, ca_file, legacy=True)
        self.retry_interval = retry_interval

    def convert(self, docx_bytes: bytes, update_fields: bool = True) -> ConvertResult:
        query = "1" if update_fields else "0"
        return self._request(
            "POST", f"convert?update_fields={query}", data=docx_bytes, dst="pdf",
        )

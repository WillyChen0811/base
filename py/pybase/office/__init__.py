"""Office 转换客户端和 Word COM 驱动。

OfficeClient 以 HTTPS 访问服务，endpoint 包含调用方配置的服务前缀。
支持 DOCX → DOCX/PDF、XLSX → PDF、PPTX → PDF、PPT → PPTX。
convert 返回文件字节 data、分页输出的 page_count 和原样 warnings。
WordPdfClient 继续提供带 pdf_bytes 的 Word PDF 接口。
"""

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
from .word import WordCOMConverter, WordConverter


def __getattr__(name: str):
    if name in ("OfficeClient", "OfficeConvertResult", "WordPdfClient", "ConvertResult"):
        from . import client
        return getattr(client, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "OfficeClient",
    "OfficeConvertResult",
    "WordPdfClient",
    "ConvertResult",
    "OfficeClientError",
    "ConnectionUnavailableError",
    "ServiceBusyError",
    "ConversionTimeoutError",
    "ConversionFailedError",
    "AuthenticationError",
    "ForbiddenError",
    "RateLimitError",
    "PayloadTooLargeError",
    "OfficeProtocolError",
    "WordConverter",
    "WordCOMConverter",
]

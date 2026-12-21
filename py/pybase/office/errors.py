"""Office 客户端异常分类。"""


class OfficeClientError(Exception):
    """Office 客户端异常的基类。"""


class ConnectionUnavailableError(OfficeClientError):
    """TCP 或代理连接未建立。"""


class ServiceBusyError(OfficeClientError):
    """服务返回 HTTP 503。"""


class ConversionTimeoutError(OfficeClientError):
    """服务返回 HTTP 504，或客户端期限已到。"""


class ConversionFailedError(OfficeClientError):
    """服务或上游转换失败。"""


class AuthenticationError(OfficeClientError):
    """服务返回 HTTP 401。"""


class PayloadTooLargeError(OfficeClientError):
    """输入或输出超过大小上限。"""


class OfficeProtocolError(OfficeClientError):
    """请求参数、传输或响应不符合 Office 客户端契约。"""


class ForbiddenError(OfficeProtocolError):
    """服务返回 HTTP 403，凭据缺少权限。"""


class RateLimitError(OfficeProtocolError):
    """服务返回 HTTP 429，retry_after 是服务建议的等待秒数。"""

    def __init__(self, message, *, retry_after=None):
        super().__init__(message)
        self.retry_after = retry_after

"""pybase.office 客户端测试。

本机是 macOS，没有真实的 office 服务，也没有 Word。这里起一个"剧本式"的假
HTTP 服务器，按测试预先编排好的响应顺序应答，验证客户端的状态码->异常映射
和重试行为，跟真实转换逻辑无关。
"""

import datetime
import http.server
import json
import socket
import ssl
import threading
import time
from urllib.parse import quote

import pytest

from pybase import wgnet
from pybase.office import OfficeClient, errors as office_errors
from pybase.office.client import WordPdfClient
from test_socks5 import Stub


@pytest.fixture(autouse=True)
def _no_proxy_env(monkeypatch):
    """本机开发环境可能配了全局代理，连 127.0.0.1 都会被代理拦截并伪装成
    502，而不是真实的"连不上"。这里的测试全是打本机随机端口，跟代理无关，
    清掉环境变量避免代理把测试结果搅浑（不影响真实部署——那边没有这层代理）。"""
    for key in ("HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"):
        monkeypatch.delenv(key, raising=False)


def _free_port() -> int:
    s = socket.socket()
    s.bind(("127.0.0.1", 0))
    port = s.getsockname()[1]
    s.close()
    return port


class _ScriptedServer:
    """按顺序吐出预先编排好的响应，每次请求消耗一条；空了就 500。"""

    def __init__(self, responses, tls=None):
        self.responses = list(responses)
        self.calls = []
        self.headers_seen = []
        self.httpd = http.server.HTTPServer(("127.0.0.1", 0), self._make_handler())
        self.port = self.httpd.server_port
        if tls:
            self.httpd.socket = tls.wrap_socket(self.httpd.socket, server_side=True)
        self.thread = threading.Thread(
            target=self.httpd.serve_forever, kwargs={"poll_interval": 0.02}, daemon=True,
        )
        self.thread.start()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}"

    def _make_handler(self):
        outer = self

        class Handler(http.server.BaseHTTPRequestHandler):
            def log_message(self, *_a, **_k):
                pass

            def _respond(self):
                outer.calls.append(self.path)
                outer.headers_seen.append(dict(self.headers))
                if not outer.responses:
                    self.send_response(500)
                    self.end_headers()
                    return
                status, headers, body = outer.responses.pop(0)
                if isinstance(body, str):
                    body = body.encode("utf-8")
                self.send_response(status)
                for k, v in headers.items():
                    self.send_header(k, v)
                self.end_headers()
                try:
                    if callable(body):
                        body(self.wfile)
                    else:
                        self.wfile.write(body)
                except OSError:
                    pass

            def do_POST(self):
                length = int(self.headers.get("Content-Length", 0))
                self.rfile.read(length)
                self._respond()

            def do_GET(self):
                self._respond()

        return Handler

    def stop(self):
        self.httpd.shutdown()
        self.httpd.server_close()


def _json_response(status, payload):
    body = json.dumps(payload).encode("utf-8")
    headers = {"Content-Type": "application/json", "Content-Length": str(len(body))}
    return status, headers, body


def _pdf_response(status=200, page_count=3, body=b"%PDF-1.4 fake"):
    headers = {
        "Content-Type": "application/pdf",
        "Content-Length": str(len(body)),
        "X-Page-Count": str(page_count),
    }
    return status, headers, body


def test_convert_success():
    server = _ScriptedServer([_pdf_response(page_count=7)])
    try:
        client = WordPdfClient(server.base_url, max_retries=0)
        result = client.convert(b"fake docx bytes")
        assert result.pdf_bytes == b"%PDF-1.4 fake"
        assert result.page_count == 7
    finally:
        server.stop()


def test_unauthorized_maps_to_authentication_error():
    server = _ScriptedServer([_json_response(401, {"error": "unauthorized", "message": "bad token"})])
    try:
        client = WordPdfClient(server.base_url, max_retries=0)
        with pytest.raises(office_errors.AuthenticationError):
            client.convert(b"x")
    finally:
        server.stop()


def test_too_large_maps_to_payload_too_large():
    server = _ScriptedServer([_json_response(413, {"error": "too_large", "message": "too big"})])
    try:
        client = WordPdfClient(server.base_url, max_retries=0)
        with pytest.raises(office_errors.PayloadTooLargeError):
            client.convert(b"x")
    finally:
        server.stop()


def test_timeout_maps_to_conversion_timeout_error():
    server = _ScriptedServer([_json_response(504, {"error": "timeout", "message": "超时"})])
    try:
        client = WordPdfClient(server.base_url, max_retries=0)
        with pytest.raises(office_errors.ConversionTimeoutError):
            client.convert(b"x")
    finally:
        server.stop()


def test_conversion_failed_maps_to_conversion_failed_error():
    server = _ScriptedServer([_json_response(500, {"error": "conversion_failed", "message": "COM 出错了"})])
    try:
        client = WordPdfClient(server.base_url, max_retries=0)
        with pytest.raises(office_errors.ConversionFailedError, match="HTTP 500"):
            client.convert(b"x")
    finally:
        server.stop()


def test_busy_retries_then_succeeds():
    server = _ScriptedServer([
        _json_response(503, {"error": "busy", "message": "忙"}),
        _json_response(503, {"error": "busy", "message": "忙"}),
        _pdf_response(page_count=1),
    ])
    try:
        client = WordPdfClient(server.base_url, max_retries=3, retry_interval=0.01)
        result = client.convert(b"x")
        assert result.page_count == 1
        assert len(server.calls) == 3
    finally:
        server.stop()


def test_busy_exhausts_retries_raises_service_busy():
    server = _ScriptedServer([
        _json_response(503, {"error": "busy", "message": "忙"}),
        _json_response(503, {"error": "busy", "message": "忙"}),
    ])
    try:
        client = WordPdfClient(server.base_url, max_retries=1, retry_interval=0.01)
        with pytest.raises(office_errors.ServiceBusyError):
            client.convert(b"x")
        assert len(server.calls) == 2  # 首次 + 1 次重试，不多不少
    finally:
        server.stop()


def test_conversion_failed_does_not_retry():
    server = _ScriptedServer([_json_response(500, {"error": "conversion_failed", "message": "坏了"})])
    try:
        client = WordPdfClient(server.base_url, max_retries=3, retry_interval=0.01)
        with pytest.raises(office_errors.ConversionFailedError):
            client.convert(b"x")
        assert len(server.calls) == 1  # 确定性错误，不重试
    finally:
        server.stop()


def test_connection_unavailable_after_retries():
    # 没有服务器监听这个端口
    port = _free_port()
    client = WordPdfClient(f"http://127.0.0.1:{port}", max_retries=1, retry_interval=0.01)
    with pytest.raises(office_errors.ConnectionUnavailableError):
        client.convert(b"x")


def test_health_success():
    payload = {
        "word_alive": True, "queue_len": 0, "processed": 5, "last_error": None,
        "memory_backed": True, "work_dir": "R:\\",
    }
    server = _ScriptedServer([_json_response(200, payload)])
    try:
        client = WordPdfClient(server.base_url, max_retries=0)
        assert client.health() == payload
    finally:
        server.stop()


def test_health_error_maps_to_authentication_error():
    server = _ScriptedServer([_json_response(401, {"error": "unauthorized", "message": "no token"})])
    try:
        client = WordPdfClient(server.base_url, max_retries=0)
        with pytest.raises(office_errors.AuthenticationError):
            client.health()
    finally:
        server.stop()


def test_token_header_sent():
    server = _ScriptedServer([_pdf_response()])
    try:
        client = WordPdfClient(server.base_url, token="secret-token", max_retries=0)
        client.convert(b"x")
        assert server.headers_seen[0]["X-Office-Token"] == "secret-token"
    finally:
        server.stop()


def test_no_token_header_when_not_configured():
    server = _ScriptedServer([_pdf_response()])
    try:
        client = WordPdfClient(server.base_url, max_retries=0)
        client.convert(b"x")
        assert "X-Office-Token" not in server.headers_seen[0]
    finally:
        server.stop()


_HOST = "office.example.invalid"
_ZIP_SAMPLE = b"PK\x03\x04synthetic"
_OLE_SAMPLE = bytes.fromhex("D0 CF 11 E0 A1 B1 1A E1") + b"synthetic"
_SAMPLE_TOKEN = "synthetic-office-token"


@pytest.fixture(scope="module")
def tls_files(tmp_path_factory):
    from cryptography import x509
    from cryptography.hazmat.primitives import hashes, serialization
    from cryptography.hazmat.primitives.asymmetric import ec
    from cryptography.x509.oid import NameOID

    folder = tmp_path_factory.mktemp("office-tls")
    now = datetime.datetime.now(datetime.timezone.utc)
    ca_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "Synthetic CA")])
    leaf_name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, _HOST)])
    ca_key = ec.generate_private_key(ec.SECP256R1())
    leaf_key = ec.generate_private_key(ec.SECP256R1())

    def certificate(subject, public_key):
        return (
            x509.CertificateBuilder().subject_name(subject).issuer_name(ca_name)
            .public_key(public_key).serial_number(x509.random_serial_number())
            .not_valid_before(now - datetime.timedelta(days=1))
            .not_valid_after(now + datetime.timedelta(days=1))
        )

    ca = certificate(ca_name, ca_key.public_key()).add_extension(
        x509.BasicConstraints(ca=True, path_length=0), critical=True,
    ).sign(ca_key, hashes.SHA256())
    leaf = certificate(leaf_name, leaf_key.public_key()).add_extension(
        x509.SubjectAlternativeName([x509.DNSName(_HOST)]), critical=False,
    ).sign(ca_key, hashes.SHA256())
    ca_file, cert_file, key_file = (folder / name for name in ("ca.pem", "leaf.pem", "key.pem"))
    ca_file.write_bytes(ca.public_bytes(serialization.Encoding.PEM))
    cert_file.write_bytes(leaf.public_bytes(serialization.Encoding.PEM))
    key_file.write_bytes(leaf_key.private_bytes(
        serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption(),
    ))
    return ca_file, cert_file, key_file


@pytest.fixture
def office_gateway(tls_files, monkeypatch):
    ca_file, cert_file, key_file = tls_files
    monkeypatch.setattr(wgnet.config, "_proxy", None)
    monkeypatch.setattr(wgnet.config, "_strict", False)
    instances = []

    def start(responses):
        ctx = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
        ctx.load_cert_chain(cert_file, key_file)
        server = _ScriptedServer(responses, tls=ctx)
        stub = Stub(forward=server.httpd.server_address)
        instances.append((server, stub))
        monkeypatch.setenv(wgnet.config.ENV_PROXY, stub.addr)
        return f"https://{_HOST}:{server.port}/office", ca_file, server, stub

    yield start
    for server, stub in instances:
        stub.stop()
        server.stop()


def test_office_pdf_and_health_over_strict_wgnet(office_gateway, monkeypatch):
    status, headers, body = _pdf_response()
    warnings = ["hidden_slides_omitted: 2", "一样的警告"]
    headers["X-Warnings"] = quote(json.dumps(warnings, ensure_ascii=False))
    health = {"ready": True, "capabilities": ["pptx->pdf"]}
    url, ca, server, stub = office_gateway([(status, headers, body), _json_response(200, health)])
    resolve = socket.getaddrinfo

    def reject_target_dns(host, *args, **kwargs):
        assert host != _HOST
        return resolve(host, *args, **kwargs)

    monkeypatch.setattr(socket, "getaddrinfo", reject_target_dns)
    client = OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca)
    result = client.convert(_ZIP_SAMPLE, "pptx", "pdf", timeout=12)
    assert (result.data, result.page_count, result.warnings) == (body, 3, warnings)
    assert client.health() == health
    assert server.calls == ["/office/convert?src=pptx&dst=pdf", "/office/health"]
    assert [item[1] for item in stub.seen] == [_HOST, _HOST]
    for seen in server.headers_seen:
        assert seen.get("Authorization") == "Bearer " + _SAMPLE_TOKEN
        assert "X-Office-Token" not in seen
    assert 1000 <= int(server.headers_seen[0]["X-Timeout-Ms"]) <= 7000


def test_office_strict_without_proxy(monkeypatch):
    monkeypatch.setattr(wgnet.config, "_proxy", None)
    monkeypatch.setattr(wgnet.config, "_strict", False)
    monkeypatch.delenv(wgnet.config.ENV_PROXY, raising=False)

    def unexpected(*args, **kwargs):
        pytest.fail("strict 模式下发生了直连")

    monkeypatch.setattr(socket, "create_connection", unexpected)
    with pytest.raises(office_errors.ConnectionUnavailableError):
        OfficeClient(f"https://{_HOST}", _SAMPLE_TOKEN).health()


@pytest.mark.parametrize("trust_ca, host_matches", [(False, True), (True, False)])
def test_office_rejects_bad_tls(office_gateway, trust_ca, host_matches):
    url, ca, server, stub = office_gateway([])
    if not host_matches:
        url = url.replace(_HOST, "other.example.invalid")
    with pytest.raises(office_errors.OfficeProtocolError, match="TLS"):
        OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca if trust_ca else None).health()
    assert server.calls == []
    assert len(stub.seen) == 1


@pytest.mark.parametrize("legacy", [False, True])
def test_office_refuses_redirect(office_gateway, legacy):
    headers = {"Location": "https://other.example.invalid/collect", "Content-Length": "0"}
    if legacy:
        server = _ScriptedServer([(307, headers, b"")])
        try:
            with pytest.raises(office_errors.OfficeProtocolError, match="307"):
                WordPdfClient(server.base_url, _SAMPLE_TOKEN).convert(_ZIP_SAMPLE)
            assert len(server.calls) == 1
        finally:
            server.stop()
        return
    url, ca, server, stub = office_gateway([(307, headers, b"")])
    with pytest.raises(office_errors.OfficeProtocolError, match="307"):
        OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca).convert(_ZIP_SAMPLE, "docx", "pdf")
    assert len(server.calls) == len(stub.seen) == 1


@pytest.mark.parametrize("status, code, error", [
    (403, "forbidden", office_errors.ForbiddenError),
    (429, "rate_limited", office_errors.RateLimitError),
    (502, "upstream_error", office_errors.ConversionFailedError),
    (503, "queue_timeout", office_errors.ServiceBusyError),
    (503, "auth_unavailable", office_errors.ServiceBusyError),
    (504, "upstream_timeout", office_errors.ConversionTimeoutError),
])
def test_office_errors_are_safe_and_not_retried(office_gateway, caplog, status, code, error):
    status, headers, body = _json_response(status, {"error": code, "message": _SAMPLE_TOKEN})
    headers["Retry-After"] = "2"
    url, ca, server, _ = office_gateway([(status, headers, body)])
    client = OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca)
    with pytest.raises(error) as failure:
        client.convert(_ZIP_SAMPLE, "docx", "pdf")
    if status == 429:
        assert failure.value.retry_after == 2
    assert _SAMPLE_TOKEN not in (str(failure.value) + caplog.text)
    assert len(server.calls) == 1


def test_office_retries_busy_and_uses_remaining_budget(office_gateway):
    url, ca, server, _ = office_gateway([_json_response(503, {"error": "busy"}), _pdf_response()])
    client = OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca, max_retries=1)
    assert client.convert(_ZIP_SAMPLE, "docx", "pdf", update_fields=False, timeout=10).page_count == 3
    assert len(server.calls) == 2
    assert server.calls[0].endswith("update_fields=0")
    first, second = [int(h["X-Timeout-Ms"]) for h in server.headers_seen]
    assert 1000 <= second < first <= 5000


def test_office_deadline_covers_trickled_body(office_gateway):
    def trickle(stream):
        for byte in b"%PDF-1.4 synthetic slow body":
            stream.write(bytes([byte]))
            time.sleep(0.06)

    url, ca, server, _ = office_gateway([
        (200, {"Content-Type": "application/pdf", "Content-Length": "28", "X-Page-Count": "1"}, trickle),
    ])
    client = OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca)
    start = time.monotonic()
    with pytest.raises(office_errors.ConversionTimeoutError):
        client.convert(_ZIP_SAMPLE, "docx", "pdf", timeout=0.35)
    assert time.monotonic() - start < 1.2
    assert len(server.calls) == 1


@pytest.mark.parametrize("src,dst,data,media,pages", [
    ("docx", "docx", _ZIP_SAMPLE, "wordprocessingml.document", 2),
    ("ppt", "pptx", _OLE_SAMPLE, "presentationml.presentation", None),
])
def test_office_ooxml_response(office_gateway, src, dst, data, media, pages):
    headers = {
        "Content-Type": "application/vnd.openxmlformats-officedocument." + media,
        "Content-Length": str(len(_ZIP_SAMPLE)),
    }
    if pages is not None:
        headers["X-Page-Count"] = str(pages)
    url, ca, _, _ = office_gateway([(200, headers, _ZIP_SAMPLE)])
    result = OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca).convert(data, src, dst)
    assert result.data == _ZIP_SAMPLE and result.page_count == pages


@pytest.mark.parametrize("header,value,error", [
    ("Content-Type", "text/html", office_errors.OfficeProtocolError),
    ("Content-Length", str(64 * 1024**2 + 1), office_errors.PayloadTooLargeError),
    ("Content-Length", "100", office_errors.OfficeProtocolError),
    ("X-Page-Count", "0", office_errors.OfficeProtocolError),
    ("X-Warnings", "malformed", office_errors.OfficeProtocolError),
])
def test_office_rejects_invalid_response(office_gateway, header, value, error):
    status, headers, body = _pdf_response()
    headers[header] = value
    url, ca, _, _ = office_gateway([(status, headers, body)])
    with pytest.raises(error):
        OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca).convert(_ZIP_SAMPLE, "xlsx", "pdf")


def test_office_rejects_signatures_and_options(office_gateway):
    status, headers, body = _pdf_response(body=b"wrong signature")
    url, ca, server, _ = office_gateway([(status, headers, body)])
    client = OfficeClient(url, _SAMPLE_TOKEN, ca_file=ca)
    for args in [(b"wrong", "docx", "pdf"), (_ZIP_SAMPLE, "docx", "docx", False),
                 (_ZIP_SAMPLE, "xlsx", "pdf", True), (_ZIP_SAMPLE, "xls", "pdf")]:
        with pytest.raises(office_errors.OfficeProtocolError):
            client.convert(*args)
    assert server.calls == []
    with pytest.raises(office_errors.OfficeProtocolError, match="文件签名"):
        client.convert(_ZIP_SAMPLE, "docx", "pdf")
    assert len(server.calls) == 1


def test_legacy_uses_configured_route_policy(monkeypatch):
    monkeypatch.setattr(wgnet.config, "_proxy", None)
    monkeypatch.setattr(wgnet.config, "_strict", False)
    monkeypatch.delenv(wgnet.config.ENV_PROXY, raising=False)

    server = _ScriptedServer([_pdf_response()])
    create_connection = socket.create_connection

    def connect(address, *args, **kwargs):
        assert address == (_HOST, server.port)
        return create_connection(("127.0.0.1", server.port), *args, **kwargs)

    monkeypatch.setattr(socket, "create_connection", connect)
    client = WordPdfClient(f"http://{_HOST}:{server.port}", max_retries=0)
    try:
        assert client.convert(_ZIP_SAMPLE).page_count == 3
        monkeypatch.setattr(wgnet.config, "_strict", True)
        with pytest.raises(office_errors.ConnectionUnavailableError):
            client.convert(_ZIP_SAMPLE)
        assert len(server.calls) == 1
    finally:
        server.stop()


def test_legacy_retries_with_a_fresh_request_budget(monkeypatch):
    from types import SimpleNamespace
    from pybase.office import client as client_module

    delays = []
    monkeypatch.setattr(client_module, "time", SimpleNamespace(monotonic=time.monotonic, sleep=delays.append))
    server = _ScriptedServer([_json_response(503, {"error": "busy"}), _pdf_response()])
    try:
        client = WordPdfClient(server.base_url, timeout=1, retry_interval=2, max_retries=1)
        assert client.convert(_ZIP_SAMPLE).page_count == 3
        assert delays == [2]
        assert len(server.calls) == 2
    finally:
        server.stop()


def test_legacy_preserves_conversion_failed_code_without_echoing_message():
    server = _ScriptedServer([_json_response(422, {"error": "conversion_failed", "message": _SAMPLE_TOKEN})])
    try:
        with pytest.raises(office_errors.ConversionFailedError) as failure:
            WordPdfClient(server.base_url).convert(_ZIP_SAMPLE)
        assert _SAMPLE_TOKEN not in str(failure.value)
        assert len(server.calls) == 1
    finally:
        server.stop()

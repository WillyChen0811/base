import json
import socket
import sys
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))
import awake
import client


@pytest.fixture
def gw():
    """假网关：记下收到的 (方法, 路径, 钥匙, 请求体)；key 不对回 401。"""
    got = []

    class H(BaseHTTPRequestHandler):
        def _do(self):
            n = int(self.headers.get('Content-Length') or 0)
            body = json.loads(self.rfile.read(n)) if n else None
            got.append((self.command, self.path, self.headers.get('Authorization'), body))
            code = 200 if self.headers.get('Authorization') == 'Bearer k' else 401
            self.send_response(code)
            self.send_header('Content-Type', 'application/json')
            self.end_headers()
            self.wfile.write(b'{}' if code == 200 else b'{"error":"bad key"}')

        do_POST = do_DELETE = _do

        def log_message(self, *a):
            pass

    srv = ThreadingHTTPServer(('127.0.0.1', 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f'http://127.0.0.1:{srv.server_port}', got
    srv.shutdown()


def dead_url():
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return f'http://127.0.0.1:{port}'


def test_hold_and_release_falls_back(gw):
    url, got = gw
    warns = []
    with awake.AwakeHold('testhost run r1', urls=[dead_url(), url], key='k', warn=warns.append) as h:
        assert h.url == url
    assert warns == []
    (m1, p1, k1, b1), (m2, p2, k2, _) = got
    assert (m1, p1, k1) == ('POST', '/gw/awake/hold', 'Bearer k')
    assert b1['service'] == 'testhost' and b1['seconds'] == awake.HOLD_SECONDS and b1['note'] == 'testhost run r1'
    assert m2 == 'DELETE' and p2 == f'/gw/awake/hold?service=testhost&id={h.id}' and k2 == 'Bearer k'


def test_failure_warns_once_and_never_raises(gw):
    url, got = gw
    warns = []
    with awake.AwakeHold('x', urls=[url], key='wrong', warn=warns.append) as h:
        h._hold()                       # 续期也失败：不再重复提示
    assert len(warns) == 1 and 'bad key' in warns[0]
    assert [g[0] for g in got] == ['POST', 'POST']     # 没登记上就不发 DELETE


def test_urls_env(monkeypatch):
    monkeypatch.setenv('TESTHOST_AWAKE_URL', 'off')
    assert awake._urls() == []
    monkeypatch.setenv('TESTHOST_AWAKE_URL', 'http://a:1/, http://b:2')
    assert awake._urls() == ['http://a:1', 'http://b:2']
    monkeypatch.delenv('TESTHOST_AWAKE_URL')
    monkeypatch.setenv('TESTHOST_AWAKE_FALLBACK', 'http://c:3')
    assert awake._urls() == ['http://127.0.0.1:18192', 'http://c:3']


def test_key_file(monkeypatch, tmp_path):
    f = tmp_path / 'key.txt'
    f.write_text('# c\n\n  sekret \n')
    monkeypatch.setenv('TESTHOST_AWAKE_KEY', str(f))
    assert awake._key() == 'sekret'
    monkeypatch.setenv('TESTHOST_AWAKE_KEY', str(tmp_path / 'none'))
    assert awake._key() == ''


def test_client_main_registers(monkeypatch, gw):
    url, got = gw
    monkeypatch.setenv('TESTHOST_AWAKE_URL', url)
    monkeypatch.delenv('TESTHOST_LOCAL', raising=False)
    calls = []

    class FakeTr:
        def call(self, cmd, stdin=None):
            calls.append((cmd, [g[0] for g in got]))
            return {'ok': True}

    monkeypatch.setattr(client, 'selected_transport', lambda a: FakeTr())
    monkeypatch.setattr(awake, '_key', lambda: 'k')
    assert client.main(['ping']) == 0
    assert calls == [('ping', ['POST'])]           # 先登记再连 Studio
    assert [g[0] for g in got] == ['POST', 'DELETE']
    assert got[0][3]['note'] == 'testhost ping'


def test_client_main_selftest_skips(monkeypatch, gw):
    url, got = gw
    monkeypatch.setenv('TESTHOST_AWAKE_URL', url)

    class FakeTr:
        def call(self, cmd, stdin=None):
            return {'ok': True}

    assert client.main(['ping'], transport_factory=lambda a: FakeTr()) == 0
    assert got == []

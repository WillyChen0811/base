"""用 Studio 期间向 omlx 网关的不睡眠管理登记（服务名 testhost），用完释放。只用标准库。

网关接口见 go/README.md「omlxgw → 不睡眠」。地址：环境变量 TESTHOST_AWAKE_URL（逗号分隔可多个，
TESTHOST_AWAKE_URL=off 关掉登记）；缺省先试本机 127.0.0.1:18192（在 Ubuntu 上），
再试 TESTHOST_AWAKE_FALLBACK（缺省 http://192.168.65.2:18192，即 Ubuntu 网关的带钥匙入口，同本文件 --host 缺省一样指现有机器）。
钥匙：TESTHOST_AWAKE_KEY 指的文件（缺省 ~/.omlx-agent/key.txt），有就带上（网关的网络入口要验，本机入口不验）。
登记不上只提示一次，不影响测试本身。"""
import json
import os
import re
import socket
import sys
import threading
import urllib.request
from pathlib import Path

SERVICE = "testhost"
HOLD_SECONDS = 180      # 每次登记管 3 分钟
RENEW_SECONDS = 60      # 每分钟续一次；客户端被杀，最多 3 分钟后自动失效

_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))   # 不走 http_proxy


def _urls():
    env = os.environ.get("TESTHOST_AWAKE_URL", "").strip()
    if env.lower() == "off":
        return []
    if env:
        return [u.strip().rstrip("/") for u in env.split(",") if u.strip()]
    urls = ["http://127.0.0.1:18192"]
    fb = os.environ.get("TESTHOST_AWAKE_FALLBACK", "http://192.168.65.2:18192").strip()
    urls += [u.strip().rstrip("/") for u in fb.split(",") if u.strip()]
    return urls


def _key():
    p = Path(os.environ.get("TESTHOST_AWAKE_KEY", str(Path.home() / ".omlx-agent" / "key.txt"))).expanduser()
    try:
        for line in p.read_text().splitlines():
            line = line.strip()
            if line and not line.startswith("#"):
                return line
    except OSError:
        pass
    return ""


class AwakeHold:
    """with AwakeHold(note) as h: ...  期间每分钟续期，退出时释放。"""

    def __init__(self, note="", *, urls=None, key=None, warn=None):
        self.urls = _urls() if urls is None else urls
        self.key = _key() if key is None else key
        host = re.sub(r"[^A-Za-z0-9._:@-]", "_", socket.gethostname())[:60]
        self.id = f"{host}-{os.getpid()}-{threading.get_ident() % 100000}"
        self.note = note[:200]
        self.url = None             # 登记成功的那个网关
        self.warned = False
        self.warn = warn or (lambda m: print(m, file=sys.stderr, flush=True))
        self._stop = threading.Event()
        self._th = None

    def _req(self, url, method, path, body=None):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(url + path, data=data, method=method)
        if data is not None:
            req.add_header("Content-Type", "application/json")
        if self.key:
            req.add_header("Authorization", "Bearer " + self.key)
        with _opener.open(req, timeout=3) as r:
            return json.load(r)

    def _hold(self):
        body = {"service": SERVICE, "id": self.id, "seconds": HOLD_SECONDS, "note": self.note}
        errs = []
        for url in ([self.url] if self.url else []) + [u for u in self.urls if u != self.url]:
            try:
                self._req(url, "POST", "/gw/awake/hold", body)
                self.url = url
                return True
            except Exception as e:      # 连不上、401、400（网关没登记 testhost）……都只提示
                detail = ""
                if hasattr(e, "read"):
                    try:
                        detail = " " + e.read().decode("utf-8", "replace")[:200]
                    except Exception:
                        pass
                errs.append(f"{url}: {e}{detail}")
        if not self.warned and self.urls:
            self.warned = True
            self.warn("提示：没登记上 Studio 不睡眠管理（继续跑，Studio 可能会睡）：" + "；".join(errs))
        return False

    def _loop(self):
        while not self._stop.wait(RENEW_SECONDS):
            self._hold()

    def __enter__(self):
        if self.urls:
            self._hold()
            self._th = threading.Thread(target=self._loop, daemon=True)
            self._th.start()
        return self

    def __exit__(self, *exc):
        self._stop.set()
        if self.url:
            try:
                self._req(self.url, "DELETE", f"/gw/awake/hold?service={SERVICE}&id={self.id}")
            except Exception:
                pass                    # 释放不了也没事：3 分钟后自动过期
        return False

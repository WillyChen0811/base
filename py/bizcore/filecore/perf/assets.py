"""从服务器取运行时资产（JMeter 压缩包 / JDK 安装包），并在本地留一份。

**本地缓存按 sha256 认**：JMeter 包 90MB、JDK 200MB，每次开工重下一遍没道理。
服务器给的 sha256 与本地那份对得上就直接用；对不上（服务器换版本了）才重下。

缓存放 `~/.filecore/perf/assets/`，**不放性能工作区**：工作区是用户能随手删的地方，
而恢复功能要靠这份压缩包——放里面的话，用户清一次工作区就再也恢复不了了。
"""

from __future__ import annotations

import errno
import hashlib
import json
import os
import shutil
import urllib.error
import urllib.parse
import urllib.request
from typing import Dict, List, Optional


def cache_dir() -> str:
    d = os.path.join(os.path.expanduser("~/.filecore"), "perf", "assets")
    os.makedirs(d, exist_ok=True)
    return d


def _sha256(path: str) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as f:
        for chunk in iter(lambda: f.read(4 * 1024 * 1024), b""):
            h.update(chunk)
    return h.hexdigest()


def local_path(name: str) -> str:
    """资产名 → 缓存里那份的路径。**名字是服务器给的，要挡住 `../`**：这一步之后
    是 `open(tmp, 'wb')` 写文件再 `shutil.move`，一个 `../..` 开头的资产名会把
    下载内容落到缓存目录外面去（后端配错了地址、或者对面返回的清单不对劲，都够）。

    认不出的名字返回空串，调用方按"本地没有这一份"处理——与 `trash._resolve`、
    `history._resolve` 同一条。
    """
    root = cache_dir()
    base = os.path.basename(str(name or "").strip())
    if not base or base.startswith("."):
        return ""
    path = os.path.join(root, base)
    if os.path.abspath(os.path.dirname(path)) != os.path.abspath(root):
        return ""
    return path


def is_cached(name: str, sha256: str = "") -> bool:
    """本地那份还能用吗。给了 sha256 就核对，没给就只看在不在。"""
    path = local_path(name)
    if not os.path.isfile(path):
        return False
    if not sha256:
        return True
    return _sha256(path) == sha256


def _unreachable_hint(backend_url: str, e: Exception) -> str:
    """连不上后端时说人话。

    **现场机连不上公司 backend 是预期行为**，不是故障——那台机器本来就在客户
    网络里。可原先直接把 Python 的异常抛给用户看（`<urlopen error [WinError
    10061] 由于目标计算机积极拒绝...>`），只会让人以为程序坏了，猜不到旁边
    那个「用本地压缩包」才是该走的路。

    只对"连接被拒 / 连不上"这一类换说法。其余错误（返回不是 JSON、超时、
    证书问题…）原样透出——**掩盖真问题比说得难听更糟**。
    """
    refused = isinstance(e, ConnectionRefusedError) or getattr(e, "errno", None) in (
        errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH)
    reason = getattr(e, "reason", None)
    if not refused and isinstance(reason, OSError):
        refused = isinstance(reason, ConnectionRefusedError) or reason.errno in (
            errno.ECONNREFUSED, errno.EHOSTUNREACH, errno.ENETUNREACH)
    if refused:
        return (f"连不上后端 {backend_url}（现场机通常就是连不上的）。"
                f"装 JMeter 请用下面的「用本地压缩包」；"
                f"确实要连公司后端的话，去系统设置里把地址填对。")
    return f"连不上服务器或返回不对：{e}"


def list_remote(backend_url: str, timeout: int = 20) -> dict:
    """问服务器有哪些资产。"""
    url = backend_url.rstrip("/") + "/api/perf/assets"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, OSError, ValueError) as e:
        return {"ok": False, "error": _unreachable_hint(backend_url, e), "assets": []}

    assets = data.get("assets", [])
    for a in assets:
        a["cached"] = is_cached(a.get("name", ""), a.get("sha256", ""))
        a["local_path"] = local_path(a["name"]) if a.get("cached") else ""
    return {"ok": True, "assets": assets, "message": data.get("message", "")}


def fetch(backend_url: str, name: str, sha256: str = "",
          on_progress=None, timeout: int = 60) -> dict:
    """取一个资产到本地缓存。已经有对得上的就直接用，不重下。

    **先下到临时文件再改名**：下一半断网的话，半截文件留在缓存里，下次
    `is_cached` 一看在就直接用，解压时才炸——那时用户完全想不到是下载没下完。
    """
    if is_cached(name, sha256):
        return {"ok": True, "path": local_path(name), "cached": True}

    # `safe=""`：默认的 `safe="/"` 会让 `../../x` 原样出现在请求路径里。
    # 文件系统那半 `local_path` 已经挡住了，URL 这半也不能留着
    url = backend_url.rstrip("/") + "/api/perf/assets/" + urllib.parse.quote(name, safe="")
    dest = local_path(name)
    if not dest:
        # 空串是 `local_path` 认不出这个名字（见它的说明）。不拦的话 `dest + ".part"`
        # 就是 `.part`，下载内容会落在当前工作目录里
        return {"ok": False, "error": f"这个资产名不能用来存文件：{name}"}
    tmp = dest + ".part"
    try:
        with urllib.request.urlopen(url, timeout=timeout) as resp:
            total = int(resp.headers.get("Content-Length") or 0)
            got = 0
            with open(tmp, "wb") as f:
                while True:
                    chunk = resp.read(1024 * 1024)
                    if not chunk:
                        break
                    f.write(chunk)
                    got += len(chunk)
                    if on_progress:
                        on_progress(got, total)
    except (urllib.error.URLError, OSError) as e:
        if os.path.exists(tmp):
            os.remove(tmp)
        return {"ok": False, "error": f"下载失败：{e}"}

    if sha256:
        got_sha = _sha256(tmp)
        if got_sha != sha256:
            os.remove(tmp)
            return {"ok": False,
                    "error": "下载完的文件校验不通过，可能传输中出错了，请重试"}

    shutil.move(tmp, dest)
    return {"ok": True, "path": dest, "cached": False}

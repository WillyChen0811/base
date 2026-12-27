"""Fiddler 抓包（.saz）导入成一次录制。

**做成"导入成录制"而不是"saz 直接转 jmx"**：脚本好不好用，靠的是导入之后那一
整套——自动关联、参数化、划事务、试跑、导出 jmx，全都架在 requests 表上。单写
一条 saz→jmx 的旁路等于把那套东西再造一遍，造出来的那份还没人维护。所以这里只
负责把 saz 翻成 `requests` 表那套字段，**字段名与录制代理送上来的一模一样**
（`macClient/src/main/traffic/proxy.js` 的 `_record`），中间不做映射。

saz 就是个 zip，一次会话三个文件：

    raw/<n>_c.txt   请求原文（起始行 + 头 + 体）
    raw/<n>_s.txt   响应原文
    raw/<n>_m.xml   元数据（时间、客户端/服务端 IP、进程名）

四个真实存在的坑：

- **`_c.txt` 的起始行对 HTTPS 会话是相对路径**（`GET /api/login HTTP/1.1`），
  http/https 分不出来，而它决定脚本打到哪个端口。判据是**包里那条 CONNECT
  隧道记录**——浏览器走 https 必先 CONNECT，Fiddler 把它单独记一条，目标就是
  `host:443`。所以先扫一遍收集隧道过的 host，再据此给相对 URL 定 scheme；
  两条路都定不下来的按 http 处理并**报出条数**，不能悄悄猜。
- **CONNECT 那条本身不是业务请求**，跳过（不跳的话脚本里会多出一堆打不通的
  `CONNECT host:443`），但要计数报出来——用户在 Fiddler 里数得到那些行。
- **正文可能是 chunked + gzip 两层**。Fiddler 保存的是链路上的原样，没点过
  "Decode" 的包两层都在。存进库的一律是解开的：存 gzip 二进制块界面看不了、
  关联也扫不出（与代理侧同一条口径）。解不开就写明 `body_note`，
  "这条为什么没 body" 必须当场答得上来。
- **时间戳必须单调且真实**：事务归属靠 `wall_time` 一个字段算（见
  `store.reassign_transactions`）。Fiddler 对没走完的会话写 `0001-01-01`，
  照抄进去那几条会被甩到所有事务前面。所以无效时间一律顺延上一条 1 毫秒。
"""

from __future__ import annotations

import gzip
import os
import re
import zipfile
import zlib
from datetime import datetime
from typing import Dict, List, Optional, Tuple
from urllib.parse import urlsplit
from xml.etree import ElementTree as ET

# 二进制类型不存正文，与录制代理同一批前缀：存了界面也看不了
_BINARY_MIME_PREFIXES = (
    "image/", "font/", "audio/", "video/",
    "application/octet-stream", "application/pdf", "application/zip",
    "application/x-msdownload", "application/vnd.ms-", "application/x-font",
)

# 与 proxy.js 的 DEST_TO_TYPE 一致：浏览器发的 sec-fetch-dest 最准，Fiddler 也抓到了
_DEST_TO_TYPE = {
    "document": "Document", "iframe": "Document", "frame": "Document",
    "xmlhttprequest": "XHR", "fetch": "Fetch",
    "script": "Script", "style": "Stylesheet", "image": "Image", "font": "Font",
    "audio": "Media", "video": "Media", "track": "Media",
    "manifest": "Manifest", "worker": "Script", "sharedworker": "Script",
    "empty": "Fetch", "object": "Other", "embed": "Other", "report": "Other",
}

_RAW_RE = re.compile(r"(?:^|/)raw/(\d+)_([cms])\.(?:txt|xml)$", re.I)


class SazError(Exception):
    """包本身读不了（不是 zip、被加密、里面没有 raw/）。"""


# ---------------------------------------------------------------- 报文拆解

def _split_message(raw: bytes) -> Tuple[bytes, bytes]:
    """拆成头部与正文。CRLF 与 LF 都认——手工编辑过的包两种都见过。"""
    idx = raw.find(b"\r\n\r\n")
    if idx >= 0:
        return raw[:idx], raw[idx + 4:]
    idx = raw.find(b"\n\n")
    if idx >= 0:
        return raw[:idx], raw[idx + 2:]
    return raw, b""


def _parse_head(head: bytes) -> Tuple[str, Dict[str, str]]:
    """起始行 + 头字典。重复的头合并成多行值（与代理侧 cleanHeaders 同）。"""
    text = head.decode("utf-8", errors="replace")
    lines = [l for l in re.split(r"\r?\n", text) if l.strip()]
    if not lines:
        return "", {}
    headers: Dict[str, str] = {}
    for line in lines[1:]:
        if ":" not in line:
            continue
        k, v = line.split(":", 1)
        k = k.strip()
        v = v.strip()
        if not k:
            continue
        headers[k] = f"{headers[k]}\n{v}" if k in headers else v
    return lines[0].strip(), headers


def _header(headers: Dict[str, str], name: str) -> str:
    name = name.lower()
    for k, v in headers.items():
        if k.lower() == name:
            return v
    return ""


def _dechunk(body: bytes) -> Optional[bytes]:
    """解 chunked。格式不对就返回 None——半截的正文比没有更误导人。"""
    out = bytearray()
    pos = 0
    while pos < len(body):
        end = body.find(b"\r\n", pos)
        if end < 0:
            return None
        size_line = body[pos:end].split(b";")[0].strip()
        try:
            size = int(size_line, 16)
        except ValueError:
            return None
        pos = end + 2
        if size == 0:
            return bytes(out)
        out += body[pos:pos + size]
        pos += size + 2
    return bytes(out)


def _decompress(body: bytes, encoding: str) -> Tuple[Optional[bytes], Optional[str]]:
    enc = (encoding or "").lower().strip().split(",")[-1].strip()
    if not enc or enc == "identity":
        return body, None
    try:
        if enc in ("gzip", "x-gzip"):
            return gzip.decompress(body), None
        if enc == "deflate":
            try:
                return zlib.decompress(body), None
            except zlib.error:
                # 有的服务端发的是裸 deflate（没有 zlib 头）
                return zlib.decompress(body, -zlib.MAX_WBITS), None
        if enc == "br":
            try:
                import brotli  # type: ignore
            except ImportError:
                return None, "响应体是 br 压缩的，本机没装 brotli，解不开"
            return brotli.decompress(body), None
        if enc == "zstd":
            try:
                from compression import zstd  # type: ignore  (Python 3.14+)
            except ImportError:
                return None, "响应体是 zstd 压缩的，当前 Python 解不开"
            return zstd.decompress(body), None
    except Exception as e:  # 压缩流被截断是常事
        return None, f"解压失败（{enc}）：{e}"
    return None, f"无法解压的编码（{enc}）"


def _resource_type(headers: Dict[str, str], mime: str) -> str:
    dest = _header(headers, "sec-fetch-dest").lower()
    if dest in _DEST_TO_TYPE:
        return _DEST_TO_TYPE[dest]
    if _header(headers, "x-requested-with").lower() == "xmlhttprequest":
        return "XHR"
    ct = (mime or "").lower()
    if ct.startswith("text/html"):
        return "Document"
    if ct.startswith("text/css"):
        return "Stylesheet"
    if "javascript" in ct:
        return "Script"
    if ct.startswith("image/"):
        return "Image"
    if ct.startswith("font/") or "font" in ct:
        return "Font"
    if "json" in ct or "xml" in ct:
        return "Fetch"
    return "Other"


# ---------------------------------------------------------------- 元数据

def _parse_time(text: str) -> Optional[float]:
    """Fiddler 写的是 7 位小数的 ISO8601，`fromisoformat` 只吃 6 位，先截一刀。

    没走完的会话 Fiddler 写 `0001-01-01T00:00:00`，那不是时间，当没有。
    """
    if not text:
        return None
    s = text.strip()
    m = re.match(r"^(\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2})(\.\d+)?(Z|[+-]\d{2}:?\d{2})?$", s)
    if not m:
        return None
    frac = (m.group(2) or "")[:7]           # '.' + 6 位
    tz = (m.group(3) or "").replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(m.group(1) + frac + tz)
    except ValueError:
        return None
    if dt.year < 1990:
        return None
    return dt.timestamp()


def _parse_meta(raw: bytes) -> dict:
    """从 _m.xml 取时间与 IP。**读不了就当没有**：元数据缺失不该让整条丢掉。"""
    out: dict = {"flags": {}}
    try:
        root = ET.fromstring(raw.decode("utf-8", errors="replace"))
    except ET.ParseError:
        return out
    timers = root.find(".//SessionTimers")
    if timers is not None:
        for key in ("ClientBeginRequest", "ClientDoneResponse", "ServerBeginResponse"):
            ts = _parse_time(timers.get(key) or "")
            if ts:
                out[key] = ts
    for flag in root.findall(".//SessionFlags/SessionFlag"):
        name = (flag.get("N") or "").lower()
        if name:
            out["flags"][name] = flag.get("V") or ""
    return out


# ---------------------------------------------------------------- 主流程

def _entries(zf: zipfile.ZipFile) -> Dict[int, Dict[str, str]]:
    """按会话号归拢 raw 下的三个文件。序号按**数字**排，字典序会把 10 排到 2 前面。"""
    groups: Dict[int, Dict[str, str]] = {}
    for name in zf.namelist():
        m = _RAW_RE.search(name)
        if m:
            groups.setdefault(int(m.group(1)), {})[m.group(2).lower()] = name
    return groups


def _tunnel_hosts(zf: zipfile.ZipFile, groups: Dict[int, Dict[str, str]]) -> set:
    """先扫一遍 CONNECT，记下哪些 host 走过 https 隧道。"""
    hosts = set()
    for n in sorted(groups):
        path = groups[n].get("c")
        if not path:
            continue
        try:
            head, _ = _split_message(zf.read(path))
        except Exception:
            continue
        line, _ = _parse_head(head)
        parts = line.split()
        if len(parts) >= 2 and parts[0].upper() == "CONNECT":
            hosts.add(parts[1].split(":")[0].lower())
    return hosts


def _request_url(line: str, headers: Dict[str, str], tunnels: set) -> Tuple[str, str, bool]:
    """→ (完整 url, method, scheme 是不是猜的)"""
    parts = line.split()
    method = parts[0].upper() if parts else "GET"
    target = parts[1] if len(parts) >= 2 else "/"
    if target.lower().startswith(("http://", "https://")):
        return target, method, False

    host = _header(headers, "host") or ""
    hostname = host.split(":")[0].lower()
    port = host.split(":")[1] if ":" in host else ""
    if port == "443" or hostname in tunnels:
        scheme = "https"
        guessed = False
    else:
        scheme = "http"
        guessed = True
    if not target.startswith("/"):
        target = "/" + target
    return f"{scheme}://{host}{target}", method, guessed


def parse_saz(path: str) -> dict:
    """解析一份 .saz。

    → `{records, warnings, total, skipped_connect}`；records 直接喂
    `TrafficStore.append_requests`。
    """
    if not os.path.exists(path):
        raise SazError(f"文件不在：{path}")

    try:
        zf = zipfile.ZipFile(path)
    except zipfile.BadZipFile:
        raise SazError("这不是一个 .saz 包（zip 都打不开）")

    warnings: List[str] = []
    records: List[dict] = []
    skipped_connect = 0
    guessed_http = 0
    broken = 0

    with zf:
        groups = _entries(zf)
        if not groups:
            raise SazError("包里没有 raw/ 目录，不像是 Fiddler 存出来的 .saz")
        tunnels = _tunnel_hosts(zf, groups)

        last_ts = 0.0
        base_ts = os.path.getmtime(path)     # 时间全丢时的兜底基准
        no_time = 0

        for seq, n in enumerate(sorted(groups), start=1):
            files = groups[n]
            if "c" not in files:
                broken += 1
                continue
            try:
                req_raw = zf.read(files["c"])
                res_raw = zf.read(files["s"]) if "s" in files else b""
                meta = _parse_meta(zf.read(files["m"])) if "m" in files else {"flags": {}}
            except RuntimeError as e:
                # zipfile 对加密包就抛这个，报到界面上得说人话
                raise SazError(f"包读不了，可能设了密码：{e}")
            except Exception:
                broken += 1
                continue

            req_head, req_body = _split_message(req_raw)
            line, req_headers = _parse_head(req_head)
            if not line:
                broken += 1
                continue

            url, method, guessed = _request_url(line, req_headers, tunnels)
            if method == "CONNECT":
                skipped_connect += 1
                continue
            if guessed:
                guessed_http += 1

            # ---- 响应
            status = 0
            status_text = ""
            res_headers: Dict[str, str] = {}
            body_kind = "none"
            body_text = None
            body_note = None
            raw_len = 0
            if res_raw:
                res_head, res_body = _split_message(res_raw)
                res_line, res_headers = _parse_head(res_head)
                m = re.match(r"HTTP/[\d.]+\s+(\d{3})\s*(.*)$", res_line)
                if m:
                    status = int(m.group(1))
                    status_text = m.group(2).strip()
                raw_len = len(res_body)

                if "chunked" in _header(res_headers, "transfer-encoding").lower():
                    dechunked = _dechunk(res_body)
                    if dechunked is None:
                        res_body, body_note = b"", "chunked 正文不完整，解不开"
                    else:
                        res_body = dechunked

                mime = _header(res_headers, "content-type").split(";")[0].strip()
                if body_note:
                    body_kind = "error"
                elif not res_body:
                    body_kind = "none"
                    body_note = f"{status} 无正文" if status in (204, 304) else "响应体为空"
                elif mime.lower().startswith(_BINARY_MIME_PREFIXES):
                    body_kind = "skipped"
                    body_note = f"二进制类型不存正文（{mime}）"
                else:
                    buf, note = _decompress(res_body, _header(res_headers, "content-encoding"))
                    if buf is None:
                        body_kind, body_note = "error", note
                    else:
                        body_kind = "inline"     # 大的由 store 落文件
                        body_text = buf.decode("utf-8", errors="replace")
            else:
                body_note = "包里没有这条的响应（Fiddler 存包时会话还没走完）"

            # ---- 时间。事务归属只认 wall_time，所以必须单调
            ts = meta.get("ClientBeginRequest")
            if not ts:
                no_time += 1
                ts = (last_ts or base_ts) + 0.001
            elif ts <= last_ts:
                ts = last_ts + 0.001
            last_ts = ts
            done = meta.get("ClientDoneResponse") or 0
            duration = round((done - ts) * 1000, 3) if done and done > ts else 0

            parts = urlsplit(url)
            mime = _header(res_headers, "content-type").split(";")[0].strip()
            records.append({
                "request_id": f"saz{n}",
                "frame_id": None,
                "document_url": _header(req_headers, "referer") or None,
                "resource_type": _resource_type(req_headers, mime),
                "is_redirect": 0,
                "method": method,
                "url": url,
                "url_host": parts.netloc,
                "url_path": parts.path,
                "url_query": parts.query,
                "request_headers": req_headers,
                "post_data": req_body.decode("utf-8", errors="replace") if req_body else None,
                "ts_request": ts,
                "wall_time": ts,
                "status": status,
                "status_text": status_text,
                "mime_type": mime,
                "response_headers": res_headers,
                "remote_ip": meta["flags"].get("x-hostip") or None,
                "remote_port": int(parts.port) if parts.port else (443 if parts.scheme == "https" else 80),
                "protocol": parts.scheme,
                "from_cache": 0,
                "from_service_worker": 0,
                "ts_response": ts + duration / 1000,
                "ts_finished": ts + duration / 1000,
                "duration_ms": duration,
                "encoded_data_length": raw_len,
                "error_text": None,
                "canceled": 0,
                "body_kind": body_kind,
                "body_text": body_text,
                "body_path": None,
                "body_sha256": None,
                "body_size": None,
                "body_base64": 0,
                "body_note": body_note,
            })

    if skipped_connect:
        warnings.append(f"跳过 {skipped_connect} 条 CONNECT 隧道记录（它们不是业务请求）")
    if guessed_http:
        warnings.append(
            f"{guessed_http} 条请求的地址在包里是相对路径、也没有对应的 CONNECT 记录，"
            f"按 http 处理；实际是 https 的话，导出脚本前要在请求列表里核对一下"
        )
    if no_time:
        warnings.append(f"{no_time} 条没有可用的时间戳，按包内顺序顺延（划事务时按顺序看即可）")
    if broken:
        warnings.append(f"{broken} 条读不出内容，已跳过")
    if not records:
        raise SazError("包里没有可导入的请求（只有 CONNECT 或内容都读不出来）")

    return {
        "records": records,
        "warnings": warnings,
        "total": len(records),
        "skipped_connect": skipped_connect,
    }

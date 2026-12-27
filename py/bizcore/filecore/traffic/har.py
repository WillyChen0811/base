"""HAR 1.2 导出与导入。

**导出**留着它有两个用处：拖进 Chrome DevTools 的 Network 面板就能复看整次录制（比自己
写界面可靠），以及跟 jmx 对拍——同一批记录导两种格式，条数对不上就是哪边漏了。

HAR 里带的是**录制时的原值**，不做任何变量替换：它是现场记录，不是回放脚本。

**导入**（`parse_har`）给内置浏览器走不通的现场用：在真实 Chrome 的 F12 Network
里「Save all as HAR」，导进来成一个脚本任务，与自己录的同形（字段同
`store._COLUMNS`），调脚本、导 jmx、压测一路照走。口径见 `parse_har`。
"""

from __future__ import annotations

import base64
import json
import os
from datetime import datetime, timezone
from typing import Any, Dict, List, Optional, Tuple
from urllib.parse import parse_qsl, urlencode, urlsplit


def _headers(d: Dict[str, Any]) -> List[dict]:
    return [{"name": str(k), "value": str(v)} for k, v in (d or {}).items()]


def _iso(ts: float) -> str:
    if not ts:
        return datetime.now(timezone.utc).isoformat()
    return datetime.fromtimestamp(ts, tz=timezone.utc).isoformat()


def build_har(records: List[dict], session: dict) -> str:
    entries = []
    for rec in records:
        url = rec.get("url") or ""
        query = urlsplit(url).query

        post = None
        if rec.get("post_data"):
            ctype = ""
            for k, v in (rec.get("request_headers") or {}).items():
                if k.lower() == "content-type":
                    ctype = str(v)
            post = {"mimeType": ctype or "application/octet-stream", "text": rec["post_data"]}
            if "x-www-form-urlencoded" in ctype.lower():
                post["params"] = [
                    {"name": k, "value": v} for k, v in parse_qsl(rec["post_data"], keep_blank_values=True)
                ]

        body = rec.get("body")
        entries.append({
            "startedDateTime": _iso(rec.get("wall_time")),
            "time": rec.get("duration_ms") or 0,
            "request": {
                "method": rec.get("method") or "GET",
                "url": url,
                "httpVersion": rec.get("protocol") or "HTTP/1.1",
                "headers": _headers(rec.get("request_headers")),
                "queryString": [{"name": k, "value": v} for k, v in parse_qsl(query, keep_blank_values=True)],
                "cookies": [],
                "headersSize": -1,
                "bodySize": len(rec.get("post_data") or ""),
                **({"postData": post} if post else {}),
            },
            "response": {
                "status": rec.get("status") or 0,
                "statusText": rec.get("status_text") or "",
                "httpVersion": rec.get("protocol") or "HTTP/1.1",
                "headers": _headers(rec.get("response_headers")),
                "cookies": [],
                "content": {
                    "size": rec.get("body_size") or 0,
                    "mimeType": rec.get("mime_type") or "",
                    **({"text": body} if body is not None else {}),
                    **({"comment": rec["body_note"]} if rec.get("body_note") else {}),
                },
                "redirectURL": "",
                "headersSize": -1,
                "bodySize": rec.get("encoded_data_length") or -1,
            },
            "cache": {},
            "timings": {"send": 0, "wait": rec.get("duration_ms") or 0, "receive": 0},
            "serverIPAddress": rec.get("remote_ip") or "",
            "comment": f"session={rec.get('session_id')} transaction={rec.get('transaction_id')}",
        })

    har = {
        "log": {
            "version": "1.2",
            "creator": {"name": "macClient 流量录制", "version": "1.0"},
            "pages": [],
            "entries": entries,
            "comment": session.get("name") or "",
        }
    }
    return json.dumps(har, ensure_ascii=False, indent=2)



# ---------------------------------------------------------------- 导入

# 显式限量：HAR 是整个读进内存的 JSON，再大就该在 Chrome 里先过滤再存
MAX_HAR_BYTES = 512 * 1024 * 1024
MAX_ENTRIES = 20000
# 单条响应正文超过这个数不进库（与录制代理同一量级），只记元数据并说明
MAX_BODY_BYTES = 8 * 1024 * 1024

# Chrome HAR 的 `_resourceType` → 本库的 resource_type（与 proxy.js / saz.py 同名）
_HAR_TYPES = {
    "document": "Document", "xhr": "XHR", "fetch": "Fetch", "script": "Script",
    "stylesheet": "Stylesheet", "image": "Image", "font": "Font", "media": "Media",
    "manifest": "Manifest", "ping": "Ping", "texttrack": "Media",
    "eventsource": "EventSource", "preflight": "Preflight", "other": "Other",
    "cspviolationreport": "CSPViolationReport", "signedexchange": "Other",
}



class HarError(Exception):
    """这个文件不是一份能读的 HAR。"""


def _is_binary_mime(mime: str) -> bool:
    """与录制代理、saz 导入同一批前缀：存了界面看不了、关联也扫不出。
    没写类型或类型对不上的交给 UTF-8 解码去判断。"""
    from .saz import _BINARY_MIME_PREFIXES
    return (mime or "").lower().startswith(_BINARY_MIME_PREFIXES)


def _har_ts(text: str) -> Optional[float]:
    if not text:
        return None
    try:
        dt = datetime.fromisoformat(str(text).replace("Z", "+00:00"))
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    ts = dt.timestamp()
    return ts if ts > 631152000 else None      # 1990 年以前的不是真时间


def _har_headers(items: Any) -> Tuple[Dict[str, str], int]:
    """HAR 的头是列表（可重复）→ 字典，重复的合并成多行值（与 saz/代理同）。

    **HTTP/2 的伪头（`:authority`/`:method`/`:path`/`:scheme`）丢掉**：它们不是
    请求头，写进 jmx 就是一条名字带冒号的头，服务端直接 400。
    """
    out: Dict[str, str] = {}
    pseudo = 0
    for h in items or []:
        if not isinstance(h, dict):
            continue
        name = str(h.get("name") or "").strip()
        if not name:
            continue
        if name.startswith(":"):
            pseudo += 1
            continue
        value = str(h.get("value") if h.get("value") is not None else "")
        out[name] = f"{out[name]}\n{value}" if name in out else value
    return out, pseudo


def _post_text(post: Any) -> Tuple[Optional[str], Optional[str]]:
    """→ (请求体文本, 提示)。有 text 用 text；只有 params 的（multipart 常见）拼回去。"""
    if not isinstance(post, dict):
        return None, None
    text = post.get("text")
    if text:
        return str(text), None
    params = post.get("params") or []
    if not params:
        return None, None
    mime = str(post.get("mimeType") or "").lower()
    if "x-www-form-urlencoded" in mime:
        return urlencode([(str(p.get("name") or ""), str(p.get("value") or ""))
                          for p in params if isinstance(p, dict)]), None
    return None, "请求体只有字段列表（多半是 multipart 上传），正文没有导入"


def _response_body(content: Any, mime: str) -> Tuple[str, Optional[str], Optional[str]]:
    """→ (body_kind, body_text, body_note)。只收能读的文本，二进制跳过并说明。"""
    if not isinstance(content, dict):
        return "none", None, "HAR 里没有这条的响应内容"
    text = content.get("text")
    if text is None or text == "":
        size = content.get("size") or 0
        if size and size > 0:
            return "skipped", None, "HAR 没带这条的响应正文（Chrome 存 HAR 时可能没勾带内容，或正文过大）"
        return "none", None, "响应体为空"
    if content.get("encoding") == "base64":
        try:
            raw = base64.b64decode(str(text), validate=False)
        except (ValueError, TypeError):
            return "error", None, "响应正文的 base64 解不开"
        if len(raw) > MAX_BODY_BYTES:
            return "skipped", None, f"响应正文 {len(raw) // 1024} KiB 超过 {MAX_BODY_BYTES // 1048576} MiB，没有导入"
        if _is_binary_mime(mime):
            return "skipped", None, f"二进制类型不存正文（{mime}）"
        try:
            return "inline", raw.decode("utf-8"), None
        except UnicodeDecodeError:
            return "skipped", None, f"正文不是 UTF-8 文本（{mime or '未知类型'}），没有导入"
    text = str(text)
    if len(text.encode("utf-8", errors="replace")) > MAX_BODY_BYTES:
        return "skipped", None, f"响应正文超过 {MAX_BODY_BYTES // 1048576} MiB，没有导入"
    if _is_binary_mime(mime):
        return "skipped", None, f"二进制类型不存正文（{mime}）"
    return "inline", text, None


def _guess_type(entry: dict, headers: Dict[str, str], mime: str) -> str:
    raw = str(entry.get("_resourceType") or "").lower()
    if raw in _HAR_TYPES:
        return _HAR_TYPES[raw]
    from .saz import _resource_type
    return _resource_type(headers, mime)


def load_har(path: str) -> dict:
    """读文件并做最外层的形状检查。拆出来是为了让 parse_har 能直接吃 dict（测试与将来的粘贴导入）。"""
    if not os.path.isfile(path):
        raise HarError(f"文件不在：{path}")
    size = os.path.getsize(path)
    if size > MAX_HAR_BYTES:
        raise HarError(f"文件 {size // 1048576} MiB，超过 {MAX_HAR_BYTES // 1048576} MiB 上限；"
                       f"请在 Chrome 里先按域名或类型过滤再导出")
    try:
        with open(path, "r", encoding="utf-8-sig") as f:
            return json.load(f)
    except UnicodeDecodeError:
        raise HarError("文件不是 UTF-8 文本，不像是 HAR")
    except ValueError as e:
        raise HarError(f"不是合法的 JSON（{e}），可能文件没存完整")


def parse_har(source: Any) -> dict:
    """解析一份 HAR（路径或已读入的 dict）。

    → `{records, warnings, total, skipped}`；records 直接喂 `TrafficStore.append_requests`。

    口径：
    - **顺序照文件里的**（Chrome 按发出先后写）。wall_time 取 `startedDateTime`，
      但事务归属只认它（见 `store.reassign_transactions`），所以**必须单调**：
      倒退或缺失的顺延上一条 1 毫秒，与 saz 导入同规矩；
    - **非 HTTP 的跳过并计数**：`data:`、`blob:`、`chrome-extension:`、`ws(s):`
      （Chrome 把 WebSocket 也写进 HAR），它们进 jmx 是一条打不通的采样器；
    - **响应只收文本**：base64 的按 mimeType 与 UTF-8 判断，二进制、超大的
      只留元数据并在 body_note 里写明原因——"这条为什么没 body"要当场答得上来；
    - HTTP/2 伪头丢掉（见 `_har_headers`）。
    """
    data = load_har(source) if isinstance(source, str) else source
    log = data.get("log") if isinstance(data, dict) else None
    entries = log.get("entries") if isinstance(log, dict) else None
    if not isinstance(entries, list):
        raise HarError("文件里没有 log.entries，不像是浏览器导出的 HAR")

    warnings: List[str] = []
    records: List[dict] = []
    skipped = {"scheme": 0, "broken": 0, "websocket": 0}
    pseudo_total = 0
    body_skipped = 0
    no_time = 0
    post_notes = 0
    last_ts = 0.0
    base_ts = datetime.now(timezone.utc).timestamp()

    if len(entries) > MAX_ENTRIES:
        warnings.append(f"一次最多导入 {MAX_ENTRIES} 条，后面 {len(entries) - MAX_ENTRIES} 条没有导入")
        entries = entries[:MAX_ENTRIES]

    for n, entry in enumerate(entries, start=1):
        if not isinstance(entry, dict) or not isinstance(entry.get("request"), dict):
            skipped["broken"] += 1
            continue
        req = entry["request"]
        res = entry.get("response") if isinstance(entry.get("response"), dict) else {}
        url = str(req.get("url") or "")
        parts = urlsplit(url)
        if str(entry.get("_resourceType") or "").lower() == "websocket" or parts.scheme in ("ws", "wss"):
            skipped["websocket"] += 1
            continue
        if parts.scheme not in ("http", "https") or not parts.netloc:
            skipped["scheme"] += 1
            continue

        req_headers, p1 = _har_headers(req.get("headers"))
        res_headers, p2 = _har_headers(res.get("headers"))
        pseudo_total += p1 + p2

        post, post_note = _post_text(req.get("postData"))
        if post_note:
            post_notes += 1

        content = res.get("content") if isinstance(res.get("content"), dict) else {}
        mime = str(content.get("mimeType") or "").split(";")[0].strip()
        if not mime:
            mime = next((v for k, v in res_headers.items() if k.lower() == "content-type"), "")
            mime = mime.split(";")[0].strip()
        status = int(res.get("status") or 0) if str(res.get("status") or "0").lstrip("-").isdigit() else 0
        body_kind, body_text, body_note = _response_body(content, mime)
        if body_kind in ("skipped", "error"):
            body_skipped += 1
        if status in (204, 304) and body_kind == "none":
            body_note = f"{status} 无正文"
        if post_note:
            body_note = f"{body_note}；{post_note}" if body_note else post_note

        ts = _har_ts(entry.get("startedDateTime"))
        if not ts:
            no_time += 1
            ts = (last_ts or base_ts) + 0.001
        elif ts <= last_ts:
            ts = last_ts + 0.001
        last_ts = ts
        try:
            duration = max(float(entry.get("time") or 0), 0.0)
        except (TypeError, ValueError):
            duration = 0.0

        error_text = None
        if status == 0:
            error_text = str(res.get("_error") or "") or "HAR 里这条没有响应（请求失败或被取消）"
        port = parts.port or (443 if parts.scheme == "https" else 80)
        http_version = str(req.get("httpVersion") or res.get("httpVersion") or "")
        records.append({
            "request_id": f"har{n}",
            "frame_id": None,
            "document_url": next((v for k, v in req_headers.items() if k.lower() == "referer"), None),
            "resource_type": _guess_type(entry, req_headers, mime),
            "is_redirect": 1 if 300 <= status < 400 and res.get("redirectURL") else 0,
            "method": str(req.get("method") or "GET").upper(),
            "url": url,
            "url_host": parts.netloc,
            "url_path": parts.path or "/",
            "url_query": parts.query,
            "request_headers": req_headers,
            "post_data": post,
            "ts_request": ts,
            "wall_time": ts,
            "status": status,
            "status_text": str(res.get("statusText") or ""),
            "mime_type": mime,
            "response_headers": res_headers,
            "remote_ip": str(entry.get("serverIPAddress") or "").strip("[]") or None,
            "remote_port": port,
            "protocol": http_version or parts.scheme,
            "from_cache": 1 if entry.get("_fromCache") else 0,
            "from_service_worker": 0,
            "ts_response": ts + duration / 1000,
            "ts_finished": ts + duration / 1000,
            "duration_ms": round(duration, 3),
            "encoded_data_length": res.get("_transferSize") if isinstance(res.get("_transferSize"), int) else None,
            "error_text": error_text,
            "canceled": 0,
            "body_kind": body_kind,
            "body_text": body_text,
            "body_note": body_note,
        })

    if skipped["websocket"]:
        warnings.append(f"跳过 {skipped['websocket']} 条 WebSocket（JMeter 的 HTTP 采样器发不了）")
    if skipped["scheme"]:
        warnings.append(f"跳过 {skipped['scheme']} 条非 HTTP 请求（data:/blob:/浏览器扩展等）")
    if skipped["broken"]:
        warnings.append(f"{skipped['broken']} 条格式不对，已跳过")
    if body_skipped:
        warnings.append(f"{body_skipped} 条的响应是二进制、过大或没带正文，只导入了请求与响应头")
    if post_notes:
        warnings.append(f"{post_notes} 条请求体只有字段列表（多半是文件上传），正文没有导入")
    if pseudo_total:
        warnings.append(f"去掉了 {pseudo_total} 个 HTTP/2 伪头（:authority 等），它们不是真正的请求头")
    if no_time:
        warnings.append(f"{no_time} 条没有可用的时间戳，按文件顺序顺延")
    if not records:
        raise HarError("HAR 里没有可导入的 HTTP 请求")
    return {"records": records, "warnings": warnings, "total": len(records),
            "skipped": sum(skipped.values())}

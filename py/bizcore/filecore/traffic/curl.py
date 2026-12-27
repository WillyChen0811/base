"""curl 命令的导入与导出（手工发包页那两个按钮）。

**为什么值得做**：调接口的现场，一条请求最常见的形状就是一行 curl——浏览器
开发者工具「复制为 cURL」、接口文档里贴的示例、同事在群里发的那一行。手工
把它拆成方法/网址/十几条头，既慢又漏。反过来，这一页调通的请求要发给别人
复现，curl 是唯一到哪儿都认的写法。

三条口径，与这一页其余部分一致:

- **只解析不猜**。认不出的选项一律进 `warnings` 逐条报出来，**不静默吞掉**
  ——curl 那一堆选项里 `--cert`、`--proxy` 这些是真会改变请求的，悄悄丢掉
  的话用户看到的是"导进来了",实际发出去的是另一条请求。
- **导出用的是"真正要发的那一份头"**,由调用方把界面上合成好的头传进来，
  这边不再补——与「报文原文」同源，所以贴给别人的 curl 与界面上看到的报文
  逐字对得上。
- **有几个头进不来**(Host / Content-Length / Connection / Accept-Encoding)。
  前两个由发包这一层自己算，后两个留着会让"界面上看到的"与"实际发出去的"
  对不上(见 sender 模块里那段);去掉了要**说出来**,进 `dropped`。
"""
from __future__ import annotations

import base64
import hashlib
import os
import re
import shlex
import urllib.parse
from typing import Dict, List, Optional, Tuple

# 导入时不收的头。Host/Content-Length 由发包这层自己算(COMPUTED),
# Connection/Accept-Encoding 见模块 docstring
DROP_ON_IMPORT = {
    "host": "由网址算出来，发包时自己填",
    "content-length": "按 body 的字节数算，发包时自己填",
    "connection": "连接由发包这层自己管（一律 close），写了也不生效",
    "accept-encoding": "这边不解压，留着响应体会是一屏乱码",
}

# 带值的短选项（值可以紧跟在后面，如 -XPOST）
_VALUE_SHORT = "XHdFbuAeToT"


class CurlError(ValueError):
    """这段不是一条能认的 curl 命令。"""


# ------------------------------------------------------------------ 分词

def _split(text: str) -> List[str]:
    """把一段 curl 命令切成参数表。

    比 `shlex.split` 多认四样，都是复制粘贴来的 curl 里天天出现的：

      · 行末的续行符 —— Unix 的 `\\`、Windows cmd 的 `^`、PowerShell 的 `` ` ``；
      · **cmd 里的脱字符转义** —— Chrome 的「复制为 cURL (cmd)」把 `"` 写成
        `^\\^"`、`{` 写成 `^{`。只处理行末那个 `^` 是不够的：参数**里面**
        那些不脱掉，body 会被切成一地碎片（`--data-raw` 那一整段 JSON 变成
        七八段"多出来的一段…忽略了"）；
      · `$'...'` ANSI-C 引法 —— Chrome 复制含中文/换行的头时就是这个写法；
      · 开头那句提示符（`$ ` / `> `）。

    脱完 `^` 之后 `\\"` 就是普通的 POSIX 转义，shlex 自己认得，不用另写一套。

    切不动（引号没配对）时直接报错，不返回半截结果——半截结果导进去是一条
    面目全非的请求，比报错难查得多。
    """
    s = text.strip()
    if not s:
        raise CurlError("没有内容")
    s = re.sub(r"^[$>]\s+", "", s)
    # 续行：反斜杠/脱字符/反引号 + 换行 → 一个空格
    s = re.sub(r"[\\^`]\s*\r?\n\s*", " ", s)
    s = re.sub(r"\r?\n\s*", " ", s)
    if _is_cmd_style(text):
        # `^X` → `X`（`^^` → `^`，从左往右扫一遍，天然不会脱过头）
        s = re.sub(r"\^(.)", r"\1", s, flags=re.S)
    s = _expand_ansi_c(s)
    try:
        parts = shlex.split(s)
    except ValueError as e:
        raise CurlError(f"引号没配对，切不开这段命令：{e}") from e
    if not parts:
        raise CurlError("没有内容")
    return parts


def _is_cmd_style(s: str) -> bool:
    """这段是不是 Windows cmd 那种脱字符转义的写法。

    **不能无条件脱 `^`**：POSIX 那边 `^` 是个普通字符，正则型的 body
    （`{"re":"^\\d+$"}`）里就有，脱掉就把用户的数据改了——而这种改动一声不响，
    发出去才发现匹配不上。所以只认 cmd 独有的两个信号，都不会在 POSIX 那边
    出现：**行末拿 `^` 续行**，以及 Chrome 转义双引号用的 `^\\^"` 那一串。
    """
    return bool(re.search(r"\^\s*\r?\n", s) or '^\\^"' in s)


def _expand_ansi_c(s: str) -> str:
    """把 `$'...'` 换成普通单引号串。

    shlex 不认这种写法，会把 `$` 当成一个独立字符留在值的开头，于是
    `-H $'Cookie: a=b'` 导进来的头名叫 `$Cookie`——这种错在界面上看着
    像是我们把头写坏了。
    """
    out: List[str] = []
    i = 0
    while i < len(s):
        if s[i] == "$" and i + 1 < len(s) and s[i + 1] == "'":
            j, buf = i + 2, []
            while j < len(s) and s[j] != "'":
                if s[j] == "\\" and j + 1 < len(s):
                    buf.append({"n": "\n", "t": "\t", "r": "\r",
                                "\\": "\\", "'": "'", '"': '"'}.get(s[j + 1], s[j + 1]))
                    j += 2
                    continue
                buf.append(s[j])
                j += 1
            # 展开成双引号串，里面的双引号与反斜杠要转义，否则又切不开
            body = "".join(buf).replace("\\", "\\\\").replace('"', '\\"')
            out.append(f'"{body}"')
            i = j + 1
        else:
            out.append(s[i])
            i += 1
    return "".join(out)


def _norm(argv: List[str]) -> List[str]:
    """展开 `-XPOST`、`--header=xxx`、`-sSL` 这几种粘在一起的写法。"""
    out: List[str] = []
    for a in argv:
        if a.startswith("--") and "=" in a:
            k, v = a.split("=", 1)
            out += [k, v]
        elif (len(a) > 2 and a[0] == "-" and a[1] != "-"
              and a[1] in _VALUE_SHORT):
            out += [a[:2], a[2:]]
        elif (len(a) > 2 and a[0] == "-" and a[1] != "-"
              and all(c not in _VALUE_SHORT for c in a[1:])):
            out += [f"-{c}" for c in a[1:]]      # -sSL
        else:
            out.append(a)
    return out


# ------------------------------------------------------------------ 解析

def parse(text: str) -> dict:
    """把一条 curl 命令解析成手工发包页认的形状。

    返回 `{method, url, headers, body, body_kind, form, follow, warnings, dropped}`
    ——正好是界面上那几个格子，前端拿到直接铺进去即可。
    """
    argv = _norm(_split(text))
    head = argv[0].lower()
    if head not in ("curl", "curl.exe"):
        raise CurlError("这段不像 curl 命令（开头不是 curl）")

    method = ""
    url = ""
    headers: Dict[str, str] = {}
    data: List[str] = []          # -d 的几段，最后用 & 接起来
    form: List[dict] = []
    warnings: List[str] = []
    dropped: List[dict] = []
    follow = False
    get_style = False             # -G：data 挪到查询串
    user = ""

    i = 1
    n = len(argv)
    while i < n:
        a = argv[i]

        def val(what: str) -> str:
            nonlocal i
            if i + 1 >= n:
                raise CurlError(f"{what} 后面没跟值")
            i += 1
            return argv[i]

        if a in ("-X", "--request"):
            method = val(a).upper()
        elif a in ("-H", "--header"):
            _take_header(val(a), headers, dropped)
        elif a in ("-d", "--data", "--data-raw", "--data-ascii", "--data-binary"):
            v = val(a)
            if v.startswith("@"):
                warnings.append(f"{a} {v}：从文件取 body 这边做不到，那一段没导进来")
            else:
                data.append(v)
        elif a == "--data-urlencode":
            data.append(_urlencode_piece(val(a)))
        elif a == "--json":
            data.append(val(a))
            headers.setdefault("Content-Type", "application/json")
            headers.setdefault("Accept", "application/json")
        elif a in ("-F", "--form", "--form-string"):
            form.append(_form_field(val(a), a == "--form-string"))
        elif a in ("-b", "--cookie"):
            v = val(a)
            if "=" not in v:
                warnings.append(f"{a} {v}：从文件读 cookie 这边做不到")
            else:
                headers["Cookie"] = v
        elif a in ("-u", "--user"):
            user = val(a)
        elif a in ("-A", "--user-agent"):
            headers["User-Agent"] = val(a)
        elif a in ("-e", "--referer"):
            headers["Referer"] = val(a)
        elif a in ("-L", "--location"):
            follow = True
        elif a in ("-I", "--head"):
            method = method or "HEAD"
        elif a in ("-G", "--get"):
            get_style = True
        elif a == "--url":
            url = val(a)
        elif a in ("-T", "--upload-file"):
            warnings.append(f"{a}：上传整个文件这边做不到，改用「表单+文件」")
            i += 1
        elif a in _IGNORED:
            pass                                  # 认得，但对这边没影响
        elif a in _IGNORED_WITH_VALUE:
            warnings.append(f"{a} 没有对应的设置，忽略了")
            i += 1
        elif a.startswith("-"):
            warnings.append(f"不认识的选项 {a}，忽略了")
        elif not url:
            url = a
        else:
            warnings.append(f"多出来的一段「{a}」，忽略了")
        i += 1

    if not url:
        raise CurlError("这条命令里没有网址")
    if not urllib.parse.urlsplit(url).scheme:
        url = "http://" + url

    body = "&".join(data)
    if get_style and body:
        url = _append_query(url, body)
        body = ""

    if user:
        token = base64.b64encode(user.encode("utf-8")).decode("ascii")
        headers.setdefault("Authorization", f"Basic {token}")

    if not method:
        # -G 是"把 data 挪进查询串再发 GET",别被 data 非空带成 POST
        method = "POST" if (body or form) and not get_style else "GET"

    body_kind = "raw"
    if form:
        body_kind = "multipart" if any(f.get("kind") == "file" for f in form) else "form"

    return {"method": method, "url": url, "headers": headers, "body": body,
            "body_kind": body_kind, "form": form, "follow": follow,
            "warnings": warnings, "dropped": dropped}


# 认得但对这边没影响的开关:静默跳过才对，报一句"不认识"是噪音。
# --insecure/-k：这边本来就不校验证书；--compressed：这边不解压，也不声明。
_IGNORED = {
    "-k", "--insecure", "--compressed", "-s", "--silent", "-S", "--show-error",
    "-v", "--verbose", "-i", "--include", "-f", "--fail", "-g", "--globoff",
    "--no-keepalive", "--http1.1", "--http2", "--tlsv1.2", "-#", "--progress-bar",
    "--location-trusted", "--path-as-is", "-4", "--ipv4", "-6", "--ipv6",
}
# 认得、带一个值、但这边给不出对应行为——**要报出来**：代理、客户端证书
# 这些是真会改变请求的，悄悄丢掉就成了"导进来了、发出去的却是另一条"
_IGNORED_WITH_VALUE = {
    "-o", "--output", "-x", "--proxy", "--cert", "--key", "--cacert",
    "--connect-timeout", "-m", "--max-time", "--retry", "--resolve",
    "--interface", "-c", "--cookie-jar", "-w", "--write-out",
}


def _take_header(raw: str, headers: Dict[str, str], dropped: List[dict]) -> None:
    """`-H 'Name: value'` 收进头表。去掉的那几条要说出来。"""
    if ":" not in raw:
        return
    name, value = raw.split(":", 1)
    name, value = name.strip(), value.strip()
    if not name:
        return
    why = DROP_ON_IMPORT.get(name.lower())
    if why:
        dropped.append({"name": name, "value": value, "why": why})
        return
    headers[name] = value


def _urlencode_piece(raw: str) -> str:
    """`--data-urlencode` 的四种写法，常用的是前两种。

      content            整段编码
      =content           整段编码
      name=content       只编 content
      name@file          从文件读（这边做不到，退化成空值）
    """
    if raw.startswith("="):
        return urllib.parse.quote_plus(raw[1:])
    m = re.match(r"^([^=@]+)=(.*)$", raw, re.S)
    if m:
        return f"{m.group(1)}={urllib.parse.quote_plus(m.group(2))}"
    m = re.match(r"^([^=@]+)@(.*)$", raw, re.S)
    if m:
        return f"{m.group(1)}="
    return urllib.parse.quote_plus(raw)


def _form_field(raw: str, force_text: bool = False) -> dict:
    """`-F 'name=值'` / `-F 'file=@/path/x.png'` 收成字段表的一行。"""
    name, _, value = raw.partition("=")
    row = {"on": True, "name": name.strip(), "value": value, "kind": ""}
    if not force_text and value.startswith("@"):
        path = value[1:].split(";")[0]            # 去掉 ;type=... 这类后缀
        row.update({"kind": "file", "path": path, "value": ""})
    return row


def _append_query(url: str, extra: str) -> str:
    parts = urllib.parse.urlsplit(url)
    query = f"{parts.query}&{extra}" if parts.query else extra
    return urllib.parse.urlunsplit(parts._replace(query=query))


# ------------------------------------------------------------------ 批量导入
#
# 部分内网系统在内置浏览器里走不通登录跳转（SSO 插件、客户端证书、只认某个
# 版本 Chrome），现场的办法是在真实 Chrome 的 F12 Network 里
# 「Copy all listed as cURL」，整段贴进来。那一段是**多条 curl 用分隔符拼起来**：
#
#   bash：`curl … ;\n curl …`        cmd：`curl … &\r\n curl …`
#
# **只切分、只解析，绝不交给 shell 执行**：贴进来的文本里有什么 `$(…)`、
# 反引号都只是字符。切分按引号状态走，引号里的 `;`/`&`/换行一律不算分隔符
# ——JSON body、cookie 里都有分号。

# 一次最多认这么多条：粘贴区放得下的量级，再多是贴错了东西（显式限量）
MAX_COMMANDS = 5000
_CONTINUATION = re.compile(r"[\\^`][ \t]*\r?\n")


def _segments(text: str) -> List[Tuple[str, str]]:
    """按**引号外**的分隔符切成 `[(片段, 片段前面那个分隔符)]`。

    分隔符：换行、`;`、`&`/`&&`、`|`/`||`。续行（行末 `\\`、cmd 的 `^`、
    PowerShell 的反引号）不是分隔符，原样留在片段里交给 `parse` 自己处理。
    cmd 写法里 `^X` 是转义：`^"` 不开关引号，`^&` 不算分隔符。
    """
    cmd = _is_cmd_style(text)
    out: List[Tuple[str, str]] = []
    buf: List[str] = []
    sep = "start"
    quote = ""          # "'" / '"' / "$'"
    i, n = 0, len(text)

    def flush(next_sep: str) -> None:
        nonlocal sep
        out.append(("".join(buf), sep))
        buf.clear()
        sep = next_sep

    while i < n:
        c = text[i]
        if not quote:
            m = _CONTINUATION.match(text, i)
            if m and (c != "^" or cmd):
                buf.append(m.group(0))
                i = m.end()
                continue
            if cmd and c == "^" and i + 1 < n:
                buf.append(text[i:i + 2])
                i += 2
                continue
            if c == "\\" and not cmd and i + 1 < n:
                buf.append(text[i:i + 2])
                i += 2
                continue
            if c == "$" and text.startswith("$'", i):
                quote = "$'"
                buf.append("$'")
                i += 2
                continue
            if c in "'\"":
                quote = c
                buf.append(c)
                i += 1
                continue
            if c in "\r\n":
                flush("newline")
                i += 1
                continue
            if c in ";&|":
                j = i + 1
                while j < n and text[j] == c:
                    j += 1
                flush("op")
                i = j
                continue
            buf.append(c)
            i += 1
            continue
        # 引号里
        if quote == "'":
            if c == "'":
                quote = ""
            buf.append(c)
            i += 1
        elif quote == "$'":
            if c == "\\" and i + 1 < n:
                buf.append(text[i:i + 2])
                i += 2
                continue
            if c == "'":
                quote = ""
            buf.append(c)
            i += 1
        else:  # '"'
            if cmd and c == "^" and i + 1 < n:
                buf.append(text[i:i + 2])
                i += 2
                continue
            if c == "\\" and i + 1 < n and not cmd:
                buf.append(text[i:i + 2])
                i += 2
                continue
            if c == '"':
                quote = ""
            buf.append(c)
            i += 1
    out.append(("".join(buf), sep))
    return out


def _first_word(seg: str) -> str:
    s = re.sub(r"^\s*(?:[$>]\s+)?", "", seg)
    m = re.match(r"\^?[\"']?([A-Za-z0-9_.\-]+)", s)
    return (m.group(1) if m else "").lower()


def split_commands(text: str) -> Tuple[List[str], List[str]]:
    """把一大段文本切成一条条 curl 命令。→ `(命令列表, 提示)`。

    - 新命令从**以 curl 开头的片段**开始；
    - 换行后面不是 curl 的片段（没写续行符的多行写法、`-H …` 单独一行）
      接回上一条——单条 `parse` 本来就容忍这种写法；
    - `;`/`&&`/`|` 后面不是 curl 的（`| jq`、`; echo`）不是请求，跳过并报出来；
    - `#` 开头的行是注释，跳过。
    """
    commands: List[str] = []
    warnings: List[str] = []
    cur: Optional[List[str]] = None
    skipped = 0
    for seg, sep in _segments(text or ""):
        if not seg.strip():
            continue
        word = _first_word(seg)
        if word in ("curl", "curl.exe"):
            if cur is not None:
                commands.append(" ".join(cur))
            cur = [seg]
            continue
        if seg.lstrip().startswith("#"):
            continue
        if sep == "newline" and cur is not None:
            cur.append(seg)
            continue
        skipped += 1
    if cur is not None:
        commands.append(" ".join(cur))
    if skipped:
        warnings.append(f"{skipped} 段不是 curl 命令（例如管道后面的 jq、echo），已跳过")
    if len(commands) > MAX_COMMANDS:
        warnings.append(f"一次最多导入 {MAX_COMMANDS} 条，后面 {len(commands) - MAX_COMMANDS} 条没有导入")
        commands = commands[:MAX_COMMANDS]
    return commands, warnings


def parse_many(text: str) -> dict:
    """解析「Copy all as cURL」那一整段。

    → `{items, errors, warnings, total}`：
      items   每条解析结果（形状同 `parse`），另带 `index`（第几条，从 1 起）
      errors  `[{index, message, snippet}]`——**坏一条不拖垮其余**，但要逐条说出来
    """
    commands, warnings = split_commands(text)
    if not commands:
        raise CurlError("没有找到 curl 命令（每条应以 curl 开头）")
    items: List[dict] = []
    errors: List[dict] = []
    for idx, command in enumerate(commands, start=1):
        try:
            item = parse(command)
        except CurlError as e:
            snippet = re.sub(r"\s+", " ", command.strip())[:120]
            errors.append({"index": idx, "message": str(e), "snippet": snippet})
            continue
        item["index"] = idx
        items.append(item)
    return {"items": items, "errors": errors, "warnings": warnings, "total": len(commands)}


def _multipart(form: List[dict]) -> Tuple[str, str, List[str]]:
    """`-F` 字段拼成 multipart 正文。文件字段只留字段名与文件名——文件内容这边
    读不到（不从用户磁盘按命令里的路径去取），要说出来。"""
    boundary = "----FileCoreImport" + hashlib.sha1(
        repr(form).encode("utf-8")).hexdigest()[:16]
    lines: List[str] = []
    notes: List[str] = []
    for f in form:
        if not f.get("on", True):
            continue
        name = f.get("name") or ""
        lines.append(f"--{boundary}")
        if f.get("kind") == "file":
            fname = os.path.basename(f.get("path") or "") or "file"
            lines.append(f'Content-Disposition: form-data; name="{name}"; filename="{fname}"')
            lines.append("Content-Type: application/octet-stream")
            lines.append("")
            lines.append("")
            notes.append(f"字段 {name} 是上传文件（{f.get('path')}），内容没有导入，"
                         f"生成脚本后要在 JMeter 的「文件上传」里重新指定")
        else:
            lines.append(f'Content-Disposition: form-data; name="{name}"')
            lines.append("")
            lines.append(str(f.get("value") or ""))
    lines.append(f"--{boundary}--")
    lines.append("")
    return "\r\n".join(lines), f"multipart/form-data; boundary={boundary}", notes


def to_record(item: dict, seq: int, ts: float) -> dict:
    """一条解析结果 → `requests` 表那套字段（与录制送上来的同名，见 store._COLUMNS）。

    **resource_type 不能落成 Other**：jmx 默认剔除 Other（见 jmx.DEFAULT_EXCLUDE_TYPES），
    用户亲手贴进来的请求在脚本里一条不剩，界面上只有一句"按类型剔除"。
    浏览器复制出来的带 `sec-fetch-dest`，按它判；判不出来的当 XHR。
    """
    from .saz import _resource_type   # 同一张 sec-fetch-dest 表，不抄第二份

    headers = dict(item.get("headers") or {})
    body = item.get("body") or ""
    notes: List[str] = []
    if item.get("form"):
        body, ctype, notes = _multipart(item["form"])
        if not any(k.lower() == "content-type" for k in headers):
            headers["Content-Type"] = ctype
    url = item.get("url") or ""
    parts = urllib.parse.urlsplit(url)
    rtype = _resource_type(headers, "")
    if rtype == "Other":
        rtype = "XHR"
    note = "cURL 导入只有请求，没有响应"
    if notes:
        note += "；" + "；".join(notes)
    return {
        "request_id": f"curl{seq}",
        "frame_id": None,
        "document_url": next((v for k, v in headers.items() if k.lower() == "referer"), None),
        "resource_type": rtype,
        "is_redirect": 0,
        "method": (item.get("method") or "GET").upper(),
        "url": url,
        "url_host": parts.netloc,
        "url_path": parts.path or "/",
        "url_query": parts.query,
        "request_headers": headers,
        "post_data": body or None,
        "ts_request": ts,
        "wall_time": ts,
        "status": 0,
        "status_text": "",
        "mime_type": "",
        "response_headers": {},
        "remote_port": parts.port or (443 if parts.scheme == "https" else 80),
        "protocol": parts.scheme,
        "from_cache": 0,
        "from_service_worker": 0,
        "ts_response": ts,
        "ts_finished": ts,
        "duration_ms": 0,
        "error_text": None,
        "canceled": 0,
        "body_kind": "none",
        "body_text": None,
        "body_note": note,
    }

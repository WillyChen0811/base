"""解析测试发送产生的 jtl，把每条请求的请求与响应读出来。

只用于**测试发送**：那一趟专门加了 `-Jjmeter.save.saveservice.*` 让 jtl 存成 XML
并带上请求头/请求体/响应头/响应体。压测那一趟的 jtl 是 CSV 且不存正文
（几十万采样存正文能到几个 GB），不走这里。

**中文在响应里常常不是中文。** 后端 JSON 序列化默认会转义成 `\\u6210\\u529f`，
HTML 里可能是 `&#25104;&#21151;`，URL 里是 `%E6%88%90%E5%8A%9F`。所以这里除了原文，
还给出**解码后的文本**（`text_decoded`），让界面能按人看得懂的样子显示，
断言匹配时四种写法一起试（见 `find_in_response`）。
"""

from __future__ import annotations

import html
import re
import urllib.parse
import xml.etree.ElementTree as ET
from typing import Dict, List, Optional

# 成功 这种 JSON/Java 风格的转义
_UNI = re.compile(r"\\u([0-9a-fA-F]{4})")


def decode_escapes(text: str) -> str:
    """把响应里几种常见的转义还原成人看得懂的文本。

    只做**还原**，不改变原文——原文仍然是断言要匹配的对象，还原只为显示。
    """
    if not text:
        return ""
    out = text
    if "\\u" in out:
        out = _UNI.sub(lambda m: chr(int(m.group(1), 16)), out)
    if "&#" in out or "&amp;" in out:
        try:
            out = html.unescape(out)
        except Exception:
            pass
    if "%" in out and re.search(r"%[0-9A-Fa-f]{2}", out):
        try:
            out = urllib.parse.unquote(out)
        except Exception:
            pass
    return out


def encodings_of(needle: str) -> Dict[str, str]:
    """一个中文串在响应里可能长什么样。断言匹配时逐种试。

    键是给用户看的说法，值是实际要搜的串。
    """
    forms = {"原文": needle}
    if any(ord(c) > 127 for c in needle):
        forms["\\u 转义"] = "".join(
            f"\\u{ord(c):04x}" if ord(c) > 127 else c for c in needle)
        forms["HTML 实体"] = "".join(
            f"&#{ord(c)};" if ord(c) > 127 else c for c in needle)
        forms["URL 编码"] = urllib.parse.quote(needle)
    return forms


def find_in_response(body: str, needle: str) -> Optional[dict]:
    """在响应体里找一个文本，四种写法都试。

    返回命中的那种写法与位置；一种都不命中返回 None——**这正是"测试发送"的价值**：
    用户以为响应里有"成功"，实际是 `\\u6210\\u529f`，在 JMeter 里断言"成功"永远失败，
    而翻响应又明明看得见"成功"（因为看的是解码后的）。
    """
    if not body or not needle:
        return None
    for label, form in encodings_of(needle).items():
        idx = body.find(form)
        if idx >= 0:
            return {"form": label, "matched": form, "index": idx,
                    "context": body[max(0, idx - 40): idx + len(form) + 40]}
    return None


def _text(el: Optional[ET.Element]) -> str:
    return (el.text or "") if el is not None else ""


def parse(jtl_path: str, max_body: int = 200000) -> dict:
    """读一份 XML 格式的 jtl，出每个采样的请求与响应。

    JMeter 的 XML jtl 里 `<httpSample>` 可以嵌套（事务控制器的采样把子采样包在
    里面），所以要**递归取所有层**——只取顶层的话，事务控制器一开，看到的全是
    事务本身，一条真实请求都看不见。
    """
    try:
        tree = ET.parse(jtl_path)
    except (OSError, ET.ParseError) as e:
        return {"ok": False, "error": f"读不了结果文件：{e}", "samples": []}

    root = tree.getroot()
    samples: List[dict] = []

    def walk(el: ET.Element, depth: int = 0):
        for child in el:
            if child.tag not in ("httpSample", "sample"):
                continue
            body = _text(child.find("responseData"))[:max_body]
            samples.append({
                "index": len(samples) + 1,
                "depth": depth,
                "label": child.get("lb", ""),
                "status": child.get("rc", ""),
                "status_text": child.get("rm", ""),
                "success": child.get("s", "") == "true",
                "elapsed_ms": int(child.get("t", 0) or 0),
                "bytes": int(child.get("by", 0) or 0),
                "url": _text(child.find("java.net.URL")),
                "request_headers": _text(child.find("requestHeader")),
                "request_body": _text(child.find("queryString")),
                "response_headers": _text(child.find("responseHeader")),
                "response_body": body,
                # 界面按这个显示：响应里是 成功 时，人要看的是"成功"
                "response_decoded": decode_escapes(body),
                # 事务控制器的采样自己不发请求，是子采样的汇总
                "is_transaction": child.find("java.net.URL") is None,
            })
            walk(child, depth + 1)

    walk(root)

    failed = [s for s in samples if not s["success"]]
    return {
        "ok": True,
        "samples": samples,
        "n_samples": len(samples),
        "n_failed": len(failed),
        # 有失败就是脚本没跑通，压测之前必须先解决——这正是测试发送要回答的问题
        "all_passed": not failed,
    }

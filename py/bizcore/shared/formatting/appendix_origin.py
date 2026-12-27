"""报告里的一张附表是从报告读入的原表，还是本程序按数据做出来的。

用户定的：原表的格式不能改；按压测、手工、指标数据做的附表照 ``appendix_spec`` 统一字体
字号。Word 里没有记号能分出这两种，所以拿库里这份报告的记录来对
（依据由 ``PerfAppendixDB.appendix_sources`` 给）：

- 逐行文字和读入的某张原表一样，是原表。测试目标和结果分析检修时可能改过，不算在内；
- 表名、测试目标和列名都与某条需求的记录相符，是本程序做的；
- 其余认不出。认不出的也不改格式，但要告诉用户。

一半以上的行和某张原表一样、又不完全一样的，多半是原表被人改过几格；如果它同时也像本
程序做的，就算认不出。
"""

from __future__ import annotations

import re
from collections import Counter
from typing import Any, Dict, Iterable, List, Optional

from .appendix_spec import W, _text, appendix_titles

ORIGINAL, GENERATED, UNCLEAR = "original", "generated", "unclear"
_NAME = re.compile(r"^(表\s*[\d.]+\s*-\s*\d+)\s*、?\s*(.*)$")


def _norm(text: Any) -> str:
    return re.sub(r"\s+", "", str(text or "")).rstrip("。；;.，,：:")


def table_rows(tbl) -> List[str]:
    return [_norm(_text(tr)) for tr in tbl.findall(W + "tr")]


def layout_rows(layout: Dict[str, Any]) -> List[str]:
    """存下的原表（见 ``appendix_layout``）逐行的文字，和 `table_rows` 同一口径。"""
    return [_norm("".join(text for cell in row["cells"] for text in _stored(cell["content"])))
            for row in layout["table"]["rows"]]


def _stored(blocks) -> Iterable[str]:
    for block in blocks:
        for row in block.get("rows") or []:                 # 内嵌表
            for cell in row["cells"]:
                yield from _stored(cell["content"])
        for run in block.get("runs") or []:
            if "node" in run:
                yield from _node_text(run["node"])
            for part in [run["text"]] if "text" in run else run.get("parts") or []:
                if isinstance(part, str):
                    yield part
                else:
                    yield from _node_text(part)


def _node_text(node) -> Iterable[str]:
    body = node[-1] if len(node) > 2 else None
    if isinstance(body, str):
        if node[0] == "t":
            yield body
    else:
        for child in body or []:
            yield from _node_text(child)


def _content(rows: List[str]) -> Counter:
    """测试目标与结果分析之间的那几行。"""
    end = rows.index("结果分析") if "结果分析" in rows else len(rows)
    return Counter(x for x in rows[1:end] if x and x != "执行情况")


def _is_blank(rows: List[str]) -> bool:
    end = rows.index("结果分析") if "结果分析" in rows else len(rows)
    # 只剩「场景描述」四个字和一行表头
    return not any(rows[end + 1:]) and sum(_content(rows).values()) <= 2 and "场景描述" in rows


def _made_here(tbl, name: str, rows: List[str], made: List[Dict]) -> bool:
    cells = {_norm(_text(tc)) for tc in tbl.iter(W + "tc")}
    first = tbl.find(W + "tr")
    goal = _norm(_text(first.findall(W + "tc")[-1])) if first is not None else ""
    return any(_norm(name) == _norm(x["name"]) and goal in {_norm(g) for g in x["goals"]}
               and all(_norm(h) in cells for h in x["headers"] if _norm(h))
               and (not x.get("blank") or _is_blank(rows)) for x in made if _norm(x["name"]))


def _origin(tbl, name: str, sources: Optional[Dict]) -> str:
    if not sources:
        return UNCLEAR
    rows = table_rows(tbl)
    mine, close = _content(rows), False
    for original in sources["originals"]:
        theirs = _content(original)
        if rows == original or (mine and mine == theirs):
            return ORIGINAL
        same = sum((mine & theirs).values())
        close = close or same * 2 >= max(sum(mine.values()), sum(theirs.values()), 1)
    made = _made_here(tbl, name, rows, sources["made"])
    if close:
        return UNCLEAR if made else ORIGINAL
    return GENERATED if made else UNCLEAR


def appendix_origins(body, sources: Optional[Dict]) -> List[Dict[str, Any]]:
    """正文里每张附表：``{"table", "title", "label", "origin"}``。

    ``sources`` 为 None 就是没有这份报告的记录可对，全部认不出。
    """
    out = []
    for i, (tbl, title) in enumerate(appendix_titles(body), 1):
        m = _NAME.match(_text(title).strip()) if title is not None else None
        out.append({"table": tbl, "title": title, "label": m.group(1) if m else f"第 {i} 张附表",
                    "origin": _origin(tbl, m.group(2) if m else "", sources)})
    return out


def untouched(items: List[Dict], *origins: str) -> set:
    """这几类附表的表题和表格，交给 ``normalize`` 跳过。"""
    return {el for x in items if x["origin"] in origins for el in (x["table"], x["title"]) if el is not None}


def origin_notes(items: List[Dict]) -> List[str]:
    """检修时没动的附表，要告诉用户的话。"""
    originals = [x for x in items if x["origin"] == ORIGINAL]
    unclear = [x["label"] for x in items if x["origin"] == UNCLEAR]
    notes = []
    if originals:
        notes.append(f"{len(originals)} 张附表是从报告读入的原表，格式保持原样")
    if unclear:
        shown = "、".join(unclear[:12]) + ("等" if len(unclear) > 12 else "")
        notes.append(f"{len(unclear)} 张附表在库里对不上记录，看不出是不是原表，没有改字体字号：{shown}。"
                     "需要统一的请在 Word 里改")
    return notes

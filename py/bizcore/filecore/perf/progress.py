"""跑起来之后的实时进度：**盯 jtl，不等 JMeter 打印**。

非 GUI 模式下控制台的进度就只有 Summariser 那几行，默认 30 秒一次，而且**只在
有采样到来、跨过时间边界时才打印**——接口慢、并发低的时候几十秒一个字都没有，
界面上看着像卡死。试跑（单线程跑一遍）更极端：整个过程往往比一个间隔还短，
从头到尾一行进度都没有。

所以进度自己数：JMeter 每跑完一条就往 jtl 里写一行（命令里带了
`-Jjmeter.save.saveservice.autoflush=true`，见 command.py，不攒着）。

**增量读**：记住上次读到哪个字节，只读新增那一段。jtl 跑一小时能到几百 MB，
每次从头读一遍会把界面拖垮，而这个函数是每两秒调一次的。文件被换掉（重跑同名
运行、或者删了重来）时按"变短了"识别，从头再来。

两种格式都要认：压测走 csv（默认），试跑走 xml（那边要存响应体）。
"""

from __future__ import annotations

import os
import threading
from typing import Dict, Optional

# 路径 → 上次读到的位置与累计数。RPC 是线程池分发的，加锁。
_state: Dict[str, dict] = {}
_lock = threading.Lock()

# 一次最多读这么多新内容（16MB）：几百并发时两秒能写出来的量远小于它，
# 真撞上了下次接着读——**宁可进度慢一拍，也不能一次把内存吃光**
_MAX_CHUNK = 16 * 1024 * 1024


def _blank(path: str) -> dict:
    return {"offset": 0, "samples": 0, "failed": 0, "ok_col": None,
            "header_done": False, "path": path}


def _count_csv(st: dict, text: str) -> None:
    """csv：一行一个采样。`success` 那一列的位置**从表头解析**，不写死列号——
    存哪些列是 jmeter.properties 里可配的，写死了遇到改过配置的机器就全统计错。
    """
    for line in text.splitlines():
        if not line.strip():
            continue
        if not st["header_done"]:
            st["header_done"] = True
            cols = [c.strip() for c in line.split(",")]
            if "timeStamp" in cols or "elapsed" in cols:   # 确实是表头
                st["ok_col"] = cols.index("success") if "success" in cols else None
                continue
            # 没有表头（saveservice.print_field_names=false）：按默认列序，
            # success 是第 8 列（timeStamp,elapsed,label,responseCode,
            # responseMessage,threadName,dataType,success,…）
            st["ok_col"] = 7
        st["samples"] += 1
        col = st["ok_col"]
        if col is not None:
            parts = line.split(",")
            if len(parts) > col and parts[col].strip().lower() == "false":
                st["failed"] += 1


def _count_xml(st: dict, text: str) -> None:
    """xml：`<httpSample …>` / `<sample …>` 各算一条，`s="false"` 是失败。

    只数**开标签**，不解析——这是进度不是结果，真正的结果由 jtl.parse 出。
    """
    for tag in ("<httpSample ", "<sample "):
        start = 0
        while True:
            i = text.find(tag, start)
            if i < 0:
                break
            end = text.find(">", i)
            head = text[i:end if end > 0 else i + 400]
            st["samples"] += 1
            if 's="false"' in head:
                st["failed"] += 1
            start = i + len(tag)


def read(jtl_path: str) -> dict:
    """这次运行到目前为止跑了多少条、失败几条。

    文件还没出现（JMeter 刚起、还没写第一条）不算错——返回 0，界面照旧显示
    "正在启动"。**报不出来时一律当 0，不抛**：这是个每两秒调一次的进度查询，
    为它弹一个错误框只会让人以为压测出了问题。
    """
    try:
        size = os.path.getsize(jtl_path)
    except OSError:
        return {"success": True, "exists": False, "samples": 0, "failed": 0}

    with _lock:
        st = _state.get(jtl_path)
        # 变短了 = 换了一份文件（重跑同名运行、或者删了重来），从头数
        if st is None or size < st["offset"]:
            st = _blank(jtl_path)
            _state[jtl_path] = st
        if size > st["offset"]:
            try:
                with open(jtl_path, "r", encoding="utf-8", errors="replace") as f:
                    f.seek(st["offset"])
                    text = f.read(_MAX_CHUNK)
            except OSError:
                text = ""
            if text:
                # **最后一行可能只写了一半**（JMeter 正在写这一条），留到下次读：
                # 半行按整行数会多算一条，而下次补齐了还会再数一次
                cut = text.rfind("\n")
                text = text[:cut + 1] if cut >= 0 else ""
                st["offset"] += len(text.encode("utf-8", "replace"))
                if text.lstrip().startswith("<?xml") or "<httpSample" in text \
                        or "<sample " in text:
                    _count_xml(st, text)
                else:
                    _count_csv(st, text)
        return {"success": True, "exists": True, "samples": st["samples"],
                "failed": st["failed"], "bytes": size}


def forget(jtl_path: Optional[str] = None) -> None:
    """一次运行结束就把它的账清掉（不清的话跑得多了这个 dict 只涨不落）。"""
    with _lock:
        if jtl_path is None:
            _state.clear()
        else:
            _state.pop(jtl_path, None)

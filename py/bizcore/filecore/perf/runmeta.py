"""这一次运行是怎么跑的：多少并发、跑多久。

并发数在运行名里就有（`250609_edit_300vu_01`），**运行时间没地方记**——而跑完
之后要用到它的地方有两处：附表的场景描述（"设置线程数为300、持续时间为200秒"）
与「收进项目目录」时写进归档那份脚本。

**工作区那份 jmx 不能当依据**：它里头的数字是最后一次点「应用到脚本」写进去的，
中间完全可能又跑过别的并发、或者在调试页试跑过一遍（那会把它写成 1 线程）。
拿它去归档，档案里那份脚本写的就不是这次测出来的那组数。

所以起跑那一刻在 runs/ 里留一份 `<运行名>.plan.json`——**目录才是事实**，与
"序号扫目录现算"同规矩，不进库、不跟着同步。

存量运行没有这个文件：并发从运行名解析（一定有），运行时间退回 jtl 的首末采样
跨度，并且**标明是估的**（`estimated`）。不标的话，一个实测 203 秒的值会被当成
"当初设的 200 秒"写进归档脚本，而没有任何迹象说它是算出来的。
"""

from __future__ import annotations

import json
import csv
import math
import os
import time
from typing import Optional

from .layout import ScriptLayout, _RUN_RE

# 与运行名拼在一起：`250609_edit_300vu_01.plan.json`。改脚本名时要跟着改，
# 所以后缀只在这儿定义一处（rename.py 认的就是它）
PLAN_SUFFIX = ".plan.json"

# 没有运行计划快照时，当前 jmx 可能仍是这次运行留下的参数。JMeter 的第一条
# 采样通常比线程组启动晚一点、最后一条也可能提前一点，所以与 jtl 实测跨度只差
# 几秒时，采用脚本里的整档计划时长。差得更多则说明脚本很可能已被后来一次运行
# 改过，仍以 jtl 为准。
JMX_JTL_EARLY_TOLERANCE_S = 10
JMX_JTL_LATE_TOLERANCE_S = 10


def path(layout: ScriptLayout, run_name: str) -> str:
    return os.path.join(layout.runs_dir, f"{run_name}{PLAN_SUFFIX}")


def save(layout: ScriptLayout, run_name: str, vu: int = 0, ramp: int = 0,
         duration_s: int = 0, mode: str = "load") -> dict:
    """记下这次是怎么跑的。**失败不算这次运行失败**——调用方只记警告。"""
    if not run_name:
        return {"ok": False, "error": "没有运行名"}
    data = {
        "run_name": run_name,
        "vu": int(vu or 0),
        "ramp": int(ramp or 0),
        "duration_s": max(0, int(duration_s or 0)),
        "mode": mode or "load",
        "at": time.strftime("%Y-%m-%d %H:%M:%S"),
    }
    try:
        os.makedirs(layout.runs_dir, exist_ok=True)
        with open(path(layout, run_name), "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
    except OSError as e:
        return {"ok": False, "error": str(e)}
    return {"ok": True, **data}


def read(layout: ScriptLayout, run_name: str) -> dict:
    """这次跑了多少并发、多久。

    存量运行（没留下计划文件）也要给得出答案，所以退回两处推：并发看运行名，
    时间看 jtl 首末采样的跨度。推出来的一律带 `estimated=True`。
    """
    if not run_name:
        return {"ok": False, "vu": 0, "duration_s": 0, "estimated": False}

    try:
        with open(path(layout, run_name), encoding="utf-8") as f:
            data = json.load(f)
        if isinstance(data, dict):
            return {
                "ok": True,
                "vu": int(data.get("vu") or 0),
                "ramp": int(data.get("ramp") or 0),
                "duration_s": max(0, int(data.get("duration_s") or 0)),
                "mode": data.get("mode") or "load",
                "at": data.get("at") or "",
                "estimated": False,
            }
    except (OSError, ValueError, TypeError):
        pass

    vu = vu_of(run_name)
    timing = jtl_timing(os.path.join(layout.runs_dir, f"{run_name}.jtl"))
    span = timing.get("span_s") or 0
    last_elapsed = timing.get("last_elapsed_s") or 0
    script_duration = _jmx_duration_seconds(layout.jmx_path)
    duration = span or script_duration
    duration_source = "jtl" if span else ("jmx" if script_duration else "")
    warning = ""
    if span and script_duration:
        delta = span - script_duration
        if -JMX_JTL_EARLY_TOLERANCE_S <= delta <= JMX_JTL_LATE_TOLERANCE_S:
            duration = script_duration
            duration_source = "jmx_verified_by_jtl"
        elif JMX_JTL_LATE_TOLERANCE_S < delta <= 130:
            overlap = jtl_samples_crossing_end(
                os.path.join(layout.runs_dir, f"{run_name}.jtl"), script_duration)
            allowed = allowed_late_samples(vu)
            if overlap.get("verifiable") and overlap.get("count", 0) <= allowed:
                duration = script_duration
                duration_source = "jmx_verified_by_late_samples"
            else:
                count = overlap.get("count", 0)
                detail = (f"计划结束时仍未完成的真实采样 {count} 个，"
                          f"当前并发允许 {allowed} 个") if overlap.get("verifiable") else \
                         "JTL 缺少可识别真实采样的表头，无法核实跨界采样数"
                warning = (
                    f"运行时长无法自动确认：脚本设置 {script_duration} 秒，"
                    f"JTL 采样跨度 {span} 秒，差值 {delta:+d} 秒，{detail}，"
                    f"末条采样耗时 {last_elapsed:g} 秒；当前暂按 JTL 的 {span} 秒生成，"
                    "请核对后再保存。")
        else:
            warning = (
                f"运行时长无法自动确认：脚本设置 {script_duration} 秒，"
                f"JTL 采样跨度 {span} 秒，差值 {delta:+d} 秒，"
                f"末条采样耗时 {last_elapsed:g} 秒；当前暂按 JTL 的 {span} 秒生成，"
                "请核对后再保存。")
    return {"ok": bool(vu or duration), "vu": vu, "ramp": 0,
            "duration_s": duration or 0, "mode": "load", "at": "",
            "estimated": True, "duration_source": duration_source,
            "jmx_duration_s": script_duration, "jtl_span_s": span,
            "last_sample_elapsed_s": last_elapsed,
            "duration_warning": warning}


def allowed_late_samples(vu: int) -> int:
    """计划结束时允许还没跑完的少量请求数。"""
    vu = max(0, int(vu or 0))
    if vu <= 20:
        return 2
    if vu <= 100:
        return int(math.ceil(vu * 0.10))
    return 10 + int(math.ceil((vu - 100) * 0.05))


def jtl_samples_crossing_end(jtl_path: str, duration_s: int) -> dict:
    """数出计划结束点仍未完成的真实请求采样，排除事务控制器汇总行。"""
    result = {"verifiable": False, "count": 0}
    try:
        f = open(jtl_path, newline="", encoding="utf-8", errors="replace")
    except OSError:
        return result
    with f:
        reader = csv.DictReader(f)
        fields = set(reader.fieldnames or [])
        if not {"timeStamp", "elapsed"}.issubset(fields):
            return result
        first_start = None
        cutoff = None
        count = 0
        for row in reader:
            start = _dict_num(row, "timeStamp")
            elapsed = _dict_num(row, "elapsed")
            if not start:
                continue
            if first_start is None:
                first_start = start
                cutoff = first_start + max(0, int(duration_s or 0)) * 1000
            # Transaction Controller 的父采样不是一次真实请求。JMeter 在默认 CSV
            # 的 responseMessage 里明确写着这一句；只按这个标记排除，不猜 label。
            message = str(row.get("responseMessage") or "")
            if message.startswith("Number of samples in transaction"):
                continue
            if start <= cutoff < start + elapsed:
                count += 1
        if first_start is None:
            return result
        result["verifiable"] = True
        result["count"] = count
        return result


def _dict_num(row: dict, key: str) -> int:
    try:
        return int(float(row.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _jmx_duration_seconds(jmx_path: str) -> int:
    """读取当前脚本的计划时长；无调度或值无效时不作为依据。"""
    from . import parameterize
    values = parameterize.read(jmx_path)
    if not values.get("ok") or not values.get("scheduler"):
        return 0
    try:
        return max(0, int(float(values.get("duration_s") or 0)))
    except (TypeError, ValueError):
        return 0


def vu_of(run_name: str) -> int:
    """运行名里的并发数（`250609_edit_300vu_01` → 300）。"""
    m = _RUN_RE.match(str(run_name or ""))
    return int(m.group(3)) if m else 0


def jtl_span_seconds(jtl_path: str) -> int:
    """jtl 里第一条到最后一条采样跨了多少秒。**不整份读**。

    jtl 跑一小时能到几百 MB，为了两个时间戳把它读一遍没道理：头部读一小段拿
    第一条，尾部 seek 过去读一小段拿最后一条。

    只认 csv（压测的默认格式）；试跑走 xml，而试跑既不进附表也不归档。
    """
    return int(jtl_timing(jtl_path).get("span_s") or 0)


def jtl_timing(jtl_path: str) -> dict:
    """返回 JTL 采样跨度及末条采样耗时；只读取 CSV 采样字段。"""
    blank = {"span_s": 0, "last_elapsed_s": 0}
    if not jtl_path or not os.path.isfile(jtl_path):
        return blank
    try:
        size = os.path.getsize(jtl_path)
        with open(jtl_path, "rb") as f:
            head = f.read(min(size, 64 * 1024)).decode("utf-8", "replace")
            if size > 64 * 1024:
                f.seek(size - 64 * 1024)
                tail = f.read().decode("utf-8", "replace")
            else:
                tail = head
    except OSError:
        return blank

    lines = [ln for ln in head.splitlines() if ln.strip()]
    if not lines or lines[0].lstrip().startswith("<"):
        return blank

    ts_col, el_col = 0, 1
    first = lines[0]
    cols = [c.strip() for c in first.split(",")]
    if "timeStamp" in cols:                     # 有表头：列序是可配的，按名字取
        ts_col = cols.index("timeStamp")
        el_col = cols.index("elapsed") if "elapsed" in cols else -1
        lines = lines[1:]
    if not lines:
        return blank

    # 尾部那一段的最后一行可能是半行（正在写），退一行取
    tail_lines = [ln for ln in tail.splitlines() if ln.strip()]
    start = _num(lines[0], ts_col)
    end = 0
    last_elapsed_ms = 0
    for ln in reversed(tail_lines[-2:] or []):
        ts = _num(ln, ts_col)
        if ts:
            last_elapsed_ms = _num(ln, el_col) if el_col >= 0 else 0
            end = ts + last_elapsed_ms
            break
    if not start or end <= start:
        return blank
    return {"span_s": int(round((end - start) / 1000.0)),
            "last_elapsed_s": round(last_elapsed_ms / 1000.0, 3)}


def _num(line: str, col: int) -> int:
    if col < 0:
        return 0
    parts = line.split(",")
    if col >= len(parts):
        return 0
    try:
        return int(float(parts[col].strip()))
    except ValueError:
        return 0


def describe(meta: dict) -> str:
    """一句人话，给界面与归档说明用。"""
    if not meta or not (meta.get("vu") or meta.get("duration_s")):
        return ""
    bits = []
    if meta.get("vu"):
        bits.append(f"{meta['vu']} 个线程")
    if meta.get("duration_s"):
        bits.append(f"持续 {meta['duration_s']} 秒")
    else:
        bits.append("每个线程跑一遍")
    text = "、".join(bits)
    if meta.get("estimated") and meta.get("duration_s"):
        return f"{text}（时长按 jtl 实测跨度推的）"
    return text


def apply_to(jmx_path: str, meta: dict) -> dict:
    """把这次运行的那组数写进指定的 jmx。归档那份用它对齐。

    改的是**拷过去那一份**，工作区里那份一个字节都不动——它还要接着跑别的。
    """
    if not meta or not meta.get("vu"):
        return {"ok": False, "error": "不知道这次跑了多少并发"}
    from . import parameterize
    return parameterize.apply(jmx_path, users=int(meta.get("vu") or 1),
                              ramp=int(meta.get("ramp") or 1),
                              duration_s=int(meta.get("duration_s") or 0))

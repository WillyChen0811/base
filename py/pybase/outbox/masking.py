"""可还原占位：把要发给云端的一段文字里的敏感值换成稳定标签，回复回来在本地还原（xxyi PLAN-outbox-mask.md 第 3、4 节）。

只做通用的区间与标签处理，零第三方依赖、不带任何项目相关的缺省（规则、名单、识别器都由调用方给）：

- :func:`prepare`：名单 + 规则先扫（第一遍），把已覆盖的区间临时换成 :data:`MASK_MARK` 交 ``detect`` 补候选（第二遍），
  合并区间后一次拼成带标签的正文；已知原值复用原标签。
- :func:`verify`：对最终正文复查（名单、规则、已知原值与当次原值），有残留抛 ``MaskError("residual")``。
- :func:`restore`：按给定的标签 → 原值表单次精确替换，未知标签原样保留并计数。

标签形如 ``<OB:人名:9f32ab17c4d2e081>``：类别取 :data:`KINDS`，尾部 ``secrets.token_hex(8)``。
对照表、原值不打印、不写日志，异常只带固定的 ``code``。
"""
from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Callable, Dict, FrozenSet, Iterable, Optional, Tuple

TAG_PREFIX = "<OB:"
TAG_RE = re.compile(r"<OB:([^:<>\s]{1,8}):([0-9a-f]{16})>")
MASK_MARK = "【已遮盖】"
TEXT_MAX = 4096                     # 输入上限（Unicode 码点）
KINDS = ("名单", "编号", "手机", "证件", "邮箱", "IP", "用户名", "人名", "单位", "组合")
ERROR_CODES = ("bad_input", "gate_unavailable", "detector_failed", "residual", "stale", "unavailable")


class MaskError(ValueError):
    """脱敏流程拒绝：``code`` 是 :data:`ERROR_CODES` 之一，不带任何动态信息（不含原文、命中、路径）。"""

    def __init__(self, code: str):
        if code not in ERROR_CODES:
            code = "unavailable"
        super().__init__(code)
        self.code = code


@dataclass(frozen=True)
class Rule:
    """一条程序规则：``pattern`` 正则对原文 finditer，取第 ``group`` 组的区间；给了 ``accept`` 时只收它判真的串。"""
    kind: str
    pattern: str
    group: int = 0
    accept: Optional[Callable[[str], bool]] = field(default=None, compare=False)


@dataclass(frozen=True)
class Entity:
    """识别器（第二遍）给的候选：类别 + 逐字原文。"""
    kind: str
    value: str = field(repr=False)


@dataclass(frozen=True)
class Plan:
    """一次准备的结果。``used``：本次实际用到的去重 (原值, 完整标签)，含复用的；``forbidden``：复查用的原值并集（只在内存）。"""
    masked: str = field(repr=False)
    used: Tuple[Tuple[str, str], ...] = field(repr=False)
    counts: Dict[str, int]
    forbidden: FrozenSet[str] = field(repr=False)


def prepare(text: str, *, names: FrozenSet[str], rules: Tuple[Rule, ...], known: Dict[str, str],
            detect: Callable[[str], Tuple[Entity, ...]]) -> Plan:
    """``known``：同会话已有的 原值 → 完整标签。见 PLAN 第 4 节。"""
    raise NotImplementedError


def verify(masked: str, *, names: FrozenSet[str], rules: Tuple[Rule, ...], forbidden: Iterable[str]) -> None:
    """最终正文复查，有残留抛 ``MaskError("residual")``。见 PLAN 第 4.3 节。"""
    raise NotImplementedError


def restore(reply: str, allowed: Dict[str, str]) -> Tuple[str, int]:
    """``allowed``：标签 → 原值。回 (还原后的文字, 未授权的完整标签出现次数)。见 PLAN 第 5 节第 5 条。"""
    raise NotImplementedError

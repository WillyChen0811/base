"""多组标识串的整串查找替换

文件名、目录名、文档内文字都走这一套，保证"改资料"在哪儿的口径都一样。

两条规则决定了这里不能简单地 `for old, new in pairs: text.replace(old, new)`：

1. **不级联**：一条规则替换出来的新值，不能被后面的规则再改一次
   （V1.0→V2.0 和 V2.0→V3.0 同时存在时，原本的 V1.0 只能变成 V2.0）。
2. **同一位置取最长**：旧值互相包含时（"某某系统" 与 "某某系统V2"），
   按长的那条算，不然短的会先把长的截断。

所以是从左往右扫一遍、命中即跳过整段。
"""

from typing import Dict, List, Optional, Sequence, Tuple

Pair = Tuple[str, str]


def normalize_pairs(pairs) -> List[Pair]:
    """统一成 [(旧, 新)]，丢掉空的和没变化的"""
    result = []
    for pair in pairs or []:
        old, new = (pair["old"], pair["new"]) if isinstance(pair, dict) else pair
        if old and new and old != new:
            result.append((old, new))
    return result


def find_hits(text: str, pairs: Sequence[Pair]) -> List[Tuple[int, int, str, str]]:
    """从左往右找出所有命中，返回 [(起, 止, 新值, 旧值)]"""
    hits = []
    i, n = 0, len(text)
    while i < n:
        best = None
        for old, new in pairs:
            if text.startswith(old, i) and (best is None or len(old) > len(best[0])):
                best = (old, new)
        if best is None:
            i += 1
            continue
        old, new = best
        hits.append((i, i + len(old), new, old))
        i += len(old)
    return hits


def replace_text(
    text: str,
    pairs: Sequence[Pair],
    counts: Optional[Dict[str, int]] = None,
) -> str:
    """替换一段普通文本（文件名、目录名）"""
    hits = find_hits(text, pairs)
    if not hits:
        return text
    out, cursor = [], 0
    for start, end, new, old in hits:
        out.append(text[cursor:start])
        out.append(new)
        cursor = end
        if counts is not None:
            counts[old] = counts.get(old, 0) + 1
    out.append(text[cursor:])
    return "".join(out)


def matched_olds(text: str, olds: Sequence[str]) -> List[str]:
    """text 里出现了 olds 中的哪几个（用于按标识串分组统计命中的文件名）"""
    return [old for old in olds if old and old in text]

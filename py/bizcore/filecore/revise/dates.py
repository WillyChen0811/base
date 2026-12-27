"""日期的各种写法：填一次，文档里所有写法一起换

同一个日期在报告里会以好几种样子出现——封面用大写、表格里用小写、文件名里
可能用横杠。用户只填一次"旧日期 -> 新日期"，这里展开成所有写法的替换组，
**每组各保持各的样式**：

    2026年7月16日          ->  2026年8月20日
    2026年07月16日         ->  2026年08月20日
    二O二六年七月十六日     ->  二O二六年八月二十日
    2026-07-16            ->  2026-08-20

不能把中文写法换成阿拉伯写法——封面用的是大写日期，换成小写就破相了，
所以是按样式配对，不是统一成一种。

**零的坑**：中文年份里的零有一串形近字，匹配旧值时这些都认（〇○◯Ｏo０0）。
**写新值一律用大写字母 O**——321 份存档定稿报告里 315 份用的就是它，正字 〇
只有 2 份。不跟着多数走的话，用户只是想把日期从 7 月改到 9 月，封面上那个字
却被换了一种写法。
"""

import re
from datetime import date
from typing import Callable, List, Optional, Tuple

# **写新值一律用大写字母 O**：321 份存档定稿报告实测，315 份用的是字母 O，
# 只有 2 份用汉字正字 〇（另有 4 份两种混用）。改资料改的是一个日期值，不该
# 顺手把全公司通行的字形换掉，所以跟着多数走。
ZERO = "O"
ZERO_LOOKALIKES = ZERO + "〇○◯Ｏo０0"  # 匹配旧值时形近字都认

_CN_DIGITS = ZERO + "一二三四五六七八九"
_CN_DIGIT_VALUE = {ch: i for i, ch in enumerate(_CN_DIGITS)}
for _ch in ZERO_LOOKALIKES:
    _CN_DIGIT_VALUE[_ch] = 0


def _cn_year(year: int) -> str:
    """年份逐字读：2026 -> 二O二六"""
    return "".join(_CN_DIGITS[int(d)] for d in str(year))


def _cn_number(value: int) -> str:
    """月/日：7->七, 10->十, 16->十六, 20->二十, 31->三十一"""
    if value < 10:
        return _CN_DIGITS[value]
    if value == 10:
        return "十"
    if value < 20:
        return "十" + _CN_DIGITS[value - 10]
    tens, ones = divmod(value, 10)
    return _CN_DIGITS[tens] + "十" + (_CN_DIGITS[ones] if ones else "")


def _parse_cn_number(text: str) -> Optional[int]:
    """反着读：十六 -> 16, 二十 -> 20, 七 -> 7"""
    if not text:
        return None
    if text == "十":
        return 10
    if text.startswith("十"):
        return 10 + _CN_DIGIT_VALUE.get(text[1:], 0) if text[1:] else 10
    if "十" in text:
        tens, _, ones = text.partition("十")
        tens_value = _CN_DIGIT_VALUE.get(tens, -1)
        if tens_value < 0:
            return None
        return tens_value * 10 + (_CN_DIGIT_VALUE.get(ones, 0) if ones else 0)
    value = _CN_DIGIT_VALUE.get(text, -1)
    return value if value > 0 else None


# 读旧值：年月日、横杠、斜杠、点，补零与否都认
_ARABIC_RE = re.compile(
    r"^\s*(\d{4})\s*[年\-/.]\s*(\d{1,2})\s*[月\-/.]\s*(\d{1,2})\s*[日号]?\s*$"
)
_CHINESE_RE = re.compile(
    rf"^\s*([{_CN_DIGITS}{ZERO_LOOKALIKES}]{{4}})\s*年\s*"
    rf"([{_CN_DIGITS}十]{{1,3}})\s*月\s*([{_CN_DIGITS}十]{{1,3}})\s*[日号]?\s*$"
)

# 一条龙覆盖的写法。列表顺序即配对顺序：旧日期按某个样式写出来，
# 新日期就按同一个样式写回去。
_STYLES: List[Callable[[date], str]] = [
    lambda d: f"{d.year}年{d.month}月{d.day}日",
    lambda d: f"{d.year}年{d.month:02d}月{d.day:02d}日",
    lambda d: f"{d.year}-{d.month:02d}-{d.day:02d}",
    lambda d: f"{d.year}-{d.month}-{d.day}",
    lambda d: f"{d.year}/{d.month:02d}/{d.day:02d}",
    lambda d: f"{d.year}/{d.month}/{d.day}",
    lambda d: f"{d.year}.{d.month}.{d.day}",
    lambda d: f"{d.year}.{d.month:02d}.{d.day:02d}",
    # 不收 20260716 这种纯八位数字：报告里没这么写过，而它能撞上任何八位数,
    # 编号、序列号都可能被误伤
]


def parse_date(text: str) -> Optional[date]:
    """把日期文字读成 date；读不出来返回 None"""
    if not text:
        return None
    text = text.strip()

    match = _ARABIC_RE.match(text)
    if match:
        try:
            return date(*(int(g) for g in match.groups()))
        except ValueError:
            return None

    match = _CHINESE_RE.match(text)
    if not match:
        return None
    year_text, month_text, day_text = match.groups()
    digits = [_CN_DIGIT_VALUE.get(ch, -1) for ch in year_text]
    if any(d < 0 for d in digits):
        return None
    month, day = _parse_cn_number(month_text), _parse_cn_number(day_text)
    if not month or not day:
        return None
    try:
        return date(int("".join(str(d) for d in digits)), month, day)
    except ValueError:
        return None


def chinese(value: date) -> str:
    """中文写法（零用字母 O，跟存档定稿一致）：2026-08-20 -> 二O二六年八月二十日"""
    return f"{_cn_year(value.year)}年{_cn_number(value.month)}月{_cn_number(value.day)}日"


def date_pairs(old_text: str, new_text: str) -> Optional[List[Tuple[str, str]]]:
    """把"旧日期 -> 新日期"展开成所有写法的替换组

    Returns:
        [(旧写法, 同样式的新写法)…]；任一边读不出日期时返回 None，
        由调用方退回按普通文本整串替换。
    """
    old_date, new_date = parse_date(old_text), parse_date(new_text)
    if not old_date or not new_date:
        return None

    pairs: List[Tuple[str, str]] = []
    seen = set()

    def add(old: str, new: str):
        # 同一个旧写法只留第一条：补零与不补零在 11 月 16 日这种日期上会撞
        if old and old not in seen:
            seen.add(old)
            pairs.append((old, new))

    for style in _STYLES:
        add(style(old_date), style(new_date))

    # 中文写法：零的形近字都认，新值统一写字母 O
    new_chinese = chinese(new_date)
    old_chinese = chinese(old_date)
    for lookalike in ZERO_LOOKALIKES:
        add(old_chinese.replace(ZERO, lookalike), new_chinese)

    # 用户原样填的那串（上面的样式没覆盖到时兜底）
    add(old_text.strip(), _STYLES[0](new_date))

    return pairs

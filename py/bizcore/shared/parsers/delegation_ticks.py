"""读委托单里的勾选：软件类型 + 检测类型 + 测试范围（软件质量要求）

导出打勾在各项目的 `shared/fillers/delegation_checkboxes.py`，这里是反方向：客户勾好、
填好的委托单读回来。客户怎么勾不由我们定，见过与可能见到的写法都认：

- Wingdings / Wingdings 2 符号（`w:sym`，或字体设成 Wingdings 的普通字符）；
- 字面 `☑ ☒ ✓ √ ■`，替换掉框（`√功能性`）或补在框旁边（`□√功能性`）；
- Word 内容控件复选框（以 `w14:checked` 为准）与旧式窗体复选框。

**只认"记号 + 选项名"相邻**，选项名前面没有记号的一律不算（注释、正文里提到
这个词不是勾选）。圈出来、涂底色、手写扫描件读不出来——读不出就是没有，不猜。
"""
import re
from typing import Dict, List, NamedTuple, Optional

from bizcore.shared.fillers.delegation_options import (
    嵌入式, 非嵌入式, 嵌入式子项, 非嵌入式子项, 检测类型选项, 质量特性选项)

W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
W14 = '{http://schemas.microsoft.com/office/word/2010/wordml}'

# 摊平后的两种记号；换行单独留着，选项名不会跨段
BOX, TICK = '\x00', '\x01'

_LITERAL = {**dict.fromkeys('□☐▢', BOX), **dict.fromkeys('☑☒✓✔√■✗✘', TICK)}
# 字体 -> 字符码（低 8 位）-> 记号。0xF0xx 是符号字体在私有区的同一个字符
_SYMBOLS = {
    'wingdings 2': {**dict.fromkeys((0xA3, 0x2A, 0x30), BOX),
                    **dict.fromkeys((0x4F, 0x50, 0x51, 0x52, 0x53, 0x54), TICK)},
    'wingdings': {**dict.fromkeys((0x6F, 0x70, 0x71, 0x72, 0xA8), BOX),
                  **dict.fromkeys((0x6E, 0xFB, 0xFC, 0xFD, 0xFE), TICK)},
}
_BLANKS = ' \t\u3000\xa0'
_FALSE = {'0', 'false', 'off'}


class Ticks(NamedTuple):
    """一份委托单里的勾选。空列表 = 没勾（或没有这一格）"""
    software_types: List[str]    # 库里的写法：非嵌入式软件（应用软件）
    software_top_only: str       # 只勾了大类、没勾到下一级时的大类名
    detection_types: List[str]   # 软件产品鉴定测试 / 「其他」后面填的字
    scope: List[str]             # 功能性、性能效率…… 按模版顺序


def _symbol(font: str, code: int) -> Optional[str]:
    if code >= 0xF000:
        code -= 0xF000
    return _SYMBOLS.get((font or '').strip().lower(), {}).get(code)


def _on(el) -> bool:
    """开关型元素：不写 val 就是开"""
    if el is None:
        return False
    value = el.get(f'{W}val', el.get(f'{W14}val'))
    return value is None or value.lower() not in _FALSE


def _walk(el, font: str, out: List[str]) -> None:
    tag = el.tag
    if tag in (f'{W}del', f'{W}moveFrom'):       # 修订里删掉的不算
        return
    if tag == f'{W}sdt':
        box = el.find(f'{W}sdtPr/{W14}checkbox')
        if box is not None:
            out.append(TICK if _on_or_missing(box) else BOX)
            return
    elif tag == f'{W}r':
        fonts = el.find(f'{W}rPr/{W}rFonts')
        font = '' if fonts is None else (
            fonts.get(f'{W}ascii') or fonts.get(f'{W}hAnsi') or '')
    elif tag == f'{W}t':
        for ch in el.text or '':
            out.append(_symbol(font, ord(ch)) or _LITERAL.get(ch, ch))
        return
    elif tag == f'{W}sym':
        try:
            code = int(el.get(f'{W}char') or '', 16)
        except ValueError:
            return
        # 认不出的符号留个占位，别让它前面的框和后面的字误接上
        out.append(_symbol(el.get(f'{W}font'), code) or '\x02')
        return
    elif tag == f'{W}checkBox':
        state = el.find(f'{W}checked')
        out.append(TICK if _on(state if state is not None
                               else el.find(f'{W}default')) else BOX)
        return
    elif tag in (f'{W}tab', f'{W}br'):
        out.append(' ' if tag == f'{W}tab' else '\n')
        return
    for child in el:
        _walk(child, font, out)
    if tag == f'{W}p':
        out.append('\n')


def _on_or_missing(box) -> bool:
    """内容控件复选框：没有 w14:checked 就是没勾"""
    return _on(box.find(f'{W14}checked'))


def cell_stream(cell) -> str:
    """一格按文档顺序摊平：文字 + 记号"""
    out: List[str] = []
    _walk(cell, '', out)
    return ''.join(out)


def _state(stream: str, option: str) -> Optional[bool]:
    """选项勾没勾；这一格里没有"记号 + 选项名"返回 None"""
    found = None
    for m in re.finditer(re.escape(option), stream):
        j = m.start()
        while j and stream[j - 1] in _BLANKS + BOX + TICK:
            j -= 1
        marks = stream[j:m.start()]
        if BOX not in marks and TICK not in marks:
            continue
        # 紧挨选项名的是空框，框前面的勾就是上一项补在后面的（`□功能性√ □兼容性`）；
        # 只有行首的 `√□功能性` 前面没有上一项，才算自己的
        if marks.rstrip(_BLANKS).endswith(BOX) and j and stream[j - 1] != '\n':
            marks = BOX
        # `□功能性√ □兼容性`：勾补在选项名后面。后面紧跟着别的选项名的
        # （`□功能性 √兼容性`）是下一项的勾
        after = re.match(rf'[{_BLANKS}]*{TICK}[{_BLANKS}]*(?=[{BOX}{TICK}\n]|$)',
                         stream[m.end():])
        if TICK in marks or after:
            return True
        found = False
    return found


def _ticked(stream: str, options) -> List[str]:
    return [o for o in options if _state(stream, o)]


def _other_text(stream: str) -> str:
    """「其他____」勾上时后面填的字；没勾或没填返回空串"""
    for label in ('其他', '其它'):
        if _state(stream, label):
            m = re.search(rf'{label}([^{BOX}{TICK}\n]*)', stream)
            return re.sub(r'[_＿：:\s]', '', m.group(1)) if m else ''
    return ''


def _rows(table) -> List[List[str]]:
    """表的每行每格；格子可能包在内容控件里，所以按后代找、排除嵌套表"""
    rows = []
    for tr in table.iter(f'{W}tr'):
        if next(tr.iterancestors(f'{W}tbl')) is not table:
            continue
        rows.append([cell_stream(tc) for tc in tr.iter(f'{W}tc')
                     if next(tc.iterancestors(f'{W}tr')) is tr])
    return rows


def _plain(stream: str) -> str:
    return re.sub(rf'[\s{BOX}{TICK}]', '', stream)


def _software(rows: List[List[str]]):
    """大类、子项各占一格，细项在子项右边那格

    只勾细项（`通用应用软件`）没勾上级的，按上级算——细项只属于那一个上级。
    """
    tops, picked = [], []
    for cells in rows:
        for i, stream in enumerate(cells):
            name = _plain(stream)
            right = cells[i + 1] if i + 1 < len(cells) else ''
            if name in (嵌入式, 非嵌入式):
                if _state(stream, name):
                    tops.append(name)
                if name == 嵌入式:
                    picked += [f'{嵌入式}（{o}）' for o in _ticked(right, 嵌入式子项)]
            elif name in 非嵌入式子项:
                if _state(stream, name) or TICK in right:
                    picked.append(f'{非嵌入式}（{name}）')
    bare = [t for t in tops if not any(p.startswith(f'{t}（') for p in picked)]
    return picked, (bare[0] if bare else '')


def read_ticks(doc) -> Ticks:
    """读一份打开的委托单（python-docx Document）"""
    software: List[str] = []
    top_only = ''
    detection: List[str] = []
    scope: List[str] = []
    for table in doc.element.body.iter(f'{W}tbl'):
        rows = _rows(table)
        picked, bare = _software(rows)
        software += [p for p in picked if p not in software]
        top_only = top_only or bare
        for cells in rows:
            for label, stream in zip(cells, cells[1:]):
                name = _plain(label)
                if name == '检测类型':
                    hits = _ticked(stream, 检测类型选项)
                    other = _other_text(stream)
                    # 写法跟界面上那几个备选一致
                    hits = [f'软件产品{h}' for h in hits] + ([other] if other else [])
                    detection += [h for h in hits if h not in detection]
                elif name == '测试范围':
                    scope += [o for o in _ticked(stream, 质量特性选项)
                              if o not in scope]
    return Ticks(software, top_only, detection,
                 [o for o in 质量特性选项 if o in scope])


def as_fields(ticks: Ticks) -> Dict[str, Dict]:
    """勾选转成 parse_delegation 的字段形状；勾了多项时第一项当值，其余进 others"""
    out = {}
    for field, values in (('检测类型', ticks.detection_types),
                          ('软件类型', ticks.software_types)):
        if values:
            label = f'{field}（勾选）'
            out[field] = {'value': values[0], 'label': label,
                          'others': [{'value': v, 'label': label} for v in values[1:]]}
    return out

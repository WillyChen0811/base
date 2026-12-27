"""勾选框打勾（结构层面，不是字符串替换）

同一份委托单里勾选框就有三种写法：

- 字面 ``□`` 和选项名在同一个 run 里（``□评估测试    □确认测试``）；
- 字面 ``□`` 单独一个 run，选项名在下一个 run；
- Wingdings 2 的 ``w:sym`` 符号框，单独一个 run。

关键字替换是整份文档的原始 XML 字符串替换，跨 run 匹配不到，所以打勾走结构：
把段落按文档顺序摊平成字符流，找到选项名，回头看它前面紧挨着的是不是框，
是就把那个框换成勾。

**勾用模版自己的符号框**（Wingdings 2 ``w:sym``，字符码 0052 = 带勾的框），
不写字面 ``☑``：委托单里「送测单位取回」那种勾就是这个符号，客户盖章的材料
要和模版长得一样。已经勾上的框（符号 0052/F052 或字面 ☑）不再动，重复跑幂等。

只认"框 + 选项名"这一种相邻关系：选项名前面不是框就不动（正文里提到这个
词不该被勾上），打不上勾的选项由调用方记日志。
"""
import copy
import logging
import re
from typing import Dict, Iterable, List, Tuple

logger = logging.getLogger(__name__)

W = '{http://schemas.openxmlformats.org/wordprocessingml/2006/main}'
XML_SPACE = '{http://www.w3.org/XML/1998/namespace}space'

# 勾：Wingdings 2 的 0x52（boxcheck，带勾的框）
TICK_FONT = 'Wingdings 2'
TICK_CHAR = '0052'

# 摊平字符流里的占位符（都不是正文会出现的字符）
_SYM_BOX = '\x00'          # 未勾的符号框
_SYM_TICK = '\x01'         # 已勾的符号框
_SYM_OTHER = '\x02'        # 其它符号（不是框，不能当框处理）

_BOX_CHARS = frozenset('□☐▢')        # 字面空框
_TICKED_CHARS = frozenset('☑☒')      # 字面已勾
_UNTICKED_SYM = frozenset({'00A3', 'F0A3'})   # Wingdings 2 空框
_TICKED_SYM = frozenset({'0052', 'F052'})     # Wingdings 2 带勾的框
_BLANKS = ' \t　'
_CONTENT_TAGS = (f'{W}t', f'{W}tab', f'{W}br', f'{W}sym',
                 f'{W}drawing', f'{W}pict')


def cell_text(cell) -> str:
    """格子里的全部文字"""
    return ''.join(t.text or '' for t in cell.iter(f'{W}t'))


def cell_after_label(tbl, label: str):
    """找到整格写着 label 的标签格，返回它右边那一格（表单的"标签|值"结构）"""
    for tr in tbl.findall(f'{W}tr'):
        cells = tr.findall(f'{W}tc')
        for i, tc in enumerate(cells):
            if cell_text(tc).strip() == label and i + 1 < len(cells):
                return cells[i + 1]
    return None


def cell_with_text(tbl, text: str):
    """找到整格只写着 text 的那一格（框不算字），没有返回 None"""
    for tr in tbl.findall(f'{W}tr'):
        for tc in tr.findall(f'{W}tc'):
            if cell_text(tc).strip() == text:
                return tc
    return None


def _sym_placeholder(sym) -> str:
    """符号框在字符流里算哪种框"""
    font = (sym.get(f'{W}font') or '').lower()
    char = (sym.get(f'{W}char') or '').upper()
    if 'wingdings' in font:
        if char in _TICKED_SYM:
            return _SYM_TICK
        if char in _UNTICKED_SYM:
            return _SYM_BOX
    return _SYM_OTHER


def _atoms(p) -> List[Tuple[str, object]]:
    """段落里按文档顺序的原子：('t', w:t 元素) / ('sym', w:sym 元素)"""
    atoms = []
    for run in p.iter(f'{W}r'):
        for child in run:
            if child.tag == f'{W}t':
                atoms.append(('t', child))
            elif child.tag == f'{W}sym':
                atoms.append(('sym', child))
    return atoms


def _flatten(p):
    """段落摊平成字符流；owner[i] = (原子下标, 原子内第几个字符)"""
    atoms = _atoms(p)
    chars, owner = [], []
    for ai, (kind, el) in enumerate(atoms):
        text = (el.text or '') if kind == 't' else _sym_placeholder(el)
        for off, ch in enumerate(text):
            chars.append(ch)
            owner.append((ai, off))
    return atoms, ''.join(chars), owner


def _has_content(run) -> bool:
    return any(child.tag in _CONTENT_TAGS for child in run)


def _new_run_like(parent, src_run):
    """照着 src_run 的格式造一个空 run"""
    run = parent.makeelement(f'{W}r', {})
    if src_run is not None:
        rpr = src_run.find(f'{W}rPr')
        if rpr is not None:
            run.append(copy.deepcopy(rpr))
    return run


def _tick_run(parent, src_run):
    """一个只装勾选符号框的 run，格式沿用 src_run"""
    run = _new_run_like(parent, src_run)
    sym = run.makeelement(f'{W}sym', {f'{W}font': TICK_FONT,
                                      f'{W}char': TICK_CHAR})
    run.append(sym)
    return run


def _split_run_after(run, child):
    """把 run 里 child 之后的内容拆到一个新 run，插到 run 后面"""
    parent = run.getparent()
    tail = _new_run_like(parent, run)
    passed = False
    for ch in list(run):
        if ch is child:
            passed = True
            continue
        if passed and ch.tag != f'{W}rPr':
            run.remove(ch)
            tail.append(ch)
    parent.insert(parent.index(run) + 1, tail)
    return tail


def _literal_box_to_tick(t_el, off: int) -> None:
    """把 w:t 里第 off 个字符（字面空框）换成符号勾：拆 run 保证顺序不乱"""
    run = t_el.getparent()
    parent = run.getparent()
    text = t_el.text or ''
    before, after = text[:off], text[off + 1:]
    tail = _split_run_after(run, t_el)
    if after:
        # 框后面那段字要排在 run 里原有内容之前,不能丢
        rest = tail.makeelement(f'{W}t', {})
        rest.text = after
        if after[0] == ' ' or after[-1] == ' ':
            rest.set(XML_SPACE, 'preserve')
        tail.insert(1 if tail.find(f'{W}rPr') is not None else 0, rest)
    if before:
        t_el.text = before
        if before[0] == ' ' or before[-1] == ' ':
            t_el.set(XML_SPACE, 'preserve')
    else:
        # 框前面没字了：这个 w:t 得整个拿掉。留着空 w:t 的话,下面"这个 run
        # 还有没有内容"永远判成有,就会在勾前面剩一个空 run
        run.remove(t_el)
    parent.insert(parent.index(run) + 1, _tick_run(parent, run))
    if not before and not _has_content(run):
        parent.remove(run)
    if not _has_content(tail):
        parent.remove(tail)


def _tick_box_before(atoms, stream: str, owner, idx: int) -> bool:
    """把 stream[idx] 前面紧挨着的那个框打上勾；前面不是框返回 False"""
    j = idx - 1
    while j >= 0 and stream[j] in _BLANKS:
        j -= 1
    if j < 0:
        return False
    ai, off = owner[j]
    kind, el = atoms[ai]
    ch = stream[j]
    if ch == _SYM_TICK or ch in _TICKED_CHARS:
        return True                       # 已经勾上了，幂等
    if kind == 'sym':
        if ch != _SYM_BOX:
            return False                  # 别的符号，不当框
        el.set(f'{W}font', TICK_FONT)
        el.set(f'{W}char', TICK_CHAR)
        return True
    if ch not in _BOX_CHARS:
        return False
    _literal_box_to_tick(el, off)
    return True


def tick_options(cell, options: Iterable[str]) -> List[str]:
    """把 cell 里这些选项前面的框打上勾，返回真的打上了勾的选项名

    已经勾上的算打上（幂等）；选项名前面不是框的不动。
    """
    ticked: List[str] = []
    paragraphs = cell.findall(f'{W}p')
    for option in options:
        done = False
        for p in paragraphs:
            atoms, stream, owner = _flatten(p)
            idx = stream.find(option)
            if idx < 0:
                continue
            if _tick_box_before(atoms, stream, owner, idx):
                done = True
                break
        if done:
            ticked.append(option)
        else:
            logger.warning("勾选框未找到或前面不是框，未打勾: %s", option)
    return ticked


def _replace_span(atoms, owner, start: int, end: int, text: str) -> None:
    """把摊平后 [start, end) 这段字符换成 text（可跨多个 w:t）"""
    by_atom: Dict[int, List[int]] = {}
    for i in range(start, end):
        ai, off = owner[i]
        by_atom.setdefault(ai, []).append(off)
    first = True
    for ai in sorted(by_atom):
        kind, el = atoms[ai]
        if kind != 't':
            continue
        offs = by_atom[ai]
        lo, hi = min(offs), max(offs) + 1
        original = el.text or ''
        piece = text if first else ''
        el.text = original[:lo] + piece + original[hi:]
        if piece and (piece[0] == ' ' or piece[-1] == ' '):
            el.set(XML_SPACE, 'preserve')
        first = False


def fill_blank(cell, label: str, value: str) -> bool:
    """把选项名后面那段下划线空白（``其他________``）换成 value"""
    if not value:
        return False
    for p in cell.findall(f'{W}p'):
        atoms, stream, owner = _flatten(p)
        m = re.search(re.escape(label) + r'(_{2,})', stream)
        if not m:
            continue
        _replace_span(atoms, owner, m.start(1), m.end(1), value)
        return True
    logger.warning("未找到 %s 后面的下划线空白，未填写: %s", label, value)
    return False

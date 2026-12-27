"""批量报告格式体检:按报告结构分区采集 → 按位置统计 → 得出"规矩是什么"。

这是**定规则用的工具**,不是日常操作:拿一批历史报告数出每个位置的多数派,
多数派就是这个位置的规矩(与企业库体检同一条口径——判断依据只有票数)。
产出喂给 rule_store(规则库),不直接改文档。

## 分区(zone)

报告不是一锅表格,各章各有各的规矩,所以先按结构切开(口径由用户定):

  封面页/声明页/目录页  只看字体。封面有纸质版(留章位)与电子版(直接盖章)
                        两版、位置本就不同;声明页有改版(多一行作废声明)与
                        2025-08 地址搬迁前后之分。**这三区只统计字体**,
                        对齐字号在整区里混排,统计出来是噪音。
  一章 测试结论          按段落角色分(委托段/依据段/综上所述/落款…)。
                        **不能整区统计**:章标题小初、正文小四、落款四号,
                        混在一起什么规矩也出不来。
  二章 基本信息          表格,逐格
  三章 测试依据/测试环境   两张表分开
  四章 各特性            **只取主表**,性能/功能的附表、信息安全性的漏洞表排除。
                        每个特性各统计各的——不预设"特性表就该长一样",
                        实测它们确实不一样。

## 位置(position)

`(分区, 行类型/段落角色, 网格列)`。两个坑:

- **列号必须用网格列,不能用 `<w:tc>` 序号**:横向合并让一行的格数少于网格
  列数,同一个视觉列在不同行里的 tc 序号完全不同。实测基本信息表网格 10 列,
  值列在不同行分别是第 2/3/4 格,按 tc 序号统计会把同一列拆成三份分别投票
  (全样本错位 2784 次)。与质量特性表"表头有合并数据行没有、整体错一位"同坑。
- **一格多段要合成一条**:封底地址块一个格里 4 段、每段对齐不同是正常写法,
  按段计票会让同一位置在一份报告里冒出多个取值,误判成"报告内不一致"。

## 票数

**报告票**(一份报告一票)定规矩——不然一份 90 行的报告能盖过十份小的;
格子票反映文档里实际有多少处。一份报告在同一位置有多个取值时,那一票记
「本报告内不一致」:它本身就是质量问题,不能悄悄倒向多数派。
"""

import re
from collections import Counter, defaultdict
from typing import Any, Dict, List, Optional

from docx import Document
from docx.oxml.ns import qn
from docx.table import Table
from docx.text.paragraph import Paragraph

from .probe import FormatProbe, text_of

ALIGN_LABELS = {'center': '居中', 'both': '两端对齐', 'left': '左对齐',
                'right': '右对齐', 'distribute': '分散对齐', None: '未设置'}

SZ_NAMES = {'18': '小五', '21': '五号', '24': '小四', '28': '四号',
            '30': '小三', '32': '三号', '36': '二号', '44': '小初'}

# 四章认主表用的表头签名；其余(性能/功能的附表、漏洞表…)一律排除
MAIN_TABLE_HEADS = {
    ('序号', '测试项目', '测试说明', '测试结果'),
    ('序号', '审阅项目', '审阅内容', '审阅结果'),
}

CHAR_NAMES = ['用户文档集', '功能性', '技术指标', '性能效率', '性能',
              '兼容性', '易用性', '可靠性', '信息安全性', '维护性', '可移植性']

WHOLE_ZONES = ('封面页', '声明页', '目录页')

ZONE_ORDER = ['封面页', '声明页', '目录页', '一章-测试结论', '二章-基本信息',
              '三章-测试依据', '三章-测试环境']
ROLE_ORDER = ['章标题', '委托段', '依据段', '过渡段', '特性小标题', '特性说明段',
              '特性结论段', '综上所述段', '详细数据段', '落款单位', '落款日期', '其他']


def sz_label(sz: Optional[str]) -> str:
    if not sz:
        return '未设置'
    if str(sz) in SZ_NAMES:
        return SZ_NAMES[str(sz)]
    try:
        return f"{int(sz) / 2:g}pt"
    except (TypeError, ValueError):
        return str(sz)


def _blocks(doc):
    for child in doc.element.body.iterchildren():
        if child.tag == qn('w:p'):
            yield Paragraph(child, doc)
        elif child.tag == qn('w:tbl'):
            yield Table(child, doc)


def _indent(p_el) -> str:
    ppr = p_el.find(qn('w:pPr'))
    ind = ppr.find(qn('w:ind')) if ppr is not None else None
    if ind is None:
        return '无'
    for attr, fmt in (('firstLineChars', '首行{:g}字'),
                      ('firstLine', '首行{:g}磅'),
                      ('leftChars', '左缩{:g}字'),
                      ('left', '左缩{:g}磅')):
        v = ind.get(qn('w:' + attr))
        if v:
            div = 100 if 'Chars' in attr else 20
            try:
                return fmt.format(int(v) / div)
            except ValueError:
                return str(v)
    return '无'


def grid_positions(tcs) -> List[tuple]:
    """每个 <w:tc> 的 (起始网格列, 跨列数) —— 见模块 docstring 的坑"""
    out, g = [], 0
    for tc in tcs:
        tcpr = tc.find(qn('w:tcPr'))
        gs = tcpr.find(qn('w:gridSpan')) if tcpr is not None else None
        n = int(gs.get(qn('w:val'))) if gs is not None else 1
        out.append((g, n))
        g += n
    return out


# 一章的段落角色。认不出的归"其他"，票数不够会被丢。
#
# 落款日期里"零"的写法五花八门:实测大量报告写的是 `二O二五年`——**拉丁字母 O**,
# 不是汉字〇。这串形近字与 filecore/revise/dates.ZERO_LOOKALIKES 是同一串,
# 那边改资料时也得逐个认(两处口径必须一致,否则一边认得出一边认不出)。
_ZERO_LOOKALIKES = '〇○◯ＯOo０0'
_CN_DATE = rf'[{_ZERO_LOOKALIKES}零一二三四五六七八九十百廿卅1-9]'
_ROLE_RULES = [
    ('委托段', lambda t: '的委托' in t and t.startswith(('受', '受托'))),
    ('依据段', lambda t: '依据' in t and ('测试内容' in t or '进行测试' in t)),
    ('过渡段', lambda t: t.startswith('在系统约束条件下')),
    # 特性小标题有两种写法：带「产品质量-」前缀的，和只写特性名的
    ('特性小标题', lambda t: bool(re.match(r'^产品质量[-—]', t))
                            or (len(t) <= 8 and t in CHAR_NAMES)),
    # 「综上所述」不一定在段首：常见「该系统共测试82项，通过51项，…，综上所述，…」
    ('综上所述段', lambda t: '综上所述' in t),
    ('详细数据段', lambda t: t.startswith('详细数据')),
    ('落款单位', lambda t: t.endswith(('有限公司', '有限责任公司')) and len(t) <= 24),
    # 落款日期：中文数字年月日，允许各种零的写法。**正则不能写窄**——
    # 早先只认「二〇…」开头，246 份里只认出 7 份，整个角色等于没统计到。
    ('落款日期', lambda t: bool(re.fullmatch(
        rf'{_CN_DATE}{{2,4}}\s*年\s*{_CN_DATE}{{1,3}}\s*月\s*{_CN_DATE}{{1,3}}\s*日', t))),
    # 各特性的结论描述：「可用性：…」「a、保密性：…」「经审阅，该软件…」
    ('特性结论段', lambda t: bool(re.match(r'^[a-zA-Z]?\s*[、.]?\s*[一-鿿]{2,8}性\s*[:：]', t))
                            or t.startswith('经审阅')),
]


def _role(text: str, is_heading: bool) -> str:
    if is_heading:
        return '章标题'
    for name, fn in _ROLE_RULES:
        try:
            if fn(text):
                return name
        except Exception:                                   # noqa: BLE001
            pass
    return '特性说明段' if text.startswith('对') else '其他'


def _zones(doc):
    """产出 (分区, 块)；分区为 None 表示不在关注范围内"""
    zone, in_ch4 = '封面页', False
    for b in _blocks(doc):
        if isinstance(b, Paragraph):
            t = b.text.strip()
            if t and len(t) <= 20:
                if re.fullmatch(r'声\s*明', t):
                    zone = '声明页'
                    yield zone, b
                    continue
                if re.fullmatch(r'目\s*录', t):
                    zone = '目录页'
                    yield zone, b
                    continue
            if t and b.style.name.startswith('Heading'):
                if '测试结论' in t:
                    zone, in_ch4 = '一章-测试结论', False
                elif '基本信息' in t:
                    zone, in_ch4 = '二章-基本信息', False
                elif '测试依据' in t:
                    zone, in_ch4 = '三章-测试依据', False
                elif t.endswith('测试环境'):
                    zone, in_ch4 = '三章-测试环境', False
                elif '测试结果' in t:
                    zone, in_ch4 = '四章-(未分特性)', True
                elif t.startswith('附录'):
                    zone, in_ch4 = None, False
                elif in_ch4:
                    hit = next((c for c in CHAR_NAMES if c in t), None)
                    if hit:
                        zone = f'四章-{hit}'
                    # 认不出的 Heading 是子系统名，保持当前特性
        yield zone, b


def is_target_table(zone: str, trs) -> bool:
    """这张表算不算规矩的对象。

    四章里**只有主表算**：同一节里还有性能/功能的示例表、信息安全性的漏洞表，
    它们的行会算出与主表相同的 (分区,行类型,网格列),规则一落就落错地方。

    **采集与应用必须共用这一个判断**——survey 只统计主表、apply 却改了所有表的话,
    规则是按主表定的、改的却是附表。这个"两套实现对不齐"的坑这套代码里已经
    踩过几次(tc 序号 vs 网格列、两套取值计算),所以提成一个函数,不许各写各的。
    """
    if not zone.startswith('四章'):
        return True
    if not trs:
        return False
    head = tuple(dict.fromkeys(
        text_of(tc).strip() for tc in trs[0].findall(qn('w:tc'))
        if text_of(tc).strip()))
    return head in MAIN_TABLE_HEADS


def _row_kind(is_header: bool, gspan: int, total_cols: int) -> str:
    """行类型 + 跨列档。

    整行合并的分节行(如环境表的「一、测试设备」)单独一档:它起始列也是 1,
    但那是小标题不是数据格,规矩本就不同,混在一起会报出假的"报告内不一致"。
    普通跨列只分"跨列"不分跨几列——同一个值列在不同行跨度可能是 3 或 7,
    那仍是同一列。
    """
    base = '表头行' if is_header else '数据行'
    if gspan >= total_cols > 1:
        return f'{base}·整行合并'
    return f'{base}·{"单列" if gspan == 1 else "跨列"}'


def collect(path: str) -> List[Dict[str, Any]]:
    """一份报告 → 扁平记录"""
    doc = Document(path)
    eff = FormatProbe(doc)
    recs: List[Dict[str, Any]] = []

    for zone, b in _zones(doc):
        if zone is None:
            continue
        whole = zone.startswith(WHOLE_ZONES)

        if isinstance(b, Paragraph):
            if not (whole or zone.startswith('一章')):
                continue
            txt = b.text.strip()
            if not txt:
                continue
            style = b.style
            sizes, cn, en, bolds = set(), set(), set(), []
            for r in b.runs:
                if not r.text.strip():
                    continue
                f = eff.run_format(r._r, style)
                sizes.add(sz_label(f['sz']))
                if any('一' <= ch <= '鿿' for ch in r.text):
                    cn.add(f['eastAsia'] or '未设置')
                if any(ch.isascii() and ch.isalnum() for ch in r.text):
                    en.add(f['ascii'] or '未设置')
                if r.bold:
                    bolds.append(r.text.strip()[:30])
            recs.append({
                'zone': zone,
                'row_kind': '' if whole else _role(txt, b.style.name.startswith('Heading')),
                'col': 0,
                'align': ALIGN_LABELS.get(eff.para_align(b._p, style), '?'),
                'size': '/'.join(sorted(sizes)) or '未设置',
                'cn_font': '/'.join(sorted(cn)),
                'en_font': '/'.join(sorted(en)),
                'indent': _indent(b._p),
                'bold': ' | '.join(bolds),
                'text': txt[:60],
            })
            continue

        trs = b._tbl.tr_lst
        if not trs:
            continue
        if not is_target_table(zone, trs):
            continue
        total_cols = max((sum(n for _, n in grid_positions(tr.findall(qn('w:tc'))))
                          for tr in trs), default=1)
        for ri, tr in enumerate(trs):
            tcs = tr.findall(qn('w:tc'))
            grid = grid_positions(tcs)
            for ci, tc in enumerate(tcs):
                gstart, gspan = grid[ci]
                aligns, sizes, cn, en, texts = [], set(), set(), set(), []
                for p in tc.iter(qn('w:p')):
                    txt = text_of(p).strip()
                    if not txt:
                        continue
                    style = eff.para_style(p)
                    a = ALIGN_LABELS.get(eff.para_align(p, style), '?')
                    if a not in aligns:
                        aligns.append(a)
                    texts.append(txt)
                    for r in p.findall(qn('w:r')):
                        rt = text_of(r)
                        if not rt.strip():
                            continue
                        f = eff.run_format(r, style)
                        sizes.add(sz_label(f['sz']))
                        if any('一' <= ch <= '鿿' for ch in rt):
                            cn.add(f['eastAsia'] or '未设置')
                        if any(ch.isascii() and ch.isalnum() for ch in rt):
                            en.add(f['ascii'] or '未设置')
                if not texts:
                    continue
                recs.append({
                    'zone': zone,
                    'row_kind': '' if whole else _row_kind(ri == 0, gspan, total_cols),
                    'col': 0 if whole else gstart + 1,
                    'align': '/'.join(aligns),
                    'size': '/'.join(sorted(sizes)) or '未设置',
                    'cn_font': '/'.join(sorted(cn)),
                    'en_font': '/'.join(sorted(en)),
                    'indent': '',
                    'bold': '',
                    'text': ' ⏎ '.join(texts)[:60],
                })
    return recs


def is_standard_report(path: str, doc=None) -> bool:
    """标准报告(有 Heading1「测试结论」)。CCICST-PB 那套结构完全不同。

    手里已经有打开的文档就传 `doc`——一份 docx 解析一遍就够了(与
    `DocumentStructurer(path, doc=)` 同款)。
    """
    if doc is None:
        try:
            doc = Document(path)
        except Exception:                                   # noqa: BLE001
            return False
    return any(p.style.name == 'Heading 1' and '测试结论' in p.text
               for p in doc.paragraphs)


def superseded_target(path: str) -> Optional[str]:
    """这份是修订版的话，返回它声明作废的那份报告编号。

    两种措辞都认:「本报告替换X的报告，原报告作废」「该报告替换X，原报告作废」。
    """
    try:
        doc = Document(path)
    except Exception:                                       # noqa: BLE001
        return None
    txt = '\n'.join(p.text for p in doc.paragraphs[:60]).replace(' ', '')
    if '作废' not in txt:
        return None
    m = re.search(r'[本该]报告替换\s*([A-Za-z0-9\-]+)', txt)
    return m.group(1).strip().rstrip('，,。的') if m else None


# ==================== 统计 ====================

FIELDS = [('align', '对齐'), ('size', '字号'), ('cn_font', '中文字体'),
          ('en_font', '西文字体'), ('indent', '缩进')]

INCONSISTENT = '本报告内不一致'


def position_key(rec) -> tuple:
    return (rec['zone'], rec['row_kind'], rec['col'])


def aggregate(per_report: Dict[str, List[Dict]], min_files: int = 20,
              dominant: float = 0.9) -> Dict[str, Any]:
    """→ {positions: [...], files: n, dropped: n}

    min_files:位置至少要在这么多份报告里出现过,否则丢弃(样本不够说明不了
    问题,也不追究为什么零散)。
    """
    # 字段 -> 位置 -> 报告 -> 取值计数
    rep = {f: defaultdict(lambda: defaultdict(Counter)) for f, _ in FIELDS}
    files_at = defaultdict(set)
    cells_at = Counter()

    for code, recs in per_report.items():
        for r in recs:
            pos = position_key(r)
            files_at[pos].add(code)
            cells_at[pos] += 1
            for f, _ in FIELDS:
                v = r.get(f)
                if v in (None, ''):
                    continue
                rep[f][pos][code][v] += 1

    positions = []
    dropped = 0
    for pos in sorted(files_at, key=_sort_key):
        if len(files_at[pos]) < min_files:
            dropped += 1
            continue
        entry = {
            'zone': pos[0], 'row_kind': pos[1], 'col': pos[2],
            'files': len(files_at[pos]), 'cells': cells_at[pos], 'fields': {},
        }
        worst = 1.0
        for f, label in FIELDS:
            votes = Counter()
            cellcnt = Counter()
            for code, c in rep[f][pos].items():
                votes[INCONSISTENT if len(c) > 1 else next(iter(c))] += 1
                for v, n in c.items():
                    cellcnt[v] += n
            if not votes:
                continue
            (top, n), = votes.most_common(1)
            ratio = n / sum(votes.values())
            entry['fields'][f] = {
                'label': label, 'top': top, 'ratio': round(ratio, 3),
                'dist': [{'value': v, 'files': c,
                          'ratio': round(c / sum(votes.values()), 3),
                          'cells': cellcnt.get(v, 0)}
                         for v, c in votes.most_common()],
            }
            if f in ('align', 'size'):
                worst = min(worst, ratio)
        entry['verdict'] = ('已成规矩' if worst >= dominant
                            else '严重不统一' if worst < 0.6 else '有少数派')
        entry['consistency'] = round(worst, 3)
        positions.append(entry)

    return {'positions': positions, 'files': len(per_report), 'dropped': dropped}


def _sort_key(pos):
    z, rk, col = pos
    zi = ZONE_ORDER.index(z) if z in ZONE_ORDER else 99
    ri = ROLE_ORDER.index(rk) if rk in ROLE_ORDER else 50
    return (zi, z, ri, rk, col)


def deviations(per_report: Dict[str, List[Dict]], stats: Dict[str, Any],
               dominant: float = 0.9) -> List[Dict[str, Any]]:
    """逐份报告偏离多数派的清单（报告质量）"""
    by_pos = {(p['zone'], p['row_kind'], p['col']): p for p in stats['positions']}
    out = []
    for code, recs in per_report.items():
        seen = defaultdict(lambda: defaultdict(set))
        texts = {}
        for r in recs:
            pos = position_key(r)
            if pos not in by_pos:
                continue
            for f, _ in FIELDS:
                v = r.get(f)
                if v not in (None, ''):
                    seen[pos][f].add(v)
                    texts.setdefault((pos, f, v), r['text'])
        for pos, fields in seen.items():
            entry = by_pos[pos]
            for f, values in fields.items():
                info = entry['fields'].get(f)
                if not info or info['ratio'] < dominant or info['top'] == INCONSISTENT:
                    continue
                mine = '/'.join(sorted(values))
                if mine == info['top']:
                    continue
                out.append({
                    'code': code, 'zone': pos[0], 'row_kind': pos[1],
                    'col': pos[2], 'field': info['label'], 'mine': mine,
                    'majority': info['top'],
                    'text': texts.get((pos, f, sorted(values)[0]), '')[:40],
                })
    return out

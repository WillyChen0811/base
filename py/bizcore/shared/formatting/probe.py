"""读格式：算出一个 run/段落**实际生效**的字体字号对齐。

与 oxml.py(写格式)对称,是这一套的另一半底座:采集(survey)、按规则整理(apply)
都靠它判断"现在是什么"。

**必须算样式继承链**(run 级 → 段落样式链 → docDefaults),不能只看 run 上写死的
属性:这批模版恰恰把字号交给样式(Normal=五号、表格文字=小四),只看 run 会
报"零问题",而导出的文档序号列实实在在小一号。
"""

from typing import Any, Dict, Optional

from docx import Document
from docx.oxml.ns import qn


class FormatProbe:
    """算某个 run/段落的实际生效格式（run 级 → 段落样式链 → docDefaults）"""

    def __init__(self, doc: Document):
        self.doc = doc
        self._style_cache: Dict[Any, Dict[str, Optional[str]]] = {}
        self._by_name: Dict[str, Any] = {}
        self.defaults = self._doc_defaults()

    def _doc_defaults(self) -> Dict[str, Optional[str]]:
        out = {'ascii': None, 'hAnsi': None, 'eastAsia': None, 'sz': None}
        dd = self.doc.styles.element.find(qn('w:docDefaults'))
        if dd is None:
            return out
        rpr = dd.find(qn('w:rPrDefault'))
        rpr = rpr.find(qn('w:rPr')) if rpr is not None else None
        if rpr is None:
            return out
        rf = rpr.find(qn('w:rFonts'))
        if rf is not None:
            for k in ('ascii', 'hAnsi', 'eastAsia'):
                out[k] = rf.get(qn('w:' + k))
        sz = rpr.find(qn('w:sz'))
        if sz is not None:
            out['sz'] = sz.get(qn('w:val'))
        return out

    def _style_props(self, style) -> Dict[str, Optional[str]]:
        # 缓存键必须是 style_id 这种稳定值，**不能用 id(style)**：python-docx 的
        # style 对象随用随建，对象被回收后 id 会被下一个对象复用，缓存就串味了
        # （同一份文档同一段代码，实测跑出 123/131/154 三个不同的问题数）。
        # 与 revise/docx 那条"用 id(节点) 记已处理会失效"是同一个坑。
        key = getattr(style, 'style_id', None) if style is not None else None
        if key in self._style_cache:
            return self._style_cache[key]
        out = {'ascii': None, 'hAnsi': None, 'eastAsia': None,
               'sz': None, 'jc': None}
        cur = style
        while cur is not None:
            el = cur.element
            rpr = el.find(qn('w:rPr'))
            if rpr is not None:
                rf = rpr.find(qn('w:rFonts'))
                if rf is not None:
                    for k in ('ascii', 'hAnsi', 'eastAsia'):
                        if out[k] is None:
                            out[k] = rf.get(qn('w:' + k))
                sz = rpr.find(qn('w:sz'))
                if sz is not None and out['sz'] is None:
                    out['sz'] = sz.get(qn('w:val'))
            ppr = el.find(qn('w:pPr'))
            if ppr is not None:
                j = ppr.find(qn('w:jc'))
                if j is not None and out['jc'] is None:
                    out['jc'] = j.get(qn('w:val'))
            cur = cur.base_style
        self._style_cache[key] = out
        return out

    def run_format(self, run_el, style) -> Dict[str, Optional[str]]:
        sp = self._style_props(style)
        out = {}
        rpr = run_el.find(qn('w:rPr'))
        rf = rpr.find(qn('w:rFonts')) if rpr is not None else None
        for k in ('ascii', 'hAnsi', 'eastAsia'):
            v = rf.get(qn('w:' + k)) if rf is not None else None
            out[k] = v or sp[k] or self.defaults[k]
        sz = rpr.find(qn('w:sz')) if rpr is not None else None
        out['sz'] = (sz.get(qn('w:val')) if sz is not None else None) \
            or sp['sz'] or self.defaults['sz']
        return out

    def para_style(self, p_el):
        """段落的样式对象；取不到就退回 Normal（与 Word 行为一致）。

        按样式名缓存：doc.styles 每次遍历都新建对象，一份 90 行的表要查
        几百次，不缓存既慢又白白制造一堆短命对象。
        """
        ppr = p_el.find(qn('w:pPr'))
        name = None
        if ppr is not None:
            ps = ppr.find(qn('w:pStyle'))
            if ps is not None:
                name = ps.get(qn('w:val'))
        if not name:
            return self._default_style()
        if name not in self._by_name:
            found = None
            for st in self.doc.styles:
                if st.style_id == name or st.name == name:
                    found = st
                    break
            self._by_name[name] = found or self._default_style()
        return self._by_name[name]

    def para_align(self, p_el, style) -> Optional[str]:
        ppr = p_el.find(qn('w:pPr'))
        if ppr is not None:
            j = ppr.find(qn('w:jc'))
            if j is not None and j.get(qn('w:val')):
                return j.get(qn('w:val'))
        return self._style_props(style)['jc']

    def _default_style(self):
        try:
            return self.doc.styles['Normal']
        except KeyError:
            return None


def text_of(el) -> str:
    """取元素下的文字。

    必须只收 w:t，不能用 lxml 的 itertext()：后者会把 w:instrText、域代码
    之类一并收进来，同一段文字数出两三遍，样例显示成"序号序号序号"。
    """
    return ''.join(t.text or '' for t in el.iter(qn('w:t')))

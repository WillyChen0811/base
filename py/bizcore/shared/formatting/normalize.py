"""正文的两条硬规矩：字体一律宋体+Times New Roman、环境表配置列一律左对齐。

**与规则库那套（`rule_store` + `apply`）分工不同，所以另起一份**：

    规则库   从 267 份存档统计出来的、**按位置**的规矩（这一列小四、那一列居中），
             是数据、能改能回滚，存在客户端本机的 sqlite 里
    这一份   **全文一律**的两条，写死在代码里，跟着导出走——服务端导出时根本没有
             那个 sqlite，而"导出的报告字体要对"在两端都得成立

判据都是从 321 份存档报告数出来的：

- **正文中文 99.7% 宋体**（45560 处），西文 87% `Times New Roman` + 13% 写作
  `Times New Roman Regular`（同一个字体两种写法，Word 里看不出差别，逐字比对
  才发现）。零星的 `var(--dsw-font-markdown-table)`、`Helvetica Neue` 是从网页
  或别处复制粘贴带进来的，正是要收拾的。
- **环境表「软硬件配置」那一列 left 395 / both 105**。两种都在用，模版里是两端
  对齐，所以统计规则一直"两种都接受"；这一条现在拍板成一律左对齐。

**封面页/声明页/目录页不碰**：封面是三号/二号的大字，声明页那句「通过 不通过」
的勾选项是黑体（321 份里 84 处），一刀切会把它们刷花。
"""

from __future__ import annotations

from typing import Any, Dict, List

from docx.oxml.ns import qn

from pybase.docx.oxml import _PPR_ORDER, _RPR_ORDER, ensure_child, ensure_ppr, ensure_rpr, set_val
from .probe import FormatProbe, text_of
from .survey import WHOLE_ZONES, sz_label, _row_kind, _zones, grid_positions

from .appendix_spec import CN_FONT, EN_FONT   # 字体标准只在 appendix_spec 定一处
from . import appendix_spec
# 「软硬件配置」那一格：测试环境区、**5 列版设备表**的最后一格（网格列 5）。
# 与规则库里那条 `(三章-测试环境, 数据行·单列, 5, align)` 是同一套定位，**不另
# 造一份判据**。
#
# **总列数必须卡死 5**：同一个区里还有一种 7 列的设备清单表（序号|设备名称|
# 设备参数|品牌|型号|单位|数量），它的「设备参数」格里也写着 CPU、内存，
# 按内容找就会把它一起改了——而那张表的对齐本来就是另一回事。
# **不按单元格内容找**，"这一格里有 CPU 就是它"那种启发式定位已经全线下线。
ENV_ZONE = "三章-测试环境"
ENV_TOTAL_COLS = 5
ENV_CONFIG_COL = 5
ENV_ROW_KIND = "数据行·单列"
ENV_ALIGN = "left"


def _has_cjk(text: str) -> bool:
    return any("一" <= ch <= "鿿" for ch in text)


def _has_latin(text: str) -> bool:
    return any(ch.isascii() and ch.isalnum() for ch in text)


def _fix_runs(p_el, style, eff, cn: bool = True) -> List[Dict[str, Any]]:
    """一个段落里的字体。**不拆 run**——只改属性，run 的边界一个都不动。`cn=False` 只管西文。

    两层，分工是"改已经写着的"与"给该写的补上"：

    - **显式写着的字体名一律归一**，不看这个 run 现在是中文还是英文。属性已经
      在那儿了，归一不改变任何显示（纯中文 run 的 `w:ascii` 本来就不生效），
      但以后有人在那段里补一个英文字符，出来的才是对的字体；而且归档里就不该
      留着 `Times New Roman Regular` 这种写法。
    - **没写的按文字补**：有中文才写 eastAsia、有拉丁字符才写 ascii/hAnsi。
      没写不等于错——那是跟着样式走，凭空写死反而把样式继承切断了。
    """
    out = []
    for r in p_el.findall(qn("w:r")):
        txt = text_of(r)
        # **空 run 也要归一**（只归一已经写着的，不给它补新属性）：附表原型里
        # 有一批只带格式不带字的 run，留着 `Times New Roman Regular` 在那儿，
        # 用户往里补一个字就是旧字体
        cur = eff.run_format(r, style) if txt.strip() else {}
        rpr = r.find(qn("w:rPr"))
        rf = rpr.find(qn("w:rFonts")) if rpr is not None else None

        def written(attr):
            return rf.get(qn(attr)) if rf is not None else None

        # ---- 中文
        if not cn:
            pass
        elif written("w:eastAsia") and written("w:eastAsia") != CN_FONT:
            out.append({"field": "中文字体", "from": written("w:eastAsia"),
                        "to": CN_FONT, "text": txt[:30]})
            ensure_child(ensure_rpr(r), "w:rFonts", _RPR_ORDER).set(
                qn("w:eastAsia"), CN_FONT)
        elif txt.strip() and _has_cjk(txt) and (cur.get("eastAsia") or "") != CN_FONT:
            out.append({"field": "中文字体", "from": cur.get("eastAsia") or "未设置",
                        "to": CN_FONT, "text": txt[:30]})
            rfe = ensure_child(ensure_rpr(r), "w:rFonts", _RPR_ORDER)
            rfe.set(qn("w:eastAsia"), CN_FONT)
            rfe.set(qn("w:hint"), "eastAsia")

        # ---- 西文（cs 是复杂文种那一路，写着了就一并归一）
        wrote_latin = [a for a in ("w:ascii", "w:hAnsi", "w:cs")
                       if written(a) and written(a) != EN_FONT]
        if wrote_latin:
            out.append({"field": "西文字体", "from": written(wrote_latin[0]),
                        "to": EN_FONT, "text": txt[:30]})
            rfe = ensure_child(ensure_rpr(r), "w:rFonts", _RPR_ORDER)
            for a in wrote_latin:
                rfe.set(qn(a), EN_FONT)
        elif txt.strip() and _has_latin(txt) and (cur.get("ascii") or "") != EN_FONT:
            out.append({"field": "西文字体", "from": cur.get("ascii") or "未设置",
                        "to": EN_FONT, "text": txt[:30]})
            rfe = ensure_child(ensure_rpr(r), "w:rFonts", _RPR_ORDER)
            rfe.set(qn("w:ascii"), EN_FONT)
            rfe.set(qn("w:hAnsi"), EN_FONT)
    return out


def _fix_appendix_sizes(p_el, style, eff, want: str) -> List[Dict[str, Any]]:
    """附表里的字号：附图下面的文字五号、其余小四（标准见 appendix_spec）。

    和字体同一条规矩：**不拆 run、只改属性**；只看有字的 run（空 run 与段落标记
    不渲染文字，生成时已经写对，检查时不为它们报数）。sz 与 szCs 一并写。
    """
    out = []
    for r in p_el.findall(qn("w:r")):
        txt = text_of(r)
        if not txt.strip():
            continue
        cur = eff.run_format(r, style).get("sz")
        if cur == want:
            continue
        out.append({"field": "字号", "from": sz_label(cur), "to": sz_label(want),
                    "text": txt[:30]})
        rpr = ensure_rpr(r)
        set_val(rpr, "w:sz", want, _RPR_ORDER)
        set_val(rpr, "w:szCs", want, _RPR_ORDER)
    return out


def _fix_para_mark(p_el, cn: bool = True) -> List[Dict[str, Any]]:
    """段落标记（`<w:pPr><w:rPr>`）上的字体。

    它不渲染任何已有文字，但**自动编号（`a、`/`①`）跟着它走**——与"段落标记的
    加粗决定编号字重"是同一条。附表原型和从别处粘来的段落常把
    `Times New Roman Regular` 写在这儿。

    **只归一已经显式写着的那几个属性，不给没写的段落新增**：没写就是跟着样式
    走，那是对的，凭空写死一个字体反而把样式继承切断了。
    """
    ppr = p_el.find(qn("w:pPr"))
    rpr = ppr.find(qn("w:rPr")) if ppr is not None else None
    rf = rpr.find(qn("w:rFonts")) if rpr is not None else None
    if rf is None:
        return []
    out = []
    for attr, want in (("w:ascii", EN_FONT), ("w:hAnsi", EN_FONT),
                       ("w:cs", EN_FONT), ("w:eastAsia", CN_FONT)):
        cur = rf.get(qn(attr))
        if cur and cur != want and (cn or attr != "w:eastAsia"):
            rf.set(qn(attr), want)
            out.append({"field": "段落标记字体", "from": cur, "to": want,
                        "text": "（自动编号跟着它走）"})
    return out


def normalize(doc, fonts: bool = True, env_align: bool = True, skip=frozenset()) -> Dict[str, Any]:
    """就地整理，返回改了哪些。**只改属性不动树结构**（与 apply 同一条）。

    `skip` 里的正文段落和表格整个不碰（从报告读入的附表原表，检修时还有认不出来源的附表）。

    调用方负责保存；保存前该跑 `check_element_order`（rPr/pPr 的子元素顺序由
    schema 定死，插错位置 Word 会提示文档需要修复）。
    """
    eff = FormatProbe(doc)
    changes: List[Dict[str, Any]] = []
    ap_titles = appendix_spec.appendix_title_paragraphs(doc.element.body)

    for zone, b in _zones(doc):
        if zone is None or zone.startswith(WHOLE_ZONES):
            continue                     # 封面/声明/目录不碰
        if b._element in skip:
            continue
        if hasattr(b, "runs"):           # 段落
            if fonts:
                changes += [dict(c, zone=zone) for c in
                            _fix_runs(b._p, b.style, eff) + _fix_para_mark(b._p)]
                if b._p in ap_titles:    # 附表表题：小四
                    changes += [dict(c, zone=zone) for c in _fix_appendix_sizes(
                        b._p, b.style, eff, appendix_spec.BODY_SZ)]
            continue

        trs = b._tbl.tr_lst
        if not trs:
            continue
        is_appendix = appendix_spec.is_appendix_table(b._tbl)
        figs = appendix_spec.figure_caption_paragraphs(b._tbl) if is_appendix else ()
        # **总列数提在行循环外面算**（与 survey 那段同样）：它是整张表的属性，
        # 放在里面等于每一行都把全表重新扫一遍，90 行的环境表要跑 8100 次 findall
        total = max((sum(n for _, n in grid_positions(x.findall(qn("w:tc"))))
                     for x in trs), default=1)
        for ri, tr in enumerate(trs):
            tcs = tr.findall(qn("w:tc"))
            grid = grid_positions(tcs)
            for ci, tc in enumerate(tcs):
                gstart, gspan = grid[ci]
                col = gstart + 1
                is_env_config = (zone == ENV_ZONE and total == ENV_TOTAL_COLS
                                 and col == ENV_CONFIG_COL
                                 and _row_kind(ri == 0, gspan, total) == ENV_ROW_KIND)
                for p in tc.iter(qn("w:p")):
                    txt = text_of(p).strip()
                    if fonts:
                        changes += [dict(c, zone=zone, col=col) for c in
                                    _fix_runs(p, eff.para_style(p), eff)
                                    + _fix_para_mark(p)]
                        if is_appendix:
                            changes += [dict(c, zone=zone, col=col) for c in
                                        _fix_appendix_sizes(
                                            p, eff.para_style(p), eff,
                                            appendix_spec.want_sz(p, figs))]
                    if env_align and is_env_config and txt:
                        cur = eff.para_align(p, eff.para_style(p))
                        if cur != ENV_ALIGN:
                            changes.append({"field": "对齐", "zone": zone, "col": col,
                                            "from": cur or "未设置", "to": "左对齐",
                                            "text": txt[:30]})
                            set_val(ensure_ppr(p), "w:jc", ENV_ALIGN, _PPR_ORDER)
    return {"changes": changes, "applied": len(changes)}


def normalize_case_fonts(doc) -> int:
    """测试用例、测试记录文档的字体：中文宋体，英文和数字 Times New Roman。返回改了几处。

    第一个标题之前（封面、签名栏、目录）中文大字有自己的字体，只统一英文和数字。
    """
    eff = FormatProbe(doc)
    count, in_body = 0, False
    for block in doc.element.body:
        if block.tag == qn("w:p") and not in_body:
            style = eff.para_style(block)
            in_body = bool(style is not None and style.name.startswith("Heading"))
        for p in block.iter(qn("w:p")):
            count += len(_fix_runs(p, eff.para_style(p), eff, in_body)) + len(_fix_para_mark(p, in_body))
    return count

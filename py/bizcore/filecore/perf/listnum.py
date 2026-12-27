"""把原型带来的自动编号定义装进目标文档。

场景描述那一格是**编号列表**（`1.` `2.` `3.`，悬挂缩进）。段落里只写着
`numId=10`，"从 1 开始、decimal、后面跟个点"这些在 `numbering.xml` 里。
原型是从存档报告抠的，模版是另一份文档，两边的 numId 各编各的——
实测模版里压根没有 10，所以直接搬表过去，序号会整个消失。

三条都是拿"用户在 WPS 里手工重新编号后另存的那份文档"当标准答案比出来的：

- **装一份新的，不认领模版里已有的编号。** 认领要判"这个 numId 是不是同一种
  编号"，判错了序号就变成别的样子（罗马数字、带括号…），而且会跟模版原有的列表
  **共用计数**——正文里有个 1./2./3. 的清单，附表接着从 4. 开始。
- **`nsid` 要换新值，不能删。** 它是 Word/WPS 认"这是哪一个列表"的身份码。
  原样带过来会跟模版里同 nsid 的定义合并、编号串号；而**删掉之后 Word 干脆不认
  这份定义，序号整个不显示**——文档打得开、XML 合法、numPr 指向也对，看 XML
  查不出任何毛病。
- **每张附表各装一份完整的定义**（自己的 abstractNum + 自己的 nsid + 自己的
  numId），不是"共用一份格式、各开一个 numId"。共用的写法 WPS 一存盘就把它拆开：
  用户那份文档里 4 张表的 numId 9/10/11/12 分别指向 abstract 2/9/10/6，
  四份 nsid 全不同。照它的样子来。
"""

from __future__ import annotations

import copy
import random
from typing import Dict

W = "{http://schemas.openxmlformats.org/wordprocessingml/2006/main}"

def reset(doc=None) -> None:  # noqa: ARG001  留着让调用方无脑调一次
    """以前用来清跨文档的缓存。现在每张表各装各的，没有缓存可清。"""
    return None


def new_list(doc, numbering: Dict[str, str]) -> Dict[str, str]:
    """给**这一张附表**装一份完整的编号定义，返回 {原numId: 新numId}。

    每张表调一次，各装各的：自己的 abstractNum（自己的 nsid）+ 自己的 numId。
    **不是"共用一份格式、各开一个 numId"**——那种写法 WPS 一存盘就把它拆开成
    每张表一份，说明它本来就不认；而且共用格式时几张表的序号会连着数
    （第二张表从 5. 开始）。
    """
    if not numbering:
        return {}
    try:
        from docx.oxml import parse_xml
        part = doc.part.numbering_part.element
    except (AttributeError, KeyError, ValueError, ImportError):
        # 模版没有 numbering 部件就装不了。序号没有总比文档打不开强，
        # 所以只是返回空映射，调用方会把 numPr 去掉
        return {}

    out: Dict[str, str] = {}
    for old_num_id, abstract_xml in numbering.items():
        out[str(old_num_id)] = add_number(part, add_definition(part, parse_xml(abstract_xml)))
    return out


# **numId 与 abstractNumId 都要全文档唯一**，所以每次都重新扫一遍整个
# numbering 部件取最大值 +1——包括模版自带的那些。撞上模版已有的 numId，
# 那段就跟着人家的清单一起数，或者干脆不显示。
# 当次追加的 num 留在部件里，下一张表扫的时候看得见，不会两张表拿到同一个号。

def add_definition(part, abstract) -> str:
    """装一份编号定义，返回新的 abstractNumId。"""
    new_id = str(_max_attr(part, W + "abstractNum", W + "abstractNumId") + 1)
    abstract.set(W + "abstractNumId", new_id)
    _refresh_identity(abstract)
    # abstractNum 必须排在所有 num 之前，schema 定死的顺序
    anchor = part.find(W + "num")
    if anchor is not None:
        anchor.addprevious(abstract)
    else:
        part.append(abstract)
    return new_id


def add_number(part, abstract_id: str, overrides=()) -> str:
    """给一份定义开一个编号，返回新的 numId。"""
    from docx.oxml import parse_xml
    new_id = str(_max_attr(part, W + "num", W + "numId") + 1)
    num = parse_xml(f'<w:num xmlns:w="{W[1:-1]}" w:numId="{new_id}">'
                    f'<w:abstractNumId w:val="{abstract_id}"/></w:num>')
    num.extend(overrides)
    part.append(num)
    return new_id


def _refresh_identity(abstract) -> str:
    """给这份编号定义换一个新的身份码（`nsid` 与 `tmpl`）。

    **换,不能删。** `nsid` 是 Word/WPS 用来认"这是哪一个列表"的身份码,原样带过来
    的话,模版里恰好有同 nsid 的定义时两者会被合并、编号跟着串;而**删掉之后
    Word 干脆不认这份定义,序号整个不显示**——文档打得开、XML 也合法,就是看不到
    1. 2. 3.,查 XML 一切正常,只有拿一份手工编过号的文档来比才看得出差在这里。
    """
    val = "%08X" % random.getrandbits(32)
    for tag, after in ((W + "nsid", None), (W + "tmpl", W + "multiLevelType")):
        el = abstract.find(tag)
        if el is None:
            from docx.oxml import parse_xml
            el = parse_xml(f'<w:{tag.split("}")[1]} xmlns:w="{W[1:-1]}" w:val="{val}"/>')
            anchor = abstract.find(after) if after else None
            if anchor is not None:
                anchor.addnext(el)
            else:
                abstract.insert(0, el)
        else:
            el.set(W + "val", val)
    return val


def _max_attr(part, tag: str, attr: str) -> int:
    vals = [0]
    for el in part.findall(tag):
        try:
            vals.append(int(el.get(attr) or 0))
        except (TypeError, ValueError):
            pass
    return max(vals)


def remap(element, mapping: Dict[str, str]) -> int:
    """把元素里的 numPr/numId 换成目标文档里的新编号。

    映射里没有的（原型带了编号但装不进去）**把整个 numPr 去掉**：
    留着一个指不到定义的 numId，Word 里那段既没有序号也没有缩进，
    还可能提示文档有问题。
    """
    n = 0
    for num_pr in list(element.iter(W + "numPr")):
        num_id = num_pr.find(W + "numId")
        old = num_id.get(W + "val") if num_id is not None else None
        new = mapping.get(str(old))
        if new:
            num_id.set(W + "val", new)
            n += 1
        else:
            parent = num_pr.getparent()
            if parent is not None:
                parent.remove(num_pr)
    return n

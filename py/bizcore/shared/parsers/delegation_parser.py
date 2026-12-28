"""委托单解析器

**为什么不复用报告那套。** `DocumentStructurer.extract_report_info` 是照报告的
两列 key/value 基本信息表写的，拿它读委托单基本提不出东西（实测只提到
`联系人=职务` 这种错值）。差别在三处，每处都会独立地把结果毁掉：

1. **合并单元格**。委托单是重度合并的大表，python-docx 把一个跨 4 格的单元格
   按跨度**重复展开**成 4 个 Cell，所以「取右边一格当值」取到的还是标签自己。
   这里按底层 `<w:tc>` 元素**身份**去重（不是按文本，同名空格会被误并），
   去重后一行就干净了：`委托单位简况 | 单位名称 | 这是委托单位`。
2. **标签写法不同**。委托单写「单位名称」「软件名称（中文）」「开发单位名称」，
   报告写「委托单位」「系统名称」。别名在 `FIELD_MAPPINGS` 基础上**扩充**，
   不复制一份（改一处生效）。
3. **子串匹配会中毒**。报告那边用 `alias in cell_text`，而委托单模版满屏
   `这是xxx`——`"联系人" in "这是联系人"` 命中后往右取，取到的是下一个标签。
   这里标签一律**归一化后精确匹配**。

「软件类型」「测试范围」「检测类型」是勾选框，勾选状态不在 `cell.text` 里，由
`delegation_ticks.py` 按 XML 结构读；前两样能对上报告字段的并进 `fields`，
测试范围没有对应字段，单独放 `scope`，只拿去跟需求比对。

输出带**命中来源**（哪个标签命中的），因为委托单是客户手填的、格式千奇百怪，
补全前要让用户看清每个值是从哪儿来的——跟改资料预览要出命中上下文同理。
"""

import logging
import os
import re
from typing import Dict, List, Optional

from docx import Document

from bizcore.shared.parsers.delegation_ticks import as_fields, read_ticks
from bizcore.shared.report_labels import FIELD_MAPPINGS, is_placeholder

logger = logging.getLogger(__name__)


# 委托单特有的标签写法，叠加在 FIELD_MAPPINGS 之上。
# 「网址」不是报告字段（不在 report_fields.FIELD_COLUMNS 里），只进企业库。
DELEGATION_EXTRA_ALIASES: Dict[str, List[str]] = {
    "委托单位": ["单位名称"],
    "开发单位": ["开发单位名称"],
    "系统名称": ["软件名称"],
    "邮箱": ["E-Mail地址", "电邮"],
    "单位地址": ["地址"],
    "接收日期": ["委托日期"],
    "网址": ["网址"],
}

# 委托单里能提的字段（填空型）。顺序即界面展示顺序。
DELEGATION_FIELDS: List[str] = [
    "委托单位",
    "开发单位",
    "系统名称",
    "版本号",
    "单位地址",
    "邮编",
    "网址",
    "联系人",
    "电话",
    "邮箱",
    "接收日期",
]

# 单元格里的行内写法 `标签：值`。整格精确匹配取不到时才用，且限制严格
# （见 _inline_value）——委托单页脚那种「地址：… 邮编：… 电话：…」的本单位
# 信息块正是这个形状，放松了会把检测机构自己的地址当成委托单位的地址。
_INLINE_PATTERN = re.compile(r"^([^：:]{1,12})[：:]\s*(.+)$")

_WHITESPACE = re.compile(r"\s+")
_TRAILING_PAREN = re.compile(r"[（(][^（()）]*[)）]\s*$")


def _build_aliases() -> Dict[str, List[str]]:
    """字段 → 标签别名，FIELD_MAPPINGS 打底 + 委托单特有写法"""
    aliases: Dict[str, List[str]] = {}
    for field in DELEGATION_FIELDS:
        merged = list(FIELD_MAPPINGS.get(field, []))
        for extra in DELEGATION_EXTRA_ALIASES.get(field, []):
            if extra not in merged:
                merged.append(extra)
        aliases[field] = merged
    return aliases


def _normalize_label(text: str) -> str:
    """标签归一化：去所有空白、去尾部括注、去尾部冒号

    「版 本 号」→「版本号」、「软件名称\\n（中文）」→「软件名称」、
    「项目编号：」→「项目编号」。
    """
    if not text:
        return ""
    normalized = _WHITESPACE.sub("", text)
    normalized = _TRAILING_PAREN.sub("", normalized)
    return normalized.rstrip("：:")


def _label_index() -> Dict[str, str]:
    """归一化标签 → 字段名。长标签优先，避免「单位名称」压过「开发单位名称」。"""
    index: Dict[str, str] = {}
    pairs = []
    for field, aliases in _build_aliases().items():
        for alias in aliases:
            pairs.append((field, _normalize_label(alias)))
    # 长的先进表；同名标签由先到者占位
    pairs.sort(key=lambda p: len(p[1]), reverse=True)
    for field, label in pairs:
        if label and label not in index:
            index[label] = field
    return index


LABEL_INDEX = _label_index()
# 所有已知标签，用来判断「右边那格是不是又一个标签」
KNOWN_LABELS = set(LABEL_INDEX)


def _row_cells(row) -> List[str]:
    """按 <w:tc> 身份去重的一行文本

    合并单元格在 python-docx 里按跨度重复展开，同一个 `<w:tc>` 会作为多个
    Cell 出现。用文本去重会把两个恰好同文本的独立空格也并掉，所以按元素身份。

    `row.cells` 在真实委托单上会抛 IndexError：客户在 Word 里手工拆合并单元格
    时会留下 gridSpan 与实际格数对不上的表，python-docx 按网格宽度索引就越界。
    这种行直接跳过——一份委托单里坏一行，不该让整份文档、乃至整次扫描失败。
    """
    try:
        row_cells = list(row.cells)
    except (IndexError, ValueError):
        return []

    seen = []
    cells = []
    for cell in row_cells:
        tc = cell._tc
        if any(tc is s for s in seen):
            continue
        seen.append(tc)
        cells.append((cell.text or "").strip())
    return cells


def _inline_value(text: str) -> Optional[tuple]:
    """单元格自带的 `标签：值` 写法，返回 (标签, 值)

    三道闸，全是为了挡住委托单里检测机构自己的信息块（多行、一行里好几个
    `标签：值`）——那块要是被当成委托单位的地址/电话，错得很难被发现：
    - 必须单行（机构信息块是多行的）
    - 值里不能再出现冒号（挡住「地址：… 邮编：…」）
    - 值不能太长
    """
    if not text or "\n" in text or "\r" in text:
        return None
    match = _INLINE_PATTERN.match(text.strip())
    if not match:
        return None
    label, value = match.group(1), match.group(2).strip()
    if not value or len(value) > 80:
        return None
    if "：" in value or ":" in value:
        return None
    return label, value


# 空白委托单里的填写提示。实测工作目录里就有一份没填过的空表，被当成数据读出
# 「委托单位=（必填）」「单位地址=（必填）请填写营业执照注册地址」——提示语不是值。
_HINT_WORDS = ("必填", "选填", "请填写", "请输入", "请注明", "如实填写", "此处填")
_ALL_PAREN = re.compile(r"^[（(].*[)）]$")

# 「这一格不适用」的写法。`/` 是这套材料里的惯例(报告的软件概要默认值就是 `/`),
# 客户在邮箱、传真这些格里填 `/` 表示没有——那是"未填"，不是一个值。
# 整格完全等于这些才算，不做包含匹配(电话 `0592-123` 里有 `-` 不能被误伤)。
_NOT_APPLICABLE = {"/", "\\", "无", "没有", "略", "-", "—", "－", "n/a", "na", "不适用"}


def _accept(field: str, value: str) -> bool:
    """值是否可用"""
    if not value:
        return False
    if is_placeholder(value):  # 模版里的 `这是xxx` 不是数据
        return False
    if _normalize_label(value) in KNOWN_LABELS:  # 右边那格又是个标签
        return False
    # 空白下划线填空位（`____________`）
    if not re.sub(r"[_＿\s]", "", value):
        return False
    # 「不适用」的写法等于没填
    if _WHITESPACE.sub("", value).lower() in _NOT_APPLICABLE:
        return False
    # 空白表里的填写提示
    if any(word in value for word in _HINT_WORDS):
        return False
    if _ALL_PAREN.match(value.strip()):  # 整个值就是一对括号里的说明
        return False
    return True


def parse_delegation(file_path) -> Dict:
    """解析一份委托单

    file_path 也可以是内存文件（BytesIO，`.name` 是原路径）：读内容做判断时不落盘。

    Returns:
        {
          "file": 文件名,
          "path": 完整路径,
          "fields": {字段名: {"value": 值, "label": 命中的标签原文,
                              "others": [{"value":…, "label":…}]}},
          "scope": 「测试范围」里勾上的质量特性,
          "software_top_only": 软件类型只勾了大类时的大类名（没勾到下一级，不当值）,
        }
        解析不出任何字段时 fields 为空字典（不抛异常，批量扫描要能跳过坏文件）。

    **同一个字段委托单里常写两遍**，而且两遍对不上：实测「软件名称（中文）」
    写 `某某系统`、上头「系统名称」写 `某某系统.V5S`，
    版本号一处 `V5.3` 一处 `V5S`。第一处照旧当值（顺序即表格顺序，靠前的是
    正式栏位），**其余不同的值收进 `others`**——静默取第一个，用户拿到的是
    一个不知道从哪来、也不知道另一处写着别的的值。
    """
    source = file_path if isinstance(file_path, (str, os.PathLike)) else getattr(file_path, "name", "")
    source = str(source)
    result = {"file": os.path.basename(source), "path": source, "fields": {},
              "scope": [], "software_top_only": ""}
    try:
        doc = Document(file_path)
    except Exception as e:
        logger.warning(f"打开委托单失败 {source}: {e}")
        return result

    found: Dict[str, Dict] = {}

    def record(field: str, value: str, label: str) -> None:
        """记一处命中：第一处当值，之后不同的值记进 others（同值只是重复填写）"""
        hit = found.get(field)
        if hit is None:
            found[field] = {"value": value, "label": label.strip(), "others": []}
            return
        if value == hit["value"] or any(o["value"] == value for o in hit["others"]):
            return
        hit["others"].append({"value": value, "label": label.strip()})

    for table in doc.tables:
        try:
            rows = list(table.rows)
        except (IndexError, ValueError):
            logger.warning(f"跳过异常表格 {source}")
            continue
        for row in rows:
            cells = _row_cells(row)
            for idx, text in enumerate(cells):
                normalized = _normalize_label(text)

                # 1) 整格是标签 → 右边一格是值
                field = LABEL_INDEX.get(normalized)
                if field and idx + 1 < len(cells):
                    value = cells[idx + 1]
                    if _accept(field, value):
                        record(field, value, text)
                        continue

                # 2) 格子里自带 `标签：值`。**这条只在还没有值时兜底，不进
                #    others**：它是放松过的匹配（见 _inline_value 的三道闸），
                #    拿它去报"两处不一致"，报出来的多半是我们自己机构那块信息
                inline = _inline_value(text)
                if inline:
                    label_text, value = inline
                    field = LABEL_INDEX.get(_normalize_label(label_text))
                    if field and field not in found and _accept(field, value):
                        record(field, value, label_text)

    result["fields"] = {f: found[f] for f in DELEGATION_FIELDS if f in found}
    try:
        ticks = read_ticks(doc)
    except Exception as e:  # noqa: BLE001 勾选读不出来不该连累填空的字段
        logger.warning(f"读委托单勾选失败 {source}: {e}")
        return result
    result["fields"].update(as_fields(ticks))
    result["scope"] = ticks.scope
    result["software_top_only"] = ticks.software_top_only
    return result


def find_delegation_files(project_path: str, max_depth: int = 3) -> List[str]:
    """在项目目录里找委托单 .docx

    按文件名认（含「委托单」或「委托书」）。委托单归档在 `1-客户资料提供`，
    但各人放法不一，所以是整个项目目录下找而不是钉死子目录。
    """
    hits = []
    if not os.path.isdir(project_path):
        return hits

    base_depth = project_path.rstrip(os.sep).count(os.sep)
    for root, dirs, files in os.walk(project_path):
        if root.rstrip(os.sep).count(os.sep) - base_depth >= max_depth:
            dirs[:] = []
        for name in files:
            if name.startswith("~$") or not name.lower().endswith(".docx"):
                continue
            if "委托单" in name or "委托书" in name:
                hits.append(os.path.join(root, name))
    return sorted(hits)

"""Bounded, deterministic content summaries. Never used as deletion evidence."""
import hashlib
import json
import zipfile
from collections import Counter
from difflib import SequenceMatcher
from pathlib import Path
from xml.etree import ElementTree as ET

PARSER_VERSION = 1
NS = {"w": "http://schemas.openxmlformats.org/wordprocessingml/2006/main"}
MAX_EXPANDED = 64 * 1024 * 1024
MAX_BLOCKS = 20000


def _normal(text):
    return " ".join(text.split())


def _content(path):
    ext = Path(path).suffix.lower()
    if ext == ".docx":
        blocks = []
        images = []
        with zipfile.ZipFile(path) as zf:
            if sum(i.file_size for i in zf.infolist()) > MAX_EXPANDED:
                raise ValueError("文档展开后过大，已跳过内容解析")
            parts = sorted(n for n in zf.namelist() if n == "word/document.xml" or
                           (n.startswith(("word/header", "word/footer", "word/footnotes", "word/endnotes")) and n.endswith(".xml")))
            for name in parts:
                root = ET.fromstring(zf.read(name))
                parent = {child: p for p in root.iter() for child in p}
                for node in root.iter():
                    if node.tag == "{" + NS["w"] + "}tr":
                        cells = [_normal(" ".join(t.text or "" for t in c.iter("{" + NS["w"] + "}t"))) for c in node.findall("w:tc", NS)]
                        blocks.append(("表格行", name + ": " + " | ".join(cells)))
                    elif node.tag == "{" + NS["w"] + "}p":
                        p = parent.get(node)
                        in_table = False
                        while p is not None:
                            if p.tag == "{" + NS["w"] + "}tc":
                                in_table = True
                                break
                            p = parent.get(p)
                        if not in_table:
                            text = _normal("".join(t.text or "" for t in node.iter("{" + NS["w"] + "}t")))
                            if text:
                                blocks.append(("段落", name + ": " + text))
            images = [hashlib.sha256(zf.read(n)).hexdigest() for n in zf.namelist() if n.startswith("word/media/") and not n.endswith("/")]
        limitations = ["仅比较提取的文字、表格行、页眉页脚及图片内容；未完整比较排版、修订标记、嵌入对象和图片位置。"]
    elif ext in {".txt", ".md", ".csv"}:
        if Path(path).stat().st_size > MAX_EXPANDED:
            raise ValueError("文本过大，已跳过内容解析")
        blocks = [("文本行", line) for line in Path(path).read_text(encoding="utf-8-sig").splitlines()]
        images, limitations = [], []
    else:
        raise ValueError("此文件类型暂不支持内容解析，原始版本仍完整保留")
    if len(blocks) > MAX_BLOCKS:
        raise ValueError("文档内容块过多，已跳过内容解析")
    semantic = hashlib.sha256(json.dumps([blocks, sorted(images)], ensure_ascii=False).encode()).hexdigest()
    return blocks, Counter(images), semantic, limitations


def compare_documents(left, right):
    from .versions import _sha
    same = _sha(left) == _sha(right)
    result = {"success": True, "identical": same, "parser_version": PARSER_VERSION, "changes": [], "limitations": []}
    if same:
        return {**result, "summary": "两个版本的文件内容完全相同"}
    try:
        a, ai, ah, al = _content(left)
        b, bi, bh, bl = _content(right)
    except Exception as exc:
        return {**result, "summary": "文件已改变，内容差异未完整解析", "limitations": [str(exc)]}
    changes = []
    for tag, i, j, k, l in SequenceMatcher(None, a, b, autojunk=False).get_opcodes():
        if tag != "equal":
            changes.append({"kind": {"replace": "修改", "delete": "删除", "insert": "新增"}[tag],
                            "before": "\n".join(text for _, text in a[i:j]),
                            "after": "\n".join(text for _, text in b[k:l])})
    removed, added = sum((ai - bi).values()), sum((bi - ai).values())
    if removed or added:
        changes.append({"kind": "图片", "before": f"移除 {removed} 张", "after": f"新增 {added} 张"})
    limitations = list(dict.fromkeys(al + bl))
    if len(changes) > 300:
        limitations.append(f"共有 {len(changes)} 处差异，仅显示前 300 处。")
    result.update(changes=changes[:300], limitations=limitations,
                  semantic_hash_before=ah, semantic_hash_after=bh,
                  summary=f"发现 {len(changes)} 处内容差异" if changes else "文件字节已改变，已覆盖的内容未发现差异")
    return result

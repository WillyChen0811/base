"""读委托单（填空、勾选）与勾选值的对应。文档现拼，不用模版。"""
import io

import pytest
from docx import Document
from docx.oxml import parse_xml

from bizcore.shared.fillers.delegation_options import compare_scope, 同一个勾选值, 同一大类, 质量特性标签
from bizcore.shared.parsers.delegation_parser import find_delegation_files, parse_delegation
from bizcore.shared.parsers.delegation_ticks import BOX, TICK, _state, read_ticks

NS = ('xmlns:w="http://schemas.openxmlformats.org/wordprocessingml/2006/main" '
      'xmlns:w14="http://schemas.microsoft.com/office/word/2010/wordml"')


def _table(*rows):
    """每行 [标签, 右边那格的 run XML]"""
    doc = Document()
    body = "".join(
        f"<w:tr><w:tc><w:p><w:r><w:t>{label}</w:t></w:r></w:p></w:tc>"
        f"<w:tc><w:p>{runs}</w:p></w:tc></w:tr>" for label, runs in rows)
    doc.element.body.insert(0, parse_xml(f"<w:tbl {NS}>{body}</w:tbl>"))
    return doc


def _t(text):
    return f'<w:r><w:t xml:space="preserve">{text}</w:t></w:r>'


def test_只勾细项按上级算():
    doc = _table(["□应用软件", _t("□通用应用软件 ☑行业管理软件")])
    assert read_ticks(doc).software_types == ["非嵌入式软件（应用软件）"]


@pytest.mark.parametrize("runs", [
    _t("☑鉴定测试 □验收测试"),
    _t("√鉴定测试 □验收测试"),
    _t("□√鉴定测试 □验收测试"),
    _t("□鉴定测试√ □验收测试"),
    '<w:r><w:sym w:font="Wingdings" w:char="F0FE"/></w:r>' + _t("鉴定测试 □验收测试"),
    '<w:r><w:rPr><w:rFonts w:ascii="Wingdings 2" w:hAnsi="Wingdings 2"/></w:rPr>'
    '<w:t>R</w:t></w:r>' + _t("鉴定测试 □验收测试"),
    '<w:sdt><w:sdtPr><w14:checkbox><w14:checked w14:val="1"/></w14:checkbox></w:sdtPr>'
    '<w:sdtContent><w:r><w:t>☒</w:t></w:r></w:sdtContent></w:sdt>' + _t("鉴定测试 □验收测试"),
    '<w:r><w:fldChar w:fldCharType="begin"><w:ffData><w:checkBox><w:default w:val="0"/>'
    '<w:checked/></w:checkBox></w:ffData></w:fldChar></w:r>' + _t("鉴定测试 □验收测试"),
], ids=["☑", "√换框", "框旁√", "后面√", "Wingdings", "字体字符", "内容控件", "窗体复选框"])
def test_各种勾法(runs):
    assert read_ticks(_table(["检测类型", runs])).detection_types == ["软件产品鉴定测试"]


@pytest.mark.parametrize("runs", [
    '<w:sdt><w:sdtPr><w14:checkbox><w14:checked w14:val="0"/></w14:checkbox></w:sdtPr>'
    '<w:sdtContent><w:r><w:t>☐</w:t></w:r></w:sdtContent></w:sdt>' + _t("鉴定测试"),
    '<w:del><w:r><w:sym w:font="Wingdings 2" w:char="0052"/></w:r></w:del>' + _t("□鉴定测试"),
    _t("鉴定测试"),
], ids=["内容控件没勾", "修订删掉的勾", "没有记号"])
def test_没勾的不误报(runs):
    assert read_ticks(_table(["检测类型", runs])).detection_types == []


def test_勾属于后一项时不算到前一项():
    stream = f"{BOX}功能性 {TICK}兼容性 {BOX}易用性"
    assert _state(stream, "功能性") is False and _state(stream, "兼容性") is True


def test_勾补在后面时只算前一项():
    stream = f"{TICK}{BOX}功能性 {BOX}性能效率{TICK} {BOX}兼容性 {BOX}易用性 {TICK} {BOX}可靠性"
    got = [o for o in ("功能性", "性能效率", "兼容性", "易用性", "可靠性") if _state(stream, o)]
    assert got == ["功能性", "性能效率", "易用性"]


def test_两种写法算同一个值():
    assert 同一个勾选值("检测类型", "鉴定", "软件产品鉴定测试")
    assert 同一个勾选值("软件类型", "应用软件", "非嵌入式软件（应用软件）")
    assert not 同一个勾选值("软件类型", "系统软件", "非嵌入式软件（应用软件）")


def test_需求类型归到模版选项():
    assert 质量特性标签(["性能", "技术指标", "功能"]) == ["功能性", "性能效率"]


def test_测试范围比对():
    got = compare_scope({"功能性", "兼容性"}, ["功能", "性能"])
    assert got == {"ticked": ["功能性", "兼容性"], "present": ["功能性", "性能效率"],
                   "only_ticked": ["兼容性"], "only_present": ["性能效率"]}
    assert compare_scope(set(), ["功能"])["only_present"] == []


def test_同一大类():
    assert 同一大类("应用软件", "非嵌入式软件") and not 同一大类("应用软件", "嵌入式软件")


def _filled():
    return _table(["单位名称", _t("甲公司")], ["软件名称（中文）", _t("某某系统")], ["系统名称", _t("某某系统.V5S")],
                  ["版 本 号", _t("这是版本号")], ["邮编", _t("/")], ["联系人", _t("（必填）")],
                  ["检测类型", _t("☑鉴定测试 ☑验收测试 □系统测试")], ["□应用软件", _t("☑通用应用软件")],
                  ["测试范围", _t("☑功能性 □兼容性")])


@pytest.mark.parametrize("in_memory", [False, True], ids=["路径", "内存文件"])
def test_整份解析(tmp_path, in_memory):
    path = tmp_path / "委托单.docx"
    _filled().save(str(path))
    source = str(path)
    if in_memory:
        source = io.BytesIO(path.read_bytes())
        source.name = str(path)
    got = parse_delegation(source)
    assert (got["file"], got["path"]) == ("委托单.docx", str(path))
    fields = got["fields"]
    assert {k: v["value"] for k, v in fields.items()} == {
        "委托单位": "甲公司", "系统名称": "某某系统", "检测类型": "软件产品鉴定测试",
        "软件类型": "非嵌入式软件（应用软件）"}
    assert [o["value"] for o in fields["系统名称"]["others"]] == ["某某系统.V5S"]
    assert [o["value"] for o in fields["检测类型"]["others"]] == ["软件产品验收测试"]
    assert got["scope"] == ["功能性"] and got["software_top_only"] == ""


def test_坏文件不抛异常():
    assert parse_delegation(io.BytesIO(b"x")) == {
        "file": "", "path": "", "fields": {}, "scope": [], "software_top_only": ""}


def test_按文件名找委托单(tmp_path):
    for name in ("a/委托单.docx", "~$委托单.docx", "委托书.doc", "报告.docx", "1/2/3/4/委托单.docx"):
        (tmp_path / name).parent.mkdir(parents=True, exist_ok=True)
        (tmp_path / name).touch()
    assert find_delegation_files(str(tmp_path)) == [str(tmp_path / "a/委托单.docx")]

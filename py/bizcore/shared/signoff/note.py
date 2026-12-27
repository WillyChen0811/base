"""「说明.txt」的默认文案

原文取自示例项目 `5-客户签字盖章/说明.txt`（UTF-8、CRLF、无 BOM——Windows 记事本
认这个组合才不乱码，写盘时照这个来，见 `shared/signoff/__init__.py` 的
`normalize_note_text`）。打包对话框每次打开都用这份预填，用户改了只对那一次
打包生效，不回写这里。
"""

DEFAULT_NOTE_LINES = [
    "盖章：",
    "委托单最后一页：委托方授权代表签名（盖章）处",
    "测试需求封面：委托单位名称处",
    "",
    "",
    "签字：",
    "现场检测样品记录表：客户确认/日期（2处） 写上姓名+日期（签字人不限定是联系人，"
    "只要是贵司正视员工即可，上面的日期可以写2026.8.7，下面的日期写2026.8.13)",
    "第三方评价服务情况调研表：写上姓名、职务、联系方式；日期先不填；服务质量征求意见 勾选一下",
    "",
    "签字盖章材料，麻烦请盖章和签字后寄送到我们公司",
    "地址：{address}",
    "收件人：{name}",
    "电话：{phone}",
]

# 收件信息存在 filecore 配置表（打包对话框里填写保存），不写进源码。
RECIPIENT_CONFIG_KEYS = {
    "name": "signoff_recipient_name",
    "phone": "signoff_recipient_phone",
    "address": "signoff_recipient_address",
}

# 存成 Python 源码里的字符串常量，而不是单独的 .txt 数据文件：模块本身随
# PYZ 整体打包（见 filecore.spec 的注释），不用像 json/sql 那些真正的数据
# 文件一样在 spec 的 datas 里再登记一遍、还要操心 _MEIPASS 下的相对路径。
DEFAULT_NOTE_TEMPLATE = "\r\n".join(DEFAULT_NOTE_LINES)


def render_default_note(recipient: dict = None) -> str:
    """按收件信息填出默认文案；没配置的项留空，由用户在对话框里补。"""
    recipient = recipient or {}
    values = {k: str(recipient.get(k) or "").strip() for k in RECIPIENT_CONFIG_KEYS}
    return DEFAULT_NOTE_TEMPLATE.format(**values)

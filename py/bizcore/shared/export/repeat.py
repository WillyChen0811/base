"""按设备展开的材料：勾选的设备/工具 -> 该次导出的填充数据

设备使用申请确认单是目前唯一这类材料（material_templates.repeat_source='device'）：
一份文档，表格内按设备展开——"设备配置要求"一格里逐行列出名称，"设备状态"区
每台设备一行。份数不变，变的是行数。

设备/工具来自设置页维护的两张参考表（test_tools / test_devices），与报告之间
没有关联关系，所以清单是导出时勾选、而不是从报告数据推导出来的。这也是
`设备状态区` 的配方函数为 None、数据由调用方传入的原因。

勾选为空时名称格保留 `这是设备或工具名称` 关键字待人工补填（按"这是"前缀的
既定工作流），状态区出一行空行供手写——不要改成填空字符串。
"""
from typing import Dict, List

DEVICE_NAME_MARKER = '这是设备或工具名称'
DEVICE_STATUS_FILLER = '设备状态区'


def device_replacements(devices: List[Dict]) -> Dict[str, str]:
    """勾选的设备/工具 -> "设备配置要求"格的替换对

    一台一行，只写名称（编号在下方设备状态区逐行列出，不重复）。换行符由
    渲染器转成 Word 的 <w:br/>，这里直接用 \\n 拼即可。

    没勾选时返回空字典，关键字留在文档里待人工填写。
    """
    names = [d.get('name', '') for d in devices if d.get('name')]
    if not names:
        return {}
    return {DEVICE_NAME_MARKER: '\n'.join(names)}


def device_table_fills(devices: List[Dict]) -> Dict[str, Dict]:
    """勾选的设备/工具 -> "设备状态区"的表内填充数据

    一台设备一行，只填设备编号，同行其余格（确认状态勾选项、发放/领用/接收/
    归还人签字）保持模版原样由人工填写。

    没勾选时给一行空数据：表格结构要留着让人手写，不能把行删掉。
    """
    rows = [{'serial': d.get('serial', '') or ''} for d in devices]
    return {DEVICE_STATUS_FILLER: {'rows': rows or [{'serial': ''}]}}

"""环境数据（env_data）上的纯字典计数——零依赖，谁都能 import。

之所以单独拿出来（而不是留在 shared/parsers/environment_extractor）：那边顶部
``from docx.table import Table``，是文档解析用的重依赖；db 层（shared/db/operations）
只要数一下字典键就够了，不该为此拖进 python-docx。这里保持零依赖，
environment_extractor 反过来从这里 import。
"""

from typing import Dict, Tuple


def count_env_devices(env_data: Dict) -> Tuple[int, int, int]:
    """按 env_data（客户端/服务器/未定义 三个分组）数出对应的设备台数

    唯一数法：无论 env_data 从文档解析而来，还是调用方自己拼的字典，
    台数一律以这份计数结果为准，禁止在别处重新私算一遍。

    Args:
        env_data: {"客户端": {...}, "服务器": {...}, "未定义": {...}}

    Returns:
        (client_count, server_count, undefined_count)
    """
    client_count = len((env_data or {}).get("客户端") or {})
    server_count = len((env_data or {}).get("服务器") or {})
    undefined_count = len((env_data or {}).get("未定义") or {})
    return client_count, server_count, undefined_count

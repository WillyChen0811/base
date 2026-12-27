"""缓存目录：解析等流程的临时文件落点。

本地识别从 NAS 取到的文件内容全程在内存（bytes），但解析器是按文件路径工作的
（python-docx / openpyxl 都要路径），所以交给解析器前需落一次盘。

落点统一走共用的内存盘（pybase.ramdisk.RamDiskManager，与 backend 同一块盘）。
内存盘由 filecore 启动时挂载、退出时按引用计数安全卸载；挂不上即抛异常，不降级。
"""

from bizcore.shared.ramdisk import get_ram_disk


def cache_dir() -> str:
    """返回临时文件目录（共用内存盘根目录，确保已挂载）。"""
    return get_ram_disk().get_temp_dir()

"""内存盘单例的唯一落点——backend 与 filecore 都从这里 import，不各自传参数。

pybase.ramdisk.get_ram_disk() 不带项目默认值，name/linux_dirname 需调用方传入；
本项目所有调用方必须用同一个 name/linux_dirname 才能共享同一块盘（否则 backend
与 filecore 会各挂一块、老盘也不会被复用），所以把这两个值收在这一处。
"""

from pybase.ramdisk import get_ram_disk as _get_ram_disk


def get_ram_disk(size_mb: int = None):
    """获取进程级 RAM Disk 管理单例（本项目固定用 WebSubmitTemp / websubmit）"""
    return _get_ram_disk(size_mb, name="WebSubmitTemp", linux_dirname="websubmit")

"""SMB挂载点工具"""

import os
import platform
import logging
from typing import Optional, Dict

logger = logging.getLogger(__name__)


def get_mount_point(address: str, share: str) -> Optional[str]:
    """获取SMB共享的挂载点路径

    Args:
        address: SMB服务器地址
        share: 共享名

    Returns:
        挂载点路径，未挂载返回None
    """
    system = platform.system()

    if system == "Darwin":
        mount_point = f"/Volumes/{share}"
        if os.path.ismount(mount_point):
            return mount_point
    elif system == "Windows":
        mount_point = f"\\\\{address}\\{share}"
        if os.path.exists(mount_point):
            return mount_point
    else:  # Linux
        mount_point = f"/mnt/{share}"
        if os.path.ismount(mount_point):
            return mount_point

    return None


def build_local_path(mount_point: str, remote_path: str) -> str:
    """将远程路径转换为本地挂载路径

    Args:
        mount_point: 挂载点
        remote_path: 远程相对路径

    Returns:
        本地完整路径
    """
    local_path = remote_path.replace("\\", "/")
    if local_path.startswith("/"):
        local_path = local_path[1:]

    if platform.system() == "Windows":
        return os.path.join(mount_point, local_path.replace("/", "\\"))
    return os.path.join(mount_point, local_path)


def get_smb_mount_info(store, server_id: int) -> Optional[Dict]:
    """获取SMB服务器的挂载信息

    Args:
        store: 配置存储
        server_id: SMB服务器ID

    Returns:
        {mount_point, archive_path, local_archive_path} 或 None
    """
    smb_server = store.get_server(server_id)
    if not smb_server:
        return None

    mount_point = get_mount_point(smb_server["address"], smb_server["share"])
    if not mount_point:
        return None

    archive_path = store.get_config("archive_path", "")

    return {
        'mount_point': mount_point,
        'archive_path': archive_path,
        'local_archive_path': build_local_path(mount_point, archive_path) if archive_path else mount_point,
    }

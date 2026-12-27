"""归档目录查找逻辑"""

import logging
import os
from typing import Optional, Dict

logger = logging.getLogger(__name__)


def find_project_folder_local(archive_root: str, project_code: str, max_depth: int = 7) -> Optional[str]:
    """在本地挂载路径查找项目文件夹

    Args:
        archive_root: 归档根目录（本地挂载路径）
        project_code: 项目编号
        max_depth: 最大搜索深度

    Returns:
        匹配的文件夹完整路径或 None
    """
    if not os.path.isdir(archive_root):
        return None

    def search(current_path: str, depth: int) -> Optional[str]:
        if depth > max_depth:
            return None
        try:
            for item in os.listdir(current_path):
                item_path = os.path.join(current_path, item)
                if not os.path.isdir(item_path):
                    continue
                if project_code in item:
                    return item_path
                result = search(item_path, depth + 1)
                if result:
                    return result
        except Exception as e:
            logger.warning(f"搜索目录失败 {current_path}: {e}")
        return None

    return search(archive_root, 1)


def find_subfolder_local(parent_path: str, folder_name: str) -> Optional[str]:
    """在本地路径下查找子文件夹

    Args:
        parent_path: 父目录路径
        folder_name: 要查找的文件夹名

    Returns:
        子文件夹完整路径或 None
    """
    if not os.path.isdir(parent_path):
        return None

    target = os.path.join(parent_path, folder_name)
    if os.path.isdir(target):
        return target
    return None

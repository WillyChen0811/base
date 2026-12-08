"""Compatibility conflict detection for WebSubmit's existing upload RPC."""

import errno
import logging
from dataclasses import dataclass
from datetime import datetime
from typing import Dict, List, Optional

logger = logging.getLogger(__name__)


@dataclass
class FileConflict:
    """文件冲突信息"""
    local_path: str          # 本地文件完整路径
    remote_path: str         # 远程文件相对路径
    rel_path: str            # 相对于本地项目根的相对路径（用于同步时精确匹配跳过/覆盖）
    local_name: str          # 文件名
    conflict_type: str       # 冲突类型: 'identical'(同名同大小) | 'local_newer' | 'remote_newer'
    local_size: int          # 本地文件大小
    local_modified: str      # 本地修改时间 (ISO 格式)
    remote_size: Optional[int] = None      # 远程文件大小
    remote_modified: Optional[str] = None  # 远程修改时间 (ISO 格式)

    def to_dict(self) -> Dict:
        """转换为字典"""
        return {
            'local_path': self.local_path,
            'remote_path': self.remote_path,
            'rel_path': self.rel_path,
            'local_name': self.local_name,
            'conflict_type': self.conflict_type,
            'local_size': self.local_size,
            'local_modified': self.local_modified,
            'remote_size': self.remote_size,
            'remote_modified': self.remote_modified,
        }

class ConflictMixin:
    """冲突检测。混入方需要提供 `self.client`（SMB）。"""

    def detect_conflicts(
        self,
        local_items: List[Dict],
        remote_folder: str,
        remote_may_be_missing: bool = False,
    ) -> List[FileConflict]:
        """检测文件冲突

        比较本地文件列表和远程文件夹，返回存在冲突的文件。

        Args:
            local_items: 本地文件列表 (来自 list_local_contents)
            remote_folder: 远程目标文件夹路径
            remote_may_be_missing: 目标将在提交后新建，允许目标目录明确不存在。
                目标已存在时仍完整比对；其他读取错误照常抛出。

        Returns:
            冲突列表
        """
        conflicts = []

        # 获取远程文件夹内容
        remote_files = {}
        self._build_remote_file_map(
            remote_folder, remote_files, strict=True, missing_ok=remote_may_be_missing)

        # 检查每个本地文件
        for item in local_items:
            if item['is_dir']:
                continue  # 跳过目录

            rel_path = item['rel_path']
            remote_path = f"{remote_folder}/{rel_path}".replace("\\", "/")

            # 检查远程是否存在同名文件
            if rel_path in remote_files:
                remote_info = remote_files[rel_path]

                # 确定冲突类型：
                # 远程文件的 modified_at 实际是上次上传(写入)的时间，并非源文件真实
                # 修改时间，据此判断“谁更新”并不可靠。因此同名同大小一律视为“完全一致”；
                # 仅当大小不同时，才用修改时间粗略判断哪边较新。
                if item['size'] == remote_info.get('size'):
                    conflict_type = 'identical'
                else:
                    conflict_type = 'local_newer'  # 大小不同，默认倾向本地（归档是推本地）
                    local_time = datetime.fromisoformat(item['modified'])
                    remote_time_str = remote_info.get('modified_at')
                    if remote_time_str:
                        try:
                            remote_time = datetime.fromisoformat(remote_time_str)
                            if remote_time > local_time:
                                conflict_type = 'remote_newer'
                        except ValueError:
                            pass

                conflicts.append(FileConflict(
                    local_path=item['path'],
                    remote_path=remote_path,
                    rel_path=rel_path,
                    local_name=item['name'],
                    conflict_type=conflict_type,
                    local_size=item['size'],
                    local_modified=item['modified'],
                    remote_size=remote_info.get('size'),
                    remote_modified=remote_info.get('modified_at'),
                ))

        return conflicts

    def _build_remote_file_map(
        self,
        remote_folder: str,
        file_map: Dict,
        prefix: str = "",
        strict: bool = False,
        *,
        missing_ok: bool = False,
    ):
        """构建远程文件映射表

        递归获取远程文件夹内容，构建相对路径到文件信息的映射。

        Args:
            remote_folder: 远程文件夹路径
            file_map: 文件映射表（会被修改）
            prefix: 路径前缀（用于递归）
            strict: True 时任何一层列目录失败都抛出，不留一张残缺的表
            missing_ok: 允许本次调用的目录明确不存在，不传给递归子目录
        """
        try:
            items = self.client.list_dir(remote_folder)
        except Exception as e:
            if missing_ok and isinstance(e, OSError) and e.errno == errno.ENOENT:
                return
            if strict:
                raise
            logger.debug(f"列出远程目录失败 {remote_folder}: {e}")
            return

        for item in items:
            rel_path = f"{prefix}/{item['name']}" if prefix else item['name']

            if item['is_dir']:
                # 递归处理子目录
                sub_path = f"{remote_folder}/{item['name']}"
                self._build_remote_file_map(sub_path, file_map, rel_path, strict)
            else:
                file_map[rel_path] = item


def recheck_identical(conflicts, *, local_digest, remote_digest):
    """Recheck equal-size conflicts with digests supplied by the host."""
    out = []
    for conflict in conflicts:
        data = conflict.to_dict() if hasattr(conflict, "to_dict") else dict(conflict)
        if data.get("conflict_type") == "identical":
            try:
                if local_digest(data["local_path"]) == remote_digest(data["rel_path"]):
                    data["note"] = "MD5 一致"
                else:
                    data.update(conflict_type="local_newer", note="大小一样但 MD5 不同", md5_mismatch=True)
            except Exception as exc:
                data.update(conflict_type="local_newer", note=f"没能核对 MD5（{exc}）", md5_mismatch=True)
        out.append(data)
    return out

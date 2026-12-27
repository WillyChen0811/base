"""文件去重工具模块

基于文件内容的 MD5 Hash 进行重复文件检测和处理。

性能优化:
- 先按文件大小分组，只对同大小文件计算 Hash
- 8KB 分块读取，支持大文件
- 支持进度回调
"""
import os
import hashlib
import shutil
from dataclasses import dataclass, field
from typing import List, Dict, Optional, Callable, Set
from datetime import datetime

from bizcore.shared.archive_policy import is_history_path


@dataclass
class FileInfo:
    """文件信息"""
    path: str
    name: str
    size: int
    hash: str = ""
    modified_time: float = 0.0

    def to_dict(self) -> dict:
        return {
            "path": self.path,
            "name": self.name,
            "size": self.size,
            "hash": self.hash,
            "modified_time": self.modified_time
        }


@dataclass
class DuplicateGroup:
    """重复文件组"""
    hash: str
    files: List[FileInfo] = field(default_factory=list)
    suggested_keep: Optional[FileInfo] = None

    def to_dict(self) -> dict:
        return {
            "hash": self.hash,
            "files": [f.to_dict() for f in self.files],
            "suggested_keep": self.suggested_keep.to_dict() if self.suggested_keep else None
        }


@dataclass
class ScanOptions:
    """扫描选项"""
    recursive: bool = True
    min_size: int = 0  # 最小文件大小（字节）
    max_size: int = 0  # 最大文件大小（字节），0 表示不限制
    extensions: List[str] = field(default_factory=list)  # 扩展名过滤，空表示不限制
    exclude_dirs: List[str] = field(default_factory=list)  # 排除的目录名


@dataclass
class ScanResult:
    """扫描结果"""
    total_files: int = 0
    total_size: int = 0
    duplicate_groups: List[DuplicateGroup] = field(default_factory=list)
    duplicate_count: int = 0  # 重复文件数量（不含保留的）
    duplicate_size: int = 0  # 重复文件占用空间
    scan_time_ms: int = 0

    def to_dict(self) -> dict:
        return {
            "total_files": self.total_files,
            "total_size": self.total_size,
            "duplicate_groups": [g.to_dict() for g in self.duplicate_groups],
            "duplicate_count": self.duplicate_count,
            "duplicate_size": self.duplicate_size,
            "scan_time_ms": self.scan_time_ms
        }


@dataclass
class DedupResult:
    """去重操作结果"""
    success: bool = True
    processed_count: int = 0
    freed_size: int = 0
    failed_files: List[str] = field(default_factory=list)
    message: str = ""

    def to_dict(self) -> dict:
        return {
            "success": self.success,
            "processed_count": self.processed_count,
            "freed_size": self.freed_size,
            "failed_files": self.failed_files,
            "message": self.message
        }


# ==================== 核心函数 ====================

def calculate_file_hash(file_path: str, chunk_size: int = 8192) -> str:
    """
    分块计算文件 MD5 Hash

    Args:
        file_path: 文件路径
        chunk_size: 分块大小（默认 8KB）

    Returns:
        MD5 哈希值（十六进制字符串）
    """
    md5 = hashlib.md5()
    try:
        with open(file_path, 'rb') as f:
            while chunk := f.read(chunk_size):
                md5.update(chunk)
        return md5.hexdigest()
    except (IOError, OSError):
        return ""


def _should_include_file(file_path: str, file_name: str, file_size: int, options: ScanOptions) -> bool:
    """判断文件是否应该被包含在扫描中"""
    # 大小过滤
    if options.min_size > 0 and file_size < options.min_size:
        return False
    if options.max_size > 0 and file_size > options.max_size:
        return False

    # 扩展名过滤
    if options.extensions:
        ext = os.path.splitext(file_name)[1].lower()
        # 支持带点和不带点的扩展名
        normalized_exts = {e.lower().lstrip('.') for e in options.extensions}
        if ext.lstrip('.') not in normalized_exts:
            return False

    return True


def _select_file_to_keep(files: List[FileInfo]) -> FileInfo:
    """
    选择建议保留的文件

    策略：
    1. 优先保留路径最短的（通常是更顶层的目录）
    2. 路径相同时保留最早修改的
    """
    return min(files, key=lambda f: (len(f.path), f.modified_time))


def scan_directory(
    directory: str,
    options: Optional[ScanOptions] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None
) -> ScanResult:
    """
    扫描目录查找重复文件

    两阶段扫描优化：
    1. 第一阶段：遍历所有文件，按文件大小分组
    2. 第二阶段：只对同大小文件计算 Hash

    Args:
        directory: 要扫描的目录路径
        options: 扫描选项
        progress_callback: 进度回调函数 (current, total, current_file)

    Returns:
        ScanResult: 扫描结果
    """
    if options is None:
        options = ScanOptions()

    start_time = datetime.now()
    result = ScanResult()

    # 规范化路径
    directory = os.path.abspath(directory)
    if not os.path.isdir(directory):
        raise ValueError(f"目录不存在: {directory}")

    # 第一阶段：收集文件并按大小分组
    size_groups: Dict[int, List[FileInfo]] = {}
    exclude_dirs_set: Set[str] = set(options.exclude_dirs)

    def collect_files(dir_path: str):
        if is_history_path(dir_path):
            return
        try:
            entries = os.scandir(dir_path)
        except PermissionError:
            return

        for entry in entries:
            try:
                if is_history_path(entry.path):
                    continue
                if entry.is_dir(follow_symlinks=False):
                    if entry.name in exclude_dirs_set:
                        continue
                    if options.recursive:
                        collect_files(entry.path)
                elif entry.is_file(follow_symlinks=False):
                    stat = entry.stat()
                    file_size = stat.st_size

                    if not _should_include_file(entry.path, entry.name, file_size, options):
                        continue

                    file_info = FileInfo(
                        path=entry.path,
                        name=entry.name,
                        size=file_size,
                        modified_time=stat.st_mtime
                    )

                    if file_size not in size_groups:
                        size_groups[file_size] = []
                    size_groups[file_size].append(file_info)

                    result.total_files += 1
                    result.total_size += file_size
            except (OSError, PermissionError):
                continue

    collect_files(directory)

    # 过滤只有一个文件的大小组（不可能有重复）
    potential_duplicates = {size: files for size, files in size_groups.items() if len(files) > 1}

    # 第二阶段：计算 Hash 并查找重复
    hash_groups: Dict[str, List[FileInfo]] = {}

    files_to_hash = sum(len(files) for files in potential_duplicates.values())
    hashed_count = 0

    for size, files in potential_duplicates.items():
        for file_info in files:
            if progress_callback:
                progress_callback(hashed_count, files_to_hash, file_info.path)

            file_hash = calculate_file_hash(file_info.path)
            if file_hash:
                file_info.hash = file_hash
                # 使用 size+hash 作为组合键，确保唯一性
                key = f"{size}:{file_hash}"
                if key not in hash_groups:
                    hash_groups[key] = []
                hash_groups[key].append(file_info)

            hashed_count += 1

    # 构建重复文件组
    for key, files in hash_groups.items():
        if len(files) > 1:
            suggested_keep = _select_file_to_keep(files)
            group = DuplicateGroup(
                hash=files[0].hash,
                files=files,
                suggested_keep=suggested_keep
            )
            result.duplicate_groups.append(group)

            # 统计（不含建议保留的文件）
            for f in files:
                if f.path != suggested_keep.path:
                    result.duplicate_count += 1
                    result.duplicate_size += f.size

    # 按重复文件大小降序排序
    result.duplicate_groups.sort(key=lambda g: sum(f.size for f in g.files), reverse=True)

    end_time = datetime.now()
    result.scan_time_ms = int((end_time - start_time).total_seconds() * 1000)

    return result


def delete_duplicates(
    files_to_delete: List[str],
    progress_callback: Optional[Callable[[int, int, str], None]] = None
) -> DedupResult:
    """
    删除重复文件

    Args:
        files_to_delete: 要删除的文件路径列表
        progress_callback: 进度回调函数 (current, total, current_file)

    Returns:
        DedupResult: 操作结果
    """
    result = DedupResult()
    total = len(files_to_delete)

    protected = [path for path in files_to_delete if is_history_path(path)]
    if protected:
        result.success = False
        result.failed_files.extend(
            f"{path}: 历史版本受保护，不能删除" for path in protected
        )
        result.message = "包含受保护的历史版本，没有删除任何文件"
        return result

    for i, file_path in enumerate(files_to_delete):
        if progress_callback:
            progress_callback(i, total, file_path)

        try:
            if os.path.exists(file_path):
                file_size = os.path.getsize(file_path)
                os.remove(file_path)
                result.processed_count += 1
                result.freed_size += file_size
        except (OSError, PermissionError) as e:
            result.failed_files.append(f"{file_path}: {str(e)}")

    if result.failed_files:
        result.success = False
        result.message = f"删除了 {result.processed_count} 个文件，{len(result.failed_files)} 个失败"
    else:
        result.message = f"成功删除 {result.processed_count} 个文件，释放 {_format_size(result.freed_size)}"

    return result


def move_duplicates(
    files_to_move: List[str],
    target_dir: str,
    preserve_structure: bool = False,
    base_dir: Optional[str] = None,
    progress_callback: Optional[Callable[[int, int, str], None]] = None
) -> DedupResult:
    """
    移动重复文件到指定目录

    Args:
        files_to_move: 要移动的文件路径列表
        target_dir: 目标目录
        preserve_structure: 是否保留目录结构
        base_dir: 基准目录（保留结构时使用）
        progress_callback: 进度回调函数 (current, total, current_file)

    Returns:
        DedupResult: 操作结果
    """
    result = DedupResult()
    total = len(files_to_move)

    protected = [path for path in files_to_move if is_history_path(path)]
    if protected or is_history_path(target_dir):
        result.success = False
        result.failed_files.extend(
            f"{path}: 历史版本受保护，不能移动" for path in protected
        )
        if is_history_path(target_dir):
            result.failed_files.append(f"{target_dir}: 历史版本受保护，不能作为移动目标")
        result.message = "历史版本目录受保护，没有移动任何文件"
        return result

    # 确保目标目录存在
    os.makedirs(target_dir, exist_ok=True)

    for i, file_path in enumerate(files_to_move):
        if progress_callback:
            progress_callback(i, total, file_path)

        try:
            if not os.path.exists(file_path):
                continue

            file_size = os.path.getsize(file_path)

            if preserve_structure and base_dir:
                # 保留相对目录结构
                rel_path = os.path.relpath(file_path, base_dir)
                dest_path = os.path.join(target_dir, rel_path)
                os.makedirs(os.path.dirname(dest_path), exist_ok=True)
            else:
                # 直接移动到目标目录
                file_name = os.path.basename(file_path)
                dest_path = os.path.join(target_dir, file_name)

                # 处理同名文件
                if os.path.exists(dest_path):
                    name, ext = os.path.splitext(file_name)
                    counter = 1
                    while os.path.exists(dest_path):
                        dest_path = os.path.join(target_dir, f"{name}_{counter}{ext}")
                        counter += 1

            shutil.move(file_path, dest_path)
            result.processed_count += 1
            result.freed_size += file_size

        except (OSError, PermissionError, shutil.Error) as e:
            result.failed_files.append(f"{file_path}: {str(e)}")

    if result.failed_files:
        result.success = False
        result.message = f"移动了 {result.processed_count} 个文件，{len(result.failed_files)} 个失败"
    else:
        result.message = f"成功移动 {result.processed_count} 个文件到 {target_dir}"

    return result


def _format_size(size_bytes: int) -> str:
    """格式化文件大小"""
    if size_bytes < 1024:
        return f"{size_bytes} B"
    elif size_bytes < 1024 * 1024:
        return f"{size_bytes / 1024:.1f} KB"
    elif size_bytes < 1024 * 1024 * 1024:
        return f"{size_bytes / 1024 / 1024:.1f} MB"
    else:
        return f"{size_bytes / 1024 / 1024 / 1024:.2f} GB"

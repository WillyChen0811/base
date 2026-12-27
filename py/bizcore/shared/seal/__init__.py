"""封盘功能模块

提供视频音频无损分离和打包功能。
"""

import os
import shutil
import tempfile
from typing import Optional, Callable, List

from bizcore.shared.seal.constants import VIDEO_ENV_DIR_NAME
from bizcore.shared.seal.extractor import (
    process_directory, is_video_file,
    get_all_audio_streams, check_xattr_audio_marker,
    check_tools_availability
)
from bizcore.shared.seal.packer import pack_main_zip, pack_audio_zip
from bizcore.shared.seal.reporter import generate_report


def _count_files_recursive(directory: str) -> tuple:
    """递归统计目录下的文件和视频数量

    Returns:
        (total_file_count, video_count)
    """
    file_count = 0
    video_count = 0
    for root, dirs, files in os.walk(directory):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        for f in files:
            if f.startswith('.'):
                continue
            file_count += 1
            if is_video_file(f):
                video_count += 1
    return file_count, video_count


def pre_scan_videos(video_dir: str) -> dict:
    """预扫描视频目录，返回音频检测结果

    检测所有视频文件的音频流信息，结合 xattr 检测结果。

    Args:
        video_dir: 视频目录路径

    Returns:
        {
            'video_count': int,  # 视频总数
            'tools_status': {...},  # 工具可用性状态
            'videos_with_audio': [
                {
                    'path': str,  # 完整路径
                    'rel_path': str,  # 相对路径
                    'audio_streams': [{'index': int, 'codec': str}, ...],
                    'codecs': [str, ...]  # 所有音频编码列表
                },
                ...
            ],
            'videos_without_audio': [
                {
                    'path': str,
                    'rel_path': str,
                    'xattr_hint': bool or None,  # xattr 检测结果
                    'ffprobe_error': str or None  # ffprobe 错误信息
                },
                ...
            ],
            'scan_errors': [
                {
                    'path': str,
                    'rel_path': str,
                    'error': str
                },
                ...
            ]
        }
    """
    # 检测工具可用性
    tools_status = check_tools_availability()

    result = {
        'video_count': 0,
        'tools_status': tools_status,
        'videos_with_audio': [],
        'videos_without_audio': [],
        'scan_errors': []
    }

    if not os.path.isdir(video_dir):
        return result

    # 收集所有视频文件
    video_files = []
    for root, dirs, files in os.walk(video_dir):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        rel_dir = os.path.relpath(root, video_dir)
        if rel_dir == '.':
            rel_dir = ''

        for filename in files:
            if filename.startswith('.'):
                continue
            if not is_video_file(filename):
                continue

            file_path = os.path.join(root, filename)
            rel_path = os.path.join(rel_dir, filename) if rel_dir else filename
            video_files.append((file_path, rel_path))

    result['video_count'] = len(video_files)

    # 检测每个视频的音频流
    for file_path, rel_path in video_files:
        audio_streams, error = get_all_audio_streams(file_path)

        if error:
            # ffprobe 检测失败，记录错误但也检查 xattr
            xattr_hint = check_xattr_audio_marker(file_path)
            result['scan_errors'].append({
                'path': file_path,
                'rel_path': rel_path,
                'error': error,
                'xattr_hint': xattr_hint
            })
            continue

        if audio_streams:
            # 有音频流
            codecs = [s['codec'] for s in audio_streams]
            result['videos_with_audio'].append({
                'path': file_path,
                'rel_path': rel_path,
                'audio_streams': audio_streams,
                'codecs': codecs
            })
        else:
            # 无音频流，检查 xattr 辅助判断
            xattr_hint = check_xattr_audio_marker(file_path)
            result['videos_without_audio'].append({
                'path': file_path,
                'rel_path': rel_path,
                'xattr_hint': xattr_hint,
                'ffprobe_error': None
            })

    return result


def seal_project(
    project_path: str,
    project_code: str,
    source_video_dir: Optional[str] = None,
    progress_callback: Optional[Callable[[str, int, int], None]] = None,
    force_extract_paths: Optional[List[str]] = None
) -> dict:
    """执行项目封盘

    Args:
        project_path: 项目目录路径（输出目录）
        project_code: 项目编号
        source_video_dir: 源视频目录（可选，用于从归档挂载路径读取）
        progress_callback: 进度回调 callback(stage, current, total)
            - stage: 'scan' | 'extract' | 'pack_main' | 'pack_audio' | 'report'
            - current: 当前进度
            - total: 总数
        force_extract_paths: 强制尝试分离的视频路径列表（即使检测无音频）

    Returns:
        {
            'success': bool,
            'message': str,
            'main_zip': 主ZIP路径,
            'audio_zip': 音频ZIP路径（无音频时为None）,
            'report': 报告路径,
            'video_count': 处理视频数,
            'failed_count': 失败数,
            'file_count': 总文件数,
            'source': 'local' 或 'remote'
        }
    """
    def notify(stage: str, current: int, total: int):
        if progress_callback:
            progress_callback(stage, current, total)

    # 确定视频源目录
    if source_video_dir:
        video_env_dir = source_video_dir
        source_type = 'remote'
    else:
        video_env_dir = os.path.join(project_path, VIDEO_ENV_DIR_NAME)
        source_type = 'local'

    if not os.path.isdir(video_env_dir):
        return {
            'success': False,
            'message': f'未找到 {VIDEO_ENV_DIR_NAME} 目录'
        }

    # 阶段1：统计文件
    notify('scan', 0, 1)
    file_count, video_count = _count_files_recursive(video_env_dir)
    notify('scan', 1, 1)

    if file_count == 0:
        return {
            'success': False,
            'message': f'{VIDEO_ENV_DIR_NAME} 目录为空'
        }

    # 创建临时目录
    temp_dir = tempfile.mkdtemp(prefix='seal_')
    audio_temp_dir = os.path.join(temp_dir, 'audio')
    video_temp_dir = os.path.join(temp_dir, 'video')

    try:
        # 阶段2：处理视频（递归处理所有层级）
        def extract_progress(current, total):
            notify('extract', current, total)

        results = process_directory(
            video_env_dir, audio_temp_dir, video_temp_dir,
            progress_callback=extract_progress,
            force_extract_paths=force_extract_paths
        )

        # 构建视频替换映射：{原始相对路径: 分离后的视频完整路径}
        video_replacements = {}
        for r in results:
            if r['video_file'] and r['rel_path']:
                video_replacements[r['rel_path']] = r['video_file']

        # 收集音频文件（保持目录结构）
        audio_files = []
        for r in results:
            if r['audio_file'] and r['audio_rel_path']:
                audio_files.append({
                    'path': r['audio_file'],
                    'rel_path': r['audio_rel_path']
                })

        # 输出路径
        main_zip_path = os.path.join(project_path, f'{project_code}.zip')
        audio_zip_path = os.path.join(project_path, f'{project_code}音频.zip')

        # 阶段3：打包主ZIP（用分离后的视频替换原始视频）
        notify('pack_main', 0, 1)
        main_count = pack_main_zip(video_env_dir, main_zip_path, video_replacements)
        notify('pack_main', 1, 1)

        # 阶段4：打包音频ZIP（保持目录结构）
        audio_count = 0
        if audio_files:
            notify('pack_audio', 0, 1)
            audio_count = pack_audio_zip(audio_files, audio_zip_path)
            notify('pack_audio', 1, 1)
        else:
            audio_zip_path = None  # 无音频时不生成音频包

        # 阶段5：生成报告
        notify('report', 0, 1)
        report_path = generate_report(
            project_code, project_path, main_zip_path, audio_zip_path,
            results, main_count, audio_count
        )
        notify('report', 1, 1)

        failed_count = sum(1 for r in results if not r['success'])

        return {
            'success': True,
            'message': '封盘完成' if video_count > 0 else '封盘完成（无视频文件）',
            'main_zip': main_zip_path,
            'audio_zip': audio_zip_path,
            'report': report_path,
            'video_count': len(results),
            'failed_count': failed_count,
            'file_count': file_count,
            'source': source_type
        }

    finally:
        # 清理临时目录
        shutil.rmtree(temp_dir, ignore_errors=True)


__all__ = ['seal_project', 'pre_scan_videos', 'VIDEO_ENV_DIR_NAME', 'get_task_manager']

from bizcore.shared.seal.task_manager import get_task_manager

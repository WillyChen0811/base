"""封盘报告生成"""

import os
import hashlib
from datetime import datetime
from typing import List

from .constants import SEAL_REPORT_SUFFIX
from .extractor import check_tools_availability


def calculate_md5(file_path: str) -> str:
    """计算文件MD5"""
    md5 = hashlib.md5()
    with open(file_path, 'rb') as f:
        for chunk in iter(lambda: f.read(8192), b''):
            md5.update(chunk)
    return md5.hexdigest()


def generate_report(
    project_code: str,
    output_dir: str,
    main_zip_path: str,
    audio_zip_path: str,
    process_results: List[dict],
    main_zip_count: int,
    audio_zip_count: int
) -> str:
    """生成封盘报告

    Args:
        project_code: 项目编号
        output_dir: 报告输出目录
        main_zip_path: 主ZIP路径
        audio_zip_path: 音频ZIP路径
        process_results: 视频处理结果列表
        main_zip_count: 主ZIP文件数量
        audio_zip_count: 音频ZIP文件数量

    Returns:
        报告文件路径
    """
    report_path = os.path.join(output_dir, project_code + SEAL_REPORT_SUFFIX)

    # 检测工具可用性
    tools_status = check_tools_availability()

    # 统计
    success_count = sum(1 for r in process_results if r['success'])
    failed_results = [r for r in process_results if not r['success']]
    no_audio_count = sum(1 for r in process_results if r.get('no_audio'))
    force_extracted_count = sum(1 for r in process_results if r.get('force_extracted'))

    # 计算MD5
    main_zip_md5 = calculate_md5(main_zip_path) if os.path.exists(main_zip_path) else '文件不存在'

    lines = [
        f'封盘报告 - {project_code}',
        '=' * 50,
        f'生成时间: {datetime.now().strftime("%Y-%m-%d %H:%M:%S")}',
        '',
        '一、环境检测',
        '-' * 30,
    ]

    # 工具可用性报告
    all_tools_ok = True
    for tool_name, status in tools_status.items():
        if status['available']:
            lines.append(f'  {tool_name}: 可用 ({status["path"]})')
        else:
            all_tools_ok = False
            lines.append(f'  {tool_name}: 不可用 - {status["error"]}')

    if not all_tools_ok:
        lines.extend([
            '',
            '  [警告] 部分工具不可用，可能影响音视频分离功能！',
            '  建议安装 ffmpeg: brew install ffmpeg',
        ])

    lines.extend([
        '',
        '二、打包文件',
        '-' * 30,
        f'主包: {os.path.basename(main_zip_path)}',
        f'  文件数: {main_zip_count}',
        f'  MD5: {main_zip_md5}',
        '',
    ])

    # 音频包（可能为空）
    if audio_zip_path and os.path.exists(audio_zip_path):
        audio_zip_md5 = calculate_md5(audio_zip_path)
        lines.extend([
            f'音频包: {os.path.basename(audio_zip_path)}',
            f'  文件数: {audio_zip_count}',
            f'  MD5: {audio_zip_md5}',
            '',
        ])
    else:
        lines.extend([
            '音频包: 无（未分离出音频文件）',
            '',
        ])

    lines.extend([
        '三、视频处理统计',
        '-' * 30,
        f'总计: {len(process_results)} 个视频',
        f'成功: {success_count} 个',
        f'无音频流: {no_audio_count} 个',
        f'失败: {len(failed_results)} 个',
    ])

    if force_extracted_count > 0:
        lines.append(f'强制分离: {force_extracted_count} 个')

    # 无音频文件列表
    no_audio_results = [r for r in process_results if r.get('no_audio')]
    if no_audio_results:
        lines.extend([
            '',
            '四、无音频流文件列表',
            '-' * 30,
        ])
        for r in no_audio_results:
            display_name = r.get('rel_path') or os.path.basename(r["source"])
            force_tag = ' [已强制分离]' if r.get('force_extracted') else ''
            lines.append(f'  - {display_name}{force_tag}')

    if failed_results:
        section_num = '五' if no_audio_results else '四'
        lines.extend([
            '',
            f'{section_num}、处理失败列表',
            '-' * 30,
        ])
        for r in failed_results:
            # 显示相对路径（如果有）或文件名
            display_name = r.get('rel_path') or os.path.basename(r["source"])
            lines.append(f'  - {display_name}')
            lines.append(f'    原因: {r.get("error", "未知错误")}')

    lines.extend(['', '=' * 50, '封盘完成'])

    with open(report_path, 'w', encoding='utf-8') as f:
        f.write('\n'.join(lines))

    return report_path

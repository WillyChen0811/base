"""ZIP打包逻辑"""

import os
import zipfile
from typing import List, Dict, Set


def pack_main_zip(
    source_dir: str,
    output_path: str,
    video_replacements: Dict[str, str],
    exclude_rel_paths: Set[str] = None
) -> int:
    """打包主ZIP（用分离后的无音频视频替换原始视频，保持目录结构）

    Args:
        source_dir: 源目录（2-视频+环境）
        output_path: 输出ZIP路径
        video_replacements: {相对路径: 分离后的视频完整路径} 映射
        exclude_rel_paths: 需要排除的相对路径集合（分离失败的视频，原样打包）

    Returns:
        打包的文件数量
    """
    video_replacements = video_replacements or {}
    exclude_rel_paths = exclude_rel_paths or set()
    count = 0

    with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for root, dirs, files in os.walk(source_dir):
            # 跳过隐藏目录
            dirs[:] = [d for d in dirs if not d.startswith('.')]

            for filename in files:
                if filename.startswith('.'):  # 跳过隐藏文件
                    continue

                file_path = os.path.join(root, filename)
                rel_path = os.path.relpath(file_path, source_dir)

                # 检查是否需要用分离后的视频替换
                if rel_path in video_replacements:
                    replacement_path = video_replacements[rel_path]
                    if os.path.exists(replacement_path):
                        zf.write(replacement_path, rel_path)
                        count += 1
                    continue

                # 排除的文件（分离失败的视频等情况）跳过
                if rel_path in exclude_rel_paths:
                    continue

                # 其他文件原样打包
                zf.write(file_path, rel_path)
                count += 1

    return count


def pack_audio_zip(audio_files: List[Dict[str, str]], output_path: str) -> int:
    """打包音频ZIP，保持目录结构

    Args:
        audio_files: 音频文件列表，每项包含 {'path': 完整路径, 'rel_path': 相对路径}
        output_path: 输出ZIP路径

    Returns:
        打包的文件数量
    """
    count = 0

    with zipfile.ZipFile(output_path, 'w', zipfile.ZIP_DEFLATED) as zf:
        for audio_info in audio_files:
            audio_path = audio_info['path']
            rel_path = audio_info['rel_path']
            if os.path.exists(audio_path):
                zf.write(audio_path, rel_path)
                count += 1

    return count

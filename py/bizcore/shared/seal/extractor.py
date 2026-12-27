"""音视频分离逻辑"""

import os
import shutil
import subprocess
import json
import platform
from typing import Tuple, Optional, List, Callable

from .constants import VIDEO_EXTENSIONS, AUDIO_CODEC_TO_EXT, DEFAULT_AUDIO_EXT

# ffmpeg/ffprobe 常见安装路径
_FFMPEG_SEARCH_PATHS = [
    '/opt/homebrew/bin',      # macOS Apple Silicon (Homebrew)
    '/usr/local/bin',         # macOS Intel (Homebrew)
    '/usr/bin',               # Linux 系统目录
    '/opt/local/bin',         # MacPorts
]

# 缓存找到的路径
_ffprobe_path: Optional[str] = None
_ffmpeg_path: Optional[str] = None


def _find_executable(name: str) -> Optional[str]:
    """查找可执行文件路径"""
    # 先尝试 PATH 中查找
    path = shutil.which(name)
    if path:
        return path

    # 尝试常见路径
    for search_path in _FFMPEG_SEARCH_PATHS:
        candidate = os.path.join(search_path, name)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK):
            return candidate

    return None


def get_ffprobe_path() -> str:
    """获取 ffprobe 路径"""
    global _ffprobe_path
    if _ffprobe_path is None:
        _ffprobe_path = _find_executable('ffprobe')
    if _ffprobe_path is None:
        raise FileNotFoundError('未找到 ffprobe，请安装 ffmpeg')
    return _ffprobe_path


def get_ffmpeg_path() -> str:
    """获取 ffmpeg 路径"""
    global _ffmpeg_path
    if _ffmpeg_path is None:
        _ffmpeg_path = _find_executable('ffmpeg')
    if _ffmpeg_path is None:
        raise FileNotFoundError('未找到 ffmpeg，请安装 ffmpeg')
    return _ffmpeg_path


def is_video_file(filename: str) -> bool:
    """判断是否为支持的视频文件"""
    ext = os.path.splitext(filename)[1].lower()
    return ext in VIDEO_EXTENSIONS


def check_tools_availability() -> dict:
    """检测音视频处理工具的可用性

    Returns:
        {
            'ffprobe': {'available': bool, 'path': str or None, 'error': str or None},
            'ffmpeg': {'available': bool, 'path': str or None, 'error': str or None},
            'mdls': {'available': bool, 'path': str or None, 'error': str or None},
        }
    """
    result = {}

    # 检测 ffprobe
    try:
        path = get_ffprobe_path()
        result['ffprobe'] = {'available': True, 'path': path, 'error': None}
    except FileNotFoundError as e:
        result['ffprobe'] = {'available': False, 'path': None, 'error': str(e)}

    # 检测 ffmpeg
    try:
        path = get_ffmpeg_path()
        result['ffmpeg'] = {'available': True, 'path': path, 'error': None}
    except FileNotFoundError as e:
        result['ffmpeg'] = {'available': False, 'path': None, 'error': str(e)}

    # 检测 mdls (macOS Spotlight 元数据工具)
    if platform.system() == 'Darwin':
        mdls_path = shutil.which('mdls')
        if mdls_path:
            result['mdls'] = {'available': True, 'path': mdls_path, 'error': None}
        else:
            result['mdls'] = {'available': False, 'path': None, 'error': 'mdls 未找到（macOS 系统工具）'}
    else:
        result['mdls'] = {'available': False, 'path': None, 'error': '仅 macOS 支持'}

    return result


def get_all_audio_streams(video_path: str) -> Tuple[List[dict], Optional[str]]:
    """获取视频文件的所有音频流信息

    使用两种方式检测：
    1. 先用 -select_streams a 选择音频流
    2. 如果没找到，再获取所有流并按 codec_type 过滤

    Returns:
        ([{'index': 0, 'codec': 'aac'}, ...], None) - 有音频流
        ([], None) - 无音频流
        ([], '错误信息') - 检测失败
    """
    try:
        ffprobe = get_ffprobe_path()

        # 方法1：使用 -select_streams a 选择音频流
        result = subprocess.run(
            [
                ffprobe, '-v', 'quiet', '-select_streams', 'a',
                '-show_entries', 'stream=index,codec_name', '-of', 'json', video_path
            ],
            capture_output=True, text=True, timeout=30
        )

        if result.returncode == 0:
            data = json.loads(result.stdout)
            streams = data.get('streams', [])
            if streams:
                audio_streams = []
                for stream in streams:
                    audio_streams.append({
                        'index': stream.get('index', 0),
                        'codec': stream.get('codec_name', 'unknown')
                    })
                return audio_streams, None

        # 方法2：获取所有流，按 codec_type 过滤音频
        result2 = subprocess.run(
            [
                ffprobe, '-v', 'quiet',
                '-show_entries', 'stream=index,codec_name,codec_type', '-of', 'json', video_path
            ],
            capture_output=True, text=True, timeout=30
        )

        if result2.returncode != 0:
            return [], f'ffprobe失败: {result2.stderr}'

        data = json.loads(result2.stdout)
        streams = data.get('streams', [])
        audio_streams = []
        for stream in streams:
            # 检查 codec_type 是否为 audio
            if stream.get('codec_type') == 'audio':
                audio_streams.append({
                    'index': stream.get('index', 0),
                    'codec': stream.get('codec_name', 'unknown')
                })

        return audio_streams, None

    except FileNotFoundError as e:
        return [], str(e)
    except subprocess.TimeoutExpired:
        return [], 'ffprobe超时'
    except Exception as e:
        return [], str(e)


def check_xattr_audio_marker(video_path: str) -> Optional[bool]:
    """检查文件的 Spotlight 元数据中的音频标记（macOS）

    通过 macOS 的 Spotlight 元数据（mdls）判断文件是否包含音频。
    检查的属性：
    - kMDItemAudioBitRate
    - kMDItemAudioChannelCount

    Returns:
        True: 有音频标记
        False: 明确无音频标记（属性存在但值为 null 或 0）
        None: 无法确定（非 macOS 或查询失败）
    """
    if platform.system() != 'Darwin':
        return None

    try:
        # 使用 mdls 命令读取 Spotlight 元数据
        result = subprocess.run(
            ['mdls', '-name', 'kMDItemAudioBitRate', '-name', 'kMDItemAudioChannelCount', video_path],
            capture_output=True, text=True, timeout=5
        )
        if result.returncode != 0:
            return None

        output = result.stdout
        # 检查是否有有效的音频属性值
        # mdls 输出格式: kMDItemAudioBitRate = 126
        # 如果没有值: kMDItemAudioBitRate = (null)
        lines = output.strip().split('\n')
        for line in lines:
            if '=' in line:
                key, value = line.split('=', 1)
                value = value.strip()
                # 如果有非空、非 null、非 0 的值，说明有音频
                if value and value != '(null)' and value != '0':
                    return True

        # 所有属性都是 null 或 0，明确无音频
        return False

    except subprocess.TimeoutExpired:
        return None
    except Exception:
        return None


def get_audio_codec(video_path: str) -> Tuple[Optional[str], Optional[str]]:
    """获取视频文件的音频编码格式

    Returns:
        (音频编码名称, 错误信息)
        - 有音频: ('aac', None)
        - 无音频流: (None, None)
        - 检测失败: (None, '错误信息')
    """
    # 使用 get_all_audio_streams 获取所有音频流，返回第一条的编码
    streams, error = get_all_audio_streams(video_path)
    if error:
        return None, error
    if streams:
        return streams[0].get('codec'), None
    return None, None  # 无音频流


def get_audio_extension(codec: str) -> str:
    """根据音频编码获取文件扩展名"""
    if codec:
        return AUDIO_CODEC_TO_EXT.get(codec, DEFAULT_AUDIO_EXT)
    return DEFAULT_AUDIO_EXT


def extract_audio_and_video(
    video_path: str,
    audio_output: str,
    video_output: str
) -> Tuple[bool, Optional[str], Optional[str], str]:
    """单次读取源文件，同时提取音频和视频（无损）

    使用 ffmpeg 多输出功能，只读取一次源文件，同时生成音频和视频文件。
    这比分别调用两次 ffmpeg 快得多，尤其是源文件在网络存储上时。

    Args:
        video_path: 源视频路径
        audio_output: 音频输出路径
        video_output: 视频输出路径

    Returns:
        (成功标志, 音频路径或None, 视频路径或None, 错误信息)
    """
    try:
        ffmpeg = get_ffmpeg_path()
        # 单命令同时输出音频和视频，只读取一次源文件
        result = subprocess.run(
            [
                ffmpeg, '-y', '-i', video_path,
                '-c:v', 'copy', '-an', video_output,  # 视频输出（无音频）
                '-vn', '-c:a', 'copy', audio_output   # 音频输出（无视频）
            ],
            capture_output=True, text=True, timeout=600
        )
        if result.returncode != 0:
            return False, None, None, result.stderr
        return True, audio_output, video_output, ''
    except FileNotFoundError as e:
        return False, None, None, str(e)
    except subprocess.TimeoutExpired:
        return False, None, None, '分离音视频超时'
    except Exception as e:
        return False, None, None, str(e)


def process_directory(
    source_dir: str,
    audio_dir: str,
    video_dir: str,
    progress_callback: Optional[Callable[[int, int], None]] = None,
    force_extract_paths: Optional[List[str]] = None
) -> List[dict]:
    """递归处理目录下所有视频文件，保持目录结构

    Args:
        source_dir: 源目录（2-视频+环境）
        audio_dir: 音频输出目录
        video_dir: 视频输出目录（用于存放无音频视频）
        progress_callback: 进度回调 callback(current, total)
        force_extract_paths: 强制尝试分离的视频路径列表（相对路径或完整路径）

    Returns:
        处理结果列表，每个结果包含 rel_path（相对路径）用于保持目录结构
    """
    os.makedirs(audio_dir, exist_ok=True)
    os.makedirs(video_dir, exist_ok=True)

    # 转换强制分离路径为集合，便于快速查找
    force_set = set()
    if force_extract_paths:
        for p in force_extract_paths:
            force_set.add(p)
            # 如果是完整路径，也加入相对路径部分
            if os.path.isabs(p) and p.startswith(source_dir):
                rel = os.path.relpath(p, source_dir)
                force_set.add(rel)

    # 先收集所有视频文件
    video_files = []
    for root, dirs, files in os.walk(source_dir):
        dirs[:] = [d for d in dirs if not d.startswith('.')]
        rel_dir = os.path.relpath(root, source_dir)
        if rel_dir == '.':
            rel_dir = ''

        for filename in files:
            if filename.startswith('.'):
                continue
            if not is_video_file(filename):
                continue

            file_path = os.path.join(root, filename)
            rel_path = os.path.join(rel_dir, filename) if rel_dir else filename
            video_files.append((file_path, rel_path, rel_dir))

    total = len(video_files)
    results = []

    for idx, (file_path, rel_path, rel_dir) in enumerate(video_files):
        # 创建对应的子目录
        if rel_dir:
            os.makedirs(os.path.join(audio_dir, rel_dir), exist_ok=True)
            os.makedirs(os.path.join(video_dir, rel_dir), exist_ok=True)

        # 检查是否需要强制分离
        force_extract = file_path in force_set or rel_path in force_set

        result = process_video_with_relpath(
            file_path, audio_dir, video_dir, rel_path,
            force_extract=force_extract
        )
        results.append(result)

        if progress_callback:
            progress_callback(idx + 1, total)

    return results


def process_video_with_relpath(
    video_path: str,
    audio_dir: str,
    video_dir: str,
    rel_path: str,
    force_extract: bool = False
) -> dict:
    """处理单个视频文件，分离音视频，保持相对路径结构

    使用单次读取优化：只读取源文件一次，同时输出音频和视频。

    处理策略：
    1. 先用 ffprobe 检测音频编码
    2. 如果 ffprobe 失败，直接尝试 ffmpeg 分离
    3. 如果 ffmpeg 也失败，标记为无音频，原样打包
    4. 如果 force_extract=True，即使检测无音频也尝试分离

    Args:
        video_path: 源视频完整路径
        audio_dir: 音频输出根目录
        video_dir: 视频输出根目录
        rel_path: 相对于源目录的路径（用于保持目录结构）
        force_extract: 强制尝试分离（即使检测无音频）

    Returns:
        处理结果字典，包含 rel_path
    """
    name_without_ext = os.path.splitext(rel_path)[0]
    video_ext = os.path.splitext(rel_path)[1]

    result = {
        'source': video_path,
        'rel_path': rel_path,
        'success': False,
        'audio_file': None,
        'video_file': None,
        'audio_rel_path': None,
        'video_rel_path': None,
        'error': None,
        'no_audio': False,
        'force_extracted': force_extract  # 记录是否强制分离
    }

    # 检测音频编码（ffprobe 只读取文件头，很快）
    audio_codec, detect_error = get_audio_codec(video_path)

    if detect_error:
        # ffprobe 失败，直接尝试 ffmpeg 分离（使用默认音频扩展名）
        audio_ext = DEFAULT_AUDIO_EXT
        audio_rel_path = name_without_ext + audio_ext
        video_rel_path = name_without_ext + video_ext

        audio_output = os.path.join(audio_dir, audio_rel_path)
        video_output = os.path.join(video_dir, video_rel_path)

        success, audio_path, video_path_out, error = extract_audio_and_video(
            video_path, audio_output, video_output
        )

        if not success:
            # ffmpeg 也失败，标记为无音频，原样打包
            for path in [audio_output, video_output]:
                if os.path.exists(path):
                    os.remove(path)
            result['no_audio'] = True
            result['success'] = True
            return result

        result['audio_file'] = audio_path
        result['audio_rel_path'] = audio_rel_path
        result['video_file'] = video_path_out
        result['video_rel_path'] = video_rel_path
        result['success'] = True
        return result

    if audio_codec is None:
        if force_extract:
            # 强制尝试分离（用户选择尝试）
            audio_ext = DEFAULT_AUDIO_EXT
            audio_rel_path = name_without_ext + audio_ext
            video_rel_path = name_without_ext + video_ext

            audio_output = os.path.join(audio_dir, audio_rel_path)
            video_output = os.path.join(video_dir, video_rel_path)

            success, audio_path, video_path_out, error = extract_audio_and_video(
                video_path, audio_output, video_output
            )

            if not success:
                # ffmpeg 也失败，标记为无音频，原样打包
                for path in [audio_output, video_output]:
                    if os.path.exists(path):
                        os.remove(path)
                result['no_audio'] = True
                result['success'] = True
                return result

            result['audio_file'] = audio_path
            result['audio_rel_path'] = audio_rel_path
            result['video_file'] = video_path_out
            result['video_rel_path'] = video_rel_path
            result['success'] = True
            return result
        else:
            # 无音频流，跳过处理，原样打包
            result['no_audio'] = True
            result['success'] = True
            return result

    # 确定音频扩展名和输出路径
    audio_ext = get_audio_extension(audio_codec)
    audio_rel_path = name_without_ext + audio_ext
    video_rel_path = name_without_ext + video_ext

    audio_output = os.path.join(audio_dir, audio_rel_path)
    video_output = os.path.join(video_dir, video_rel_path)

    # 单次读取，同时提取音频和视频
    success, audio_path, video_path_out, error = extract_audio_and_video(
        video_path, audio_output, video_output
    )

    if not success:
        result['error'] = f'分离音视频失败: {error}'
        # 清理可能生成的部分文件
        for path in [audio_output, video_output]:
            if os.path.exists(path):
                os.remove(path)
        return result

    result['audio_file'] = audio_path
    result['audio_rel_path'] = audio_rel_path
    result['video_file'] = video_path_out
    result['video_rel_path'] = video_rel_path
    result['success'] = True
    return result

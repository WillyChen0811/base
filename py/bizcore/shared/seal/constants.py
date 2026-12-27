"""封盘功能常量"""

# 支持无损分离的视频容器格式
VIDEO_EXTENSIONS = {
    '.mp4', '.mov', '.mkv', '.avi', '.webm', '.flv', '.wmv', '.m4v', '.ts', '.mts'
}

# 常见音频编码对应的文件扩展名
AUDIO_CODEC_TO_EXT = {
    'aac': '.aac',
    'mp3': '.mp3',
    'ac3': '.ac3',
    'eac3': '.eac3',
    'dts': '.dts',
    'flac': '.flac',
    'opus': '.opus',
    'vorbis': '.ogg',
    'pcm_s16le': '.wav',
    'pcm_s24le': '.wav',
    'pcm_s32le': '.wav',
    'alac': '.m4a',
}

# 默认音频扩展名（无法识别编码时使用）
DEFAULT_AUDIO_EXT = '.aac'

# 视频+环境目录名
VIDEO_ENV_DIR_NAME = '2-视频+环境'

# 封盘报告文件后缀
SEAL_REPORT_SUFFIX = '_封盘报告.txt'

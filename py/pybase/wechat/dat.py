"""识别并解密微信图片 .dat，格式参考 chatlog 的 dat2img 和 wxkey。"""
from __future__ import annotations

import struct

_SIGNATURES = (
    (b"\xff\xd8\xff", "jpg"),
    (b"\x89PNG\r\n\x1a\n", "png"),
    (b"GIF87a", "gif"),
    (b"GIF89a", "gif"),
)
_TRAILERS = {"jpg": b"\xff\xd9", "png": b"\0\0\0\0IEND\xaeB`\x82", "gif": b"\0;"}
_FIXED_MARKER = b"\x07\x08V1\x08\x07"
_ACCOUNT_MARKER = b"\x07\x08V2\x08\x07"
_HEADER_SIZE = 15
_BLOCK_SIZE = 16
_FIXED_KEY = b"cfcd208495d565ef"


class DatError(ValueError):
    """不是支持的图片 .dat，或无法解密成支持的图片。"""


def _xor(data: bytes, key: int) -> bytes:
    return data.translate(bytes(value ^ key for value in range(256))) if key else data


def _image_ext(header: bytes) -> str | None:
    for signature, ext in _SIGNATURES:
        if header.startswith(signature):
            return ext
    if header.startswith(b"RIFF") and header[8:12] == b"WEBP":
        return "webp"
    return None


def _legacy_format(data: bytes) -> tuple[int, str] | None:
    if not data:
        return None
    for signature, ext in _SIGNATURES:
        key = data[0] ^ signature[0]
        if _xor(data[:len(signature)], key) == signature:
            if ext != "jpg" or _xor(data[-2:], key) == _TRAILERS["jpg"]:
                return key, ext
    key = data[0] ^ ord("R")
    header = _xor(data[:12], key)
    if _image_ext(header) == "webp" and int.from_bytes(header[4:8], "little") + 8 == len(data):
        return key, "webp"
    return None


def _segments(data: bytes) -> tuple[int, int, int]:
    if len(data) < _HEADER_SIZE:
        raise DatError("微信图片 .dat 头部不完整")
    aes_size, xor_size = struct.unpack_from("<II", data, 6)
    aes_end = _HEADER_SIZE + (aes_size // _BLOCK_SIZE + 1) * _BLOCK_SIZE
    xor_start = len(data) - xor_size
    if not aes_size or aes_end > xor_start:
        raise DatError("微信图片 .dat 分段长度无效")
    return aes_size, aes_end, xor_start


def sniff(data: bytes) -> str | None:
    """只检查格式特征，返回 v1、v2-fixed、v2 或 None。v2 仍需校验密钥。"""
    marker = data[:6]
    if marker in (_FIXED_MARKER, _ACCOUNT_MARKER):
        try:
            _segments(data)
        except DatError:
            return None
        return "v2-fixed" if marker == _FIXED_MARKER else "v2"
    return "v1" if _legacy_format(data) else None


def _tail_key(data: bytes, plain_end: bytes, ext: str, xor_start: int) -> int:
    trailer = _TRAILERS.get(ext)
    if trailer is None:
        # WebP 没有固定尾标记，沿用 dat2img 的默认 XOR 字节。
        return 0x37
    size = min(len(trailer), len(data) - xor_start)
    prefix_size = len(trailer) - size
    if prefix_size and not plain_end.endswith(trailer[:prefix_size]):
        raise DatError("微信图片 .dat 尾部格式无效")
    tail = data[-size:]
    key = tail[0] ^ trailer[prefix_size]
    if _xor(tail, key) != trailer[prefix_size:]:
        raise DatError("微信图片 .dat 尾部 XOR 密钥无法确认")
    return key


def decrypt_dat(data: bytes, *, key: bytes | None = None) -> tuple[bytes, str]:
    """返回解密的图片字节和扩展名（jpg、png、gif、webp）。

    V1 用图片魔数推导整文件 XOR 字节。V2 按 4.x 容器解 AES-128-ECB
    前段，保留明文中段，并用图片尾标记推导末段 XOR（WebP 用默认 0x37）。
    容器标记 V1 使用公开的固定密钥，标记 V2 使用调用方提供的 16 字节图片密钥。
    Mac 调用方可用 pybase.wechat.load_key(account) 的 32 字节数据库备份
    密钥的前 16 字节作候选。两者是否匹配需真机确认，wxkey 单独派生图片密钥。
    """
    marker = data[:6]
    if marker not in (_FIXED_MARKER, _ACCOUNT_MARKER):
        legacy = _legacy_format(data)
        if legacy is None:
            raise DatError("无法识别微信图片 .dat 格式")
        xor_key, ext = legacy
        return _xor(data, xor_key), ext

    aes_size, aes_end, xor_start = _segments(data)
    if marker == _FIXED_MARKER:
        key = _FIXED_KEY
    elif not key or len(key) not in (16, 32):
        raise DatError("微信 V2 图片 .dat 需要 16 字节图片密钥或 32 字节账号候选密钥")

    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    cipher = Cipher(algorithms.AES(key[:_BLOCK_SIZE]), modes.ECB()).decryptor()
    prefix = cipher.update(data[_HEADER_SIZE:aes_end]) + cipher.finalize()
    pad_size = len(prefix) - aes_size
    if prefix[aes_size:] != bytes([pad_size]) * pad_size:
        raise DatError("微信图片 .dat 的 AES 密钥或填充无效")
    prefix = prefix[:aes_size]
    header = prefix[:12]
    if len(header) < 12:
        header += data[aes_end:min(aes_end + 12 - len(header), xor_start)]
    ext = _image_ext(header)
    if ext is None:
        raise DatError("微信图片 .dat 解密后不是支持的图片格式")

    tail = b""
    if xor_start < len(data):
        plain_end = (prefix[-12:] + data[max(aes_end, xor_start - 12):xor_start])[-12:]
        tail = _xor(data[xor_start:], _tail_key(data, plain_end, ext, xor_start))
    result = prefix + data[aes_end:xor_start] + tail
    if ext == "webp" and int.from_bytes(result[4:8], "little") + 8 != len(result):
        raise DatError("微信图片 .dat 解密后的 WebP 长度无效")
    return result, ext

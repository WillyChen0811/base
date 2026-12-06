import base64
import struct

import pytest

from pybase.wechat import dat, decrypt_dat

PNG = base64.b64decode(
    "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAIAAACQd1PeAAAADElEQVR4nGMQUDAAAACkAGE0Zn1yAAAAAElFTkSuQmCC"
)
GIF = base64.b64decode("R0lGODlhAQABAIAAAAAAAP///yH5BAEAAAAALAAAAAABAAEAAAIBRAA7")
WEBP = base64.b64decode("UklGRh4AAABXRUJQVlA4TBEAAAAvAAAAAAdQkEIUpv+BiOh/AAA=")
JPEG = base64.b64decode(
    "/9j/2wBDAAEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQEBAQH/"
    "wAALCAABAAEBAREA/8QAJgABAAAAAAAAAAAAAAAAAAAAABABAAAAAAAAAAAAAAAAAAAAAP/aAAgBAQAAPwA//9k="
)
FIXED_MARKER = b"\x07\x08V1\x08\x07"
ACCOUNT_MARKER = b"\x07\x08V2\x08\x07"
IMAGE_KEY = b"0123456789abcdef"


def _v4(image, marker, key, *, prefix_size, tail_size, xor_key):
    pytest.importorskip("cryptography")
    from cryptography.hazmat.primitives.ciphers import Cipher, algorithms, modes

    cipher = Cipher(algorithms.AES(key), modes.ECB()).encryptor()
    padding = 16 - prefix_size % 16
    front = cipher.update(image[:prefix_size] + bytes([padding]) * padding) + cipher.finalize()
    tail_start = len(image) - tail_size
    return (struct.pack("<6sIIB", marker, prefix_size, tail_size, 1)
            + front + image[prefix_size:tail_start]
            + bytes(byte ^ xor_key for byte in image[tail_start:]))


@pytest.mark.parametrize(("image", "ext"), [(JPEG, "jpg"), (PNG, "png"), (GIF, "gif"), (WEBP, "webp")])
def test_legacy_xor_round_trip(image, ext):
    encoded = bytes(byte ^ 0xA6 for byte in image)
    assert dat.sniff(encoded) == "v1"
    assert decrypt_dat(encoded) == (image, ext)


def test_fixed_key_v4_round_trip():
    encoded = _v4(PNG, FIXED_MARKER, b"cfcd208495d565ef", prefix_size=16, tail_size=12, xor_key=0xE2)
    assert dat.sniff(encoded) == "v2-fixed"
    assert decrypt_dat(encoded) == (PNG, "png")


@pytest.mark.parametrize(("image", "ext", "tail_size", "xor_key"),
                         [(JPEG, "jpg", 2, 0xE2), (PNG, "png", 0, 0), (PNG, "png", 7, 0xB1),
                          (GIF, "gif", 2, 0xF0), (WEBP, "webp", 8, 0x37)])
def test_account_key_v4_round_trip(image, ext, tail_size, xor_key):
    encoded = _v4(image, ACCOUNT_MARKER, IMAGE_KEY, prefix_size=19, tail_size=tail_size, xor_key=xor_key)
    assert dat.sniff(encoded) == "v2"
    assert decrypt_dat(encoded, key=IMAGE_KEY) == (image, ext)
    assert decrypt_dat(encoded, key=IMAGE_KEY + b"\x00" * 16) == (image, ext)


def test_v4_rejects_missing_or_wrong_key_and_bad_segments():
    encoded = _v4(PNG, ACCOUNT_MARKER, IMAGE_KEY, prefix_size=16, tail_size=12, xor_key=0xE2)
    with pytest.raises(dat.DatError, match="需要.*密钥"):
        decrypt_dat(encoded)
    with pytest.raises(dat.DatError, match="密钥或填充无效"):
        decrypt_dat(encoded, key=b"x" * 16)

    truncated = encoded[:32]
    assert dat.sniff(truncated) is None
    with pytest.raises(dat.DatError, match="分段长度无效"):
        decrypt_dat(truncated, key=IMAGE_KEY)

    damaged = encoded[:-1] + bytes([encoded[-1] ^ 1])
    with pytest.raises(dat.DatError, match="尾部 XOR"):
        decrypt_dat(damaged, key=IMAGE_KEY)


@pytest.mark.parametrize("data", [b"", b"not an image", b"\x07\x08V3\x08\x07"])
def test_unknown_format(data):
    assert dat.sniff(data) is None
    with pytest.raises(dat.DatError, match="无法识别"):
        decrypt_dat(data)

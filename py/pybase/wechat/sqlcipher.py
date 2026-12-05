"""SQLCipher 4 页解密（按 SQLCipher 官方公开规范，用 cryptography 自行实现）。

规范要点（默认参数，微信 macOS 4.2.0 实测一致）：
- 口令 → 加密密钥：PBKDF2-HMAC-SHA512(口令, 文件前 16 字节 salt, 256000 轮, 32 字节)
- HMAC 密钥：PBKDF2-HMAC-SHA512(加密密钥, salt 逐字节 xor 0x3a, 2 轮, 32 字节)
- 每页 4096 字节，末尾 reserve 80 = IV(16) + HMAC-SHA512(64)；AES-256-CBC，无填充
- 第 1 页前 16 字节是 salt（不加密），其后到 IV 之前是密文；解密后头 16 字节还原为 "SQLite format 3\\0"
- HMAC 覆盖「密文 + IV」（第 1 页从偏移 16 起），末尾再拼 4 字节小端页号
- WAL 的帧体 = 同样格式的加密页（SQLite 校验和算在密文上），帧头 24 字节明文

口令在微信里是 32 字节二进制账号主密钥（sqlite3_key 语义，会经 KDF，不是 raw key）。
模块顶层只 import 标准库，cryptography 在用到时才 import。

WAL 回放只认已提交帧：salt 与 WAL 头一致、校验和链连续，到最后一个提交帧为止。
"""
from __future__ import annotations

import functools
import hashlib
import hmac
import os
import struct

PAGE_SIZE = 4096
KDF_ITER = 256000
SALT_LEN = 16
IV_LEN = 16
HMAC_LEN = 64
RESERVE = IV_LEN + HMAC_LEN  # 80
SQLITE_MAGIC = b"SQLite format 3\x00"
WAL_HEADER = 32
WAL_FRAME_HEADER = 24


class SqlcipherError(Exception):
    """解密/校验失败（HMAC 不符、格式不对等）。"""


class BadKeyError(SqlcipherError):
    """第 1 页 HMAC 校验不过：密钥不对或 salt/文件被换。"""


def _pbkdf2(password: bytes, salt: bytes, iterations: int) -> bytes:
    from cryptography.hazmat.primitives import hashes
    from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC

    return PBKDF2HMAC(algorithm=hashes.SHA512(), length=32, salt=salt,
                      iterations=iterations).derive(password)


@functools.lru_cache(maxsize=256)
def derive_keys(password: bytes, salt: bytes, kdf_iter: int = KDF_ITER) -> tuple[bytes, bytes]:
    """返回 (加密密钥, HMAC 密钥)。PBKDF2 很慢（25 万轮），按 (口令, salt, 轮数) 缓存。"""
    password, salt = bytes(password), bytes(salt)
    enc = _pbkdf2(password, salt, kdf_iter)
    mac = _pbkdf2(enc, bytes(b ^ 0x3A for b in salt), 2)
    return enc, mac


class PageCipher:
    """某个库（口令 + salt 确定）的页解密器。"""

    def __init__(self, password: bytes, salt: bytes, page_size: int = PAGE_SIZE,
                 kdf_iter: int = KDF_ITER):
        from cryptography.hazmat.primitives.ciphers import algorithms

        self.salt = bytes(salt)
        self.page_size = page_size
        self.enc_key, self.mac_key = derive_keys(bytes(password), self.salt, kdf_iter)
        self._aes = algorithms.AES(self.enc_key)

    def decrypt(self, page: bytes, pgno: int, verify: bool = True) -> bytes:
        """解一页，返回等长明文页（reserve 区清零；第 1 页头 16 字节还原成 SQLite 魔数）。
        全零页（尚未写过）原样返回。HMAC 不符抛 SqlcipherError。"""
        from cryptography.hazmat.primitives.ciphers import Cipher, modes

        ps = self.page_size
        if len(page) != ps:
            raise SqlcipherError(f"页长度 {len(page)} != {ps}（第 {pgno} 页）")
        if not any(page):
            return bytes(page)
        off = SALT_LEN if pgno == 1 else 0
        if verify:
            mac = hmac.new(self.mac_key, digestmod=hashlib.sha512)
            mac.update(page[off:ps - HMAC_LEN])
            mac.update(struct.pack("<I", pgno))
            if not hmac.compare_digest(mac.digest(), page[ps - HMAC_LEN:]):
                raise SqlcipherError(f"第 {pgno} 页 HMAC 校验失败")
        iv = page[ps - RESERVE:ps - HMAC_LEN]
        dec = Cipher(self._aes, modes.CBC(iv)).decryptor()
        data = dec.update(page[off:ps - RESERVE]) + dec.finalize()
        head = SQLITE_MAGIC if pgno == 1 else b""
        return head + data + bytes(RESERVE)


def decrypt_page(password: bytes, salt: bytes, page: bytes, pgno: int,
                 page_size: int = PAGE_SIZE, verify: bool = True) -> bytes:
    """单页解密的便捷函数（密钥派生走缓存）。"""
    return PageCipher(password, salt, page_size).decrypt(page, pgno, verify)


def verify_key(db_path, key: bytes) -> bool:
    """只读第 1 页，校验 key 是不是这个库的口令。（给 keycapture 用的契约，签名不改）

    文件读不了/不足一页/不是该密钥 → False。cryptography 没装会抛 ImportError。
    """
    if not isinstance(key, (bytes, bytearray)) or not key:
        raise TypeError("key 必须是非空 bytes")
    try:
        with open(os.fspath(db_path), "rb") as f:
            page = f.read(PAGE_SIZE)
    except OSError:
        return False
    if len(page) < PAGE_SIZE:
        return False
    try:
        plain = PageCipher(bytes(key), page[:SALT_LEN]).decrypt(page, 1)
    except SqlcipherError:
        return False
    if not any(page):
        return False
    # 解出来还要像个 SQLite 头：页大小字段 4096
    return struct.unpack(">H", plain[16:18])[0] == PAGE_SIZE


def _wal_checksum(data: bytes, s0: int, s1: int, big: bool) -> tuple[int, int]:
    n = len(data) // 4
    words = struct.unpack((">" if big else "<") + "%dI" % n, data)
    for i in range(0, n, 2):
        s0 = (s0 + words[i] + s1) & 0xFFFFFFFF
        s1 = (s1 + words[i + 1] + s0) & 0xFFFFFFFF
    return s0, s1


class EncryptedImage:
    """一个加密库（db + 可选 -wal）在某一时刻的「逻辑密文页镜像」：
    WAL 里已提交的最新帧覆盖主文件同号页。只读，不修改任何文件。"""

    def __init__(self, db_path, wal_path=None, page_size: int = PAGE_SIZE):
        self.db_path = os.fspath(db_path)
        self.wal_path = os.fspath(wal_path) if wal_path else None
        self.page_size = page_size
        self.db_pages = os.path.getsize(self.db_path) // page_size
        self.wal_index: dict[int, int] = {}   # pgno -> WAL 里该帧页体偏移
        self.wal_frames = 0                   # 已提交帧数
        self.wal_commit_size: int | None = None
        self._scan_wal()
        self.page_count = self.wal_commit_size if self.wal_commit_size else self.db_pages
        self.salt = b""
        if self.db_pages:
            with open(self.db_path, "rb") as f:
                self.salt = f.read(SALT_LEN)
        elif 1 in self.wal_index:
            with open(self.wal_path, "rb") as f:
                f.seek(self.wal_index[1])
                self.salt = f.read(SALT_LEN)

    def _scan_wal(self) -> None:
        if not self.wal_path or not os.path.exists(self.wal_path):
            return
        ps = self.page_size
        with open(self.wal_path, "rb") as f:
            head = f.read(WAL_HEADER)
            if len(head) < WAL_HEADER:
                return
            magic, _ver, wps, _seq, salt1, salt2, ck1, ck2 = struct.unpack(">8I", head)
            if magic not in (0x377F0682, 0x377F0683) or wps != ps:
                return
            big = magic == 0x377F0683
            c = _wal_checksum(head[:24], 0, 0, big)
            if c != (ck1, ck2):
                return
            pending: dict[int, int] = {}
            pos, nframes, pframes = WAL_HEADER, 0, 0
            while True:
                fh = f.read(WAL_FRAME_HEADER)
                body = f.read(ps)
                if len(fh) < WAL_FRAME_HEADER or len(body) < ps:
                    break
                pgno, dbsize, fs1, fs2, fc1, fc2 = struct.unpack(">6I", fh)
                if (fs1, fs2) != (salt1, salt2) or pgno == 0:
                    break
                c = _wal_checksum(fh[:8], c[0], c[1], big)
                c = _wal_checksum(body, c[0], c[1], big)
                if c != (fc1, fc2):
                    break
                pending[pgno] = pos + WAL_FRAME_HEADER
                pframes += 1
                pos += WAL_FRAME_HEADER + ps
                if dbsize:                      # 提交帧：这批才算数
                    self.wal_index.update(pending)
                    pending = {}
                    nframes += pframes
                    pframes = 0
                    self.wal_commit_size = dbsize
            self.wal_frames = nframes

    def read_page(self, pgno: int, db_file=None, wal_file=None) -> bytes:
        ps = self.page_size
        off = self.wal_index.get(pgno)
        if off is not None:
            f = wal_file or open(self.wal_path, "rb")
            try:
                f.seek(off)
                return f.read(ps)
            finally:
                if wal_file is None:
                    f.close()
        f = db_file or open(self.db_path, "rb")
        try:
            f.seek((pgno - 1) * ps)
            data = f.read(ps)
        finally:
            if db_file is None:
                f.close()
        return data if len(data) == ps else bytes(ps)

    def iter_pages(self):
        """依次产出 (pgno, 密文页)，共用已打开的文件句柄。"""
        wal_f = open(self.wal_path, "rb") if self.wal_index else None
        try:
            with open(self.db_path, "rb") as db_f:
                for pgno in range(1, self.page_count + 1):
                    yield pgno, self.read_page(pgno, db_f, wal_f)
        finally:
            if wal_f:
                wal_f.close()


def plain_page(cipher: PageCipher, pgno: int, ct: bytes) -> bytes:
    """解一页并整理成可直接放进明文镜像的页：第 1 页的 WAL 标记（头偏移 18/19）改回回滚日志模式，
    这样明文库可以独立打开，不需要 -wal/-shm。reserve 字节数（偏移 20 = 80）必须保留。"""
    pt = cipher.decrypt(ct, pgno)
    if pgno == 1 and any(ct):
        pt = pt[:18] + b"\x01\x01" + pt[20:]
    return pt


def decrypt_db(db_path, key: bytes, out_path, wal_path="auto") -> dict:
    """把加密库连同已提交的 WAL 帧解成明文 SQLite 文件（写到 out_path，原文件不动）。
    wal_path='auto' 用 <db>-wal（存在才用），None 不用 WAL。返回 {pages, wal_frames, salt}。"""
    if wal_path == "auto":
        wal_path = os.fspath(db_path) + "-wal"
    img = EncryptedImage(db_path, wal_path)
    if not img.page_count:
        raise SqlcipherError("空库，没有可解的页")
    cipher = PageCipher(bytes(key), img.salt)
    try:
        cipher.decrypt(img.read_page(1), 1)
    except SqlcipherError as e:
        raise BadKeyError(str(e)) from e
    tmp = os.fspath(out_path) + ".part"
    with open(tmp, "wb") as out:
        for pgno, ct in img.iter_pages():
            out.write(plain_page(cipher, pgno, ct))
    os.replace(tmp, out_path)
    return {"pages": img.page_count, "wal_frames": img.wal_frames, "salt": img.salt.hex()}

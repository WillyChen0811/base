"""增量镜像：把加密库拍快照、只重解密有变化的页，维护一份明文 SQLite 镜像。

做法借鉴 wang2032/wechat-macos-reverse (MIT) 的「cp -c 克隆快照 + 只读查询」，
页解密和增量（每页密文摘要）是本库自己的。

- 绝不写微信目录：只读源文件，快照与镜像都在调用方给的工作目录
- 镜像文件 <mirror_dir>/<rel>、状态 <rel>.mirror.json、每页密文摘要 <rel>.pages
- salt 变了（换钥/.factory 重加密）报 salt_changed，不动已有镜像；
  调用方确认后传 accept_new_salt=True，旧镜像改名留存（只改名，不删）再从零镜像
- 状态里 complete=False 表示上一轮写到一半（崩溃/取消），下一轮丢弃摘要整库重写
"""
from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import time

from . import sqlcipher as sc

PAGE_SIZE = sc.PAGE_SIZE

# 状态码
OK, MISSING, EMPTY, BAD_KEY, SALT_CHANGED, ERROR = (
    "ok", "missing", "empty", "bad_key", "salt_changed", "error")


class Cancelled(Exception):
    pass


def _check(cancel) -> None:
    if cancel is not None and cancel.is_set():
        raise Cancelled()


def _sig(path: str) -> list:
    try:
        st = os.stat(path)
        return [st.st_size, st.st_mtime_ns]
    except OSError:
        return [None, None]


def _clone(src: str, dst: str) -> None:
    """APFS clone（cp -c，毫秒级且不占空间），失败回落普通拷贝。"""
    if os.path.exists(dst):
        os.unlink(dst)
    if sys.platform == "darwin":
        try:
            subprocess.run(["cp", "-c", src, dst], check=True, capture_output=True)
            return
        except (subprocess.CalledProcessError, OSError):
            pass
    shutil.copyfile(src, dst)


def snapshot(src_db: str, snap_dir: str, retries: int = 3) -> dict:
    """把 db 与 -wal 拍到 snap_dir。拍前拍后各 stat 一次，期间源文件变了就重拍
    （db 与 wal 非同一时刻，微信恰好 checkpoint 会拼出不一致的快照）。
    返回 {db, wal(无则 None), stable}。"""
    os.makedirs(snap_dir, exist_ok=True)
    name = os.path.basename(src_db)
    wal_src = src_db + "-wal"
    db_dst, wal_dst = os.path.join(snap_dir, name), os.path.join(snap_dir, name + "-wal")
    stable = False
    for _ in range(max(1, retries)):
        before = (_sig(src_db), _sig(wal_src))
        _clone(src_db, db_dst)
        if os.path.exists(wal_src):
            try:
                _clone(wal_src, wal_dst)
            except FileNotFoundError:   # 恰好被 checkpoint 删掉
                if os.path.exists(wal_dst):
                    os.unlink(wal_dst)
        elif os.path.exists(wal_dst):
            os.unlink(wal_dst)
        if before == (_sig(src_db), _sig(wal_src)):
            stable = True
            break
    return {"db": db_dst, "wal": wal_dst if os.path.exists(wal_dst) else None, "stable": stable}


def _digest(b: bytes) -> bytes:
    return hashlib.blake2b(b, digest_size=8).digest()


def _atomic_write(path: str, data: bytes) -> None:
    tmp = path + ".tmp"
    with open(tmp, "wb") as f:
        f.write(data)
        f.flush()
        os.fsync(f.fileno())
    os.replace(tmp, path)


def _load_state(base: str) -> dict | None:
    try:
        with open(base + ".mirror.json", "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


def mirror_paths(mirror_dir: str, rel: str) -> str:
    return os.path.join(mirror_dir, rel)


def mirror_db(src_db, mirror_dir, key: bytes, *, rel: str | None = None, snap_dir: str | None = None,
              cancel=None, accept_new_salt: bool = False) -> dict:
    """镜像一个加密库。返回 dict：
    status（ok/missing/empty/bad_key/salt_changed/error）、changed、pages、pages_changed、
    wal_frames、salt、gen（镜像代数，每次有变化 +1）、path（明文镜像路径）、snapshot_stable、error。
    不抛异常（取消除外：抛 Cancelled）。"""
    src_db = os.fspath(src_db)
    rel = rel or os.path.basename(src_db)
    base = mirror_paths(os.fspath(mirror_dir), rel)
    res: dict = {"rel": rel, "status": OK, "changed": False, "pages": 0, "pages_changed": 0,
                 "wal_frames": 0, "path": base, "error": None}
    try:
        if not os.path.exists(src_db):
            res["status"] = MISSING
            return res
        os.makedirs(os.path.dirname(base), mode=0o700, exist_ok=True)
        state = _load_state(base)
        sig = [_sig(src_db), _sig(src_db + "-wal")]
        res["gen"] = state.get("gen", 0) if state else 0
        res["salt"] = state.get("salt") if state else None
        if (state and state.get("complete") and state.get("src_sig") == sig
                and os.path.exists(base) and not accept_new_salt):
            res["pages"] = state.get("pages", 0)
            return res                       # 源文件没动，免拍快照

        _check(cancel)
        snap = snapshot(src_db, snap_dir or os.path.join(os.path.dirname(base), ".snap"))
        res["snapshot_stable"] = snap["stable"]
        try:
            return _mirror_snapshot(snap, base, state, key, res, sig, cancel, accept_new_salt)
        finally:
            for p in (snap["db"], snap["wal"]):
                if p and os.path.exists(p):
                    os.unlink(p)
    except Cancelled:
        raise
    except Exception as e:                    # 逐库隔离：错误进状态，不外抛
        res["status"] = ERROR
        res["error"] = f"{type(e).__name__}: {e}"
        return res


def _mirror_snapshot(snap, base, state, key, res, sig, cancel, accept_new_salt) -> dict:
    ps = PAGE_SIZE
    if os.path.getsize(snap["db"]) < ps and not snap["wal"]:
        res["status"] = EMPTY
        return res
    img = sc.EncryptedImage(snap["db"], snap["wal"], ps)
    if not img.page_count or len(img.salt) < sc.SALT_LEN:
        res["status"] = EMPTY
        return res
    salt = img.salt
    res["salt"] = salt.hex()
    res["wal_frames"] = img.wal_frames
    res["pages"] = img.page_count

    # 先验密钥（第 1 页 HMAC）；不对什么都不写
    cipher = sc.PageCipher(bytes(key), salt, ps)
    try:
        cipher.decrypt(img.read_page(1), 1)
    except sc.SqlcipherError as e:
        res["status"] = BAD_KEY
        res["error"] = str(e)
        return res

    old_salt = state.get("salt") if state else None
    if state and old_salt and old_salt != salt.hex():
        if not accept_new_salt:
            res["status"] = SALT_CHANGED
            res["old_salt"] = old_salt
            res["error"] = "salt 变了（换钥或被工厂化重加密），镜像与归档保持原样"
            return res
        stamp = time.strftime("%Y%m%d-%H%M%S")
        for ext in ("", ".mirror.json", ".pages"):
            if os.path.exists(base + ext):
                os.replace(base + ext, f"{base}.salt-{old_salt[:8]}-{stamp}{ext}")
        state = None
    res["gen"] = state.get("gen", 0) if state else 0

    # 摘要表：上一轮没写完整就全部作废
    old = b""
    if state and state.get("complete") and os.path.exists(base):
        try:
            with open(base + ".pages", "rb") as f:
                old = f.read()
        except OSError:
            old = b""
    n = img.page_count
    new = bytearray(n * 8)
    st = {"salt": salt.hex(), "page_size": ps, "pages": n, "complete": False,
          "gen": res["gen"], "src_sig": None}
    _atomic_write(base + ".mirror.json", json.dumps(st).encode())

    changed = 0
    fd = os.open(base, os.O_RDWR | os.O_CREAT, 0o600)
    with os.fdopen(fd, "r+b") as out:
        for pgno, ct in img.iter_pages():
            if pgno % 256 == 0:
                _check(cancel)
            d = _digest(ct)
            i = (pgno - 1) * 8
            if old[i:i + 8] == d:
                new[i:i + 8] = d
                continue
            out.seek((pgno - 1) * ps)
            out.write(sc.plain_page(cipher, pgno, ct))
            new[i:i + 8] = d
            changed += 1
        out.truncate(n * ps)
        out.flush()
        os.fsync(out.fileno())
    _atomic_write(base + ".pages", bytes(new))
    gen = res["gen"] + (1 if (changed or not state) else 0)
    st.update(complete=True, gen=gen, src_sig=sig)
    _atomic_write(base + ".mirror.json", json.dumps(st).encode())
    res.update(pages_changed=changed, changed=bool(changed), gen=gen)
    return res

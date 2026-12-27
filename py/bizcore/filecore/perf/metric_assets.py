"""Resolve metric evidence within one registered project."""

import hashlib
import os
import re
from pathlib import Path, PureWindowsPath


def bound_digest(value):
    """Normalize a recorded SHA-256, with an empty result for unbound references."""
    if isinstance(value, str) and re.fullmatch(r'[0-9a-fA-F]{64}', value):
        return value.lower()
    return ''


def _relative(value):
    return (isinstance(value, str) and bool(value)
            and not any(ord(ch) < 32 or ch in '\\:' for ch in value)
            and not PureWindowsPath(value).drive
            and all(part not in {'', '.', '..'} for part in value.split('/')))


class MetricAssets:
    """Use relative paths, checking versions and resolving moves by content hash."""

    def __init__(self, project_folder):
        self.root = Path(project_folder).resolve()
        self._by_sha = None
        self._hashes = {}

    def _sha(self, path):
        if path not in self._hashes:
            digest = hashlib.sha256()
            with path.open('rb') as handle:
                for block in iter(lambda: handle.read(1024 * 1024), b''):
                    digest.update(block)
            self._hashes[path] = digest.hexdigest()
        return self._hashes[path]

    def _index(self):
        if self._by_sha is None:
            self._by_sha = {}
            for directory, dirs, names in os.walk(self.root, followlinks=False):
                dirs.sort()
                for name in sorted(names):
                    candidate = Path(directory, name)
                    if candidate.is_symlink() or not candidate.is_file():
                        continue
                    try:
                        self._by_sha.setdefault(self._sha(candidate), candidate)
                    except OSError:
                        continue
        return self._by_sha

    def resolve(self, relative, sha256):
        """Return (status, usable file) only for the recorded project and version."""
        if not _relative(relative):
            return 'invalid', None
        try:
            path = (self.root / relative).resolve()
            if not path.is_relative_to(self.root):
                return 'invalid', None
            digest = bound_digest(sha256)
            if not digest:
                return 'unbound', None
            exists = path.is_file()
            if exists and self._sha(path) == digest:
                return 'ready', path
            moved = self._index().get(digest)
            if moved is not None:
                return 'moved', moved
            return ('changed' if exists else 'missing'), None
        except (OSError, RuntimeError, ValueError):
            return 'invalid', None


STATUS = {
    'ready': '可定位', 'moved': '已按版本定位新路径', 'changed': '版本已变化',
    'missing': '文件缺失', 'invalid': '路径无效或无法读取',
    'unbound': '未绑定文件版本，请核对原件并重新确认版本',
    'image': '图片格式不可用',
}


def read_version(path, sha256):
    digest = bound_digest(sha256)
    if not digest:
        raise ValueError(STATUS['unbound'])
    blob = path.read_bytes()
    if hashlib.sha256(blob).hexdigest() != digest:
        raise ValueError(STATUS['changed'])
    return blob

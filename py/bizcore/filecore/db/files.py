"""文件索引的读写（SMB 扫描出来的目录树）

一行一个文件或目录，按 (server_id, path) 唯一。`parent_path` 是为了
按目录逐层展开时不用 LIKE 全表扫，写入时算好存下来。

以 mixin 并进 `Store`（见 store.py）：方法照旧挂在 store 实例上，
`store.list_files(...)` 与拆分前逐字一致，调用方和测试打桩一处没动。
连接来自门面的 `self._conn()`——每次现开现关，跨线程安全。"""

from datetime import datetime
from typing import List, Dict, Optional


class FileIndexMixin:

    def upsert_file(
        self,
        server_id: int,
        path: str,
        name: str,
        extension: str = "",
        is_dir: bool = False,
        size: int = 0,
        created_at: str = None,
        modified_at: str = None,
        accessed_at: str = None,
    ) -> int:
        """插入或更新文件"""
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO files (server_id, path, parent_path, name, extension, is_dir, size, created_at, modified_at, accessed_at, scanned_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(server_id, path) DO UPDATE SET
                    parent_path = excluded.parent_path,
                    name = excluded.name,
                    extension = excluded.extension,
                    is_dir = excluded.is_dir,
                    size = excluded.size,
                    modified_at = excluded.modified_at,
                    accessed_at = excluded.accessed_at,
                    scanned_at = excluded.scanned_at
                """,
                (
                    server_id, path, self._parent_path(path), name, extension,
                    int(is_dir), size, created_at, modified_at, accessed_at, now,
                ),
            )

            # 获取 ID
            cursor.execute(
                "SELECT id FROM files WHERE server_id = ? AND path = ?",
                (server_id, path),
            )
            return cursor.fetchone()[0]

    def upsert_files_batch(self, server_id: int, files: List[Dict]) -> int:
        """批量插入或更新文件"""
        now = datetime.now().isoformat()
        count = 0

        with self._conn() as conn:
            cursor = conn.cursor()
            for f in files:
                cursor.execute(
                    """
                    INSERT INTO files (server_id, path, parent_path, name, extension, is_dir, size, created_at, modified_at, accessed_at, scanned_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(server_id, path) DO UPDATE SET
                        parent_path = excluded.parent_path,
                        name = excluded.name,
                        extension = excluded.extension,
                        is_dir = excluded.is_dir,
                        size = excluded.size,
                        modified_at = excluded.modified_at,
                        accessed_at = excluded.accessed_at,
                        scanned_at = excluded.scanned_at
                    """,
                    (
                        server_id,
                        f["path"],
                        f.get("parent_path", self._parent_path(f["path"])),
                        f["name"],
                        f.get("extension", ""),
                        int(f.get("is_dir", False)),
                        f.get("size", 0),
                        f.get("created_at"),
                        f.get("modified_at"),
                        f.get("accessed_at"),
                        now,
                    ),
                )
                count += 1

        return count

    def get_file(self, file_id: int) -> Optional[Dict]:
        """获取文件"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM files WHERE id = ?", (file_id,))
            row = cursor.fetchone()
            return dict(row) if row else None

    def get_file_by_path(self, server_id: int, path: str) -> Optional[Dict]:
        """按路径获取文件"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM files WHERE server_id = ? AND path = ?",
                (server_id, path),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    @staticmethod
    def _parent_path(path: str) -> str:
        normalized = (path or "").replace("\\", "/").strip("/")
        return normalized.rsplit("/", 1)[0] if "/" in normalized else ""

    def list_directories_by_parent(self, server_id: int, parent_path: str) -> List[Dict]:
        """列出指定目录的直接子目录，用于增量快照对账。"""
        normalized = (parent_path or "").replace("\\", "/").strip("/")
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM files "
                "WHERE server_id = ? AND parent_path = ? AND is_dir = 1 "
                "ORDER BY path",
                (server_id, normalized),
            )
            return [dict(row) for row in cursor.fetchall()]

    def delete_file_subtree(self, server_id: int, path: str) -> int:
        """删除一个目录/文件及其全部后代索引，并同步清理报告识别结果。"""
        normalized = (path or "").replace("\\", "/").strip("/")
        if not normalized:
            raise ValueError("不能删除空路径对应的整台服务器索引")
        escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        descendant_pattern = f"{escaped}/%"
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM detected_reports WHERE file_id IN ("
                "SELECT id FROM files WHERE server_id = ? "
                "AND (path = ? OR path LIKE ? ESCAPE '\\')"
                ")",
                (server_id, normalized, descendant_pattern),
            )
            cursor.execute(
                "DELETE FROM files WHERE server_id = ? "
                "AND (path = ? OR path LIKE ? ESCAPE '\\')",
                (server_id, normalized, descendant_pattern),
            )
            return cursor.rowcount

    def replace_file_subtree(
        self, server_id: int, path: str, files: List[Dict]
    ) -> Dict[str, int]:
        """在一个事务中对账完整远程快照，保留同路径记录及其关联。"""
        normalized = (path or "").replace("\\", "/").strip("/")
        if not normalized:
            raise ValueError("不能替换空路径对应的整台服务器索引")
        for item in files:
            item_path = (item.get("path") or "").replace("\\", "/").strip("/")
            if item_path != normalized and not item_path.startswith(f"{normalized}/"):
                raise ValueError(f"快照包含目标子树之外的路径: {item_path}")

        escaped = normalized.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")
        descendant_pattern = f"{escaped}/%"
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT id, path FROM files WHERE server_id = ? "
                "AND (path = ? OR path LIKE ? ESCAPE '\\')",
                (server_id, normalized, descendant_pattern),
            )
            snapshot_paths = {item["path"] for item in files}
            stale_ids = [
                row["id"] for row in cursor.fetchall()
                if row["path"] not in snapshot_paths
            ]
            if stale_ids:
                cursor.executemany(
                    "DELETE FROM detected_reports WHERE file_id = ?",
                    [(file_id,) for file_id in stale_ids],
                )
                cursor.executemany(
                    "DELETE FROM files WHERE id = ?",
                    [(file_id,) for file_id in stale_ids],
                )
            for item in files:
                cursor.execute(
                    """
                    INSERT INTO files (
                        server_id, path, parent_path, name, extension, is_dir,
                        size, created_at, modified_at, accessed_at, scanned_at
                    ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(server_id, path) DO UPDATE SET
                        parent_path = excluded.parent_path,
                        name = excluded.name,
                        extension = excluded.extension,
                        is_dir = excluded.is_dir,
                        size = excluded.size,
                        modified_at = excluded.modified_at,
                        accessed_at = excluded.accessed_at,
                        scanned_at = excluded.scanned_at
                    """,
                    (
                        server_id,
                        item["path"],
                        item.get("parent_path", self._parent_path(item["path"])),
                        item["name"],
                        item.get("extension", ""),
                        int(item.get("is_dir", False)),
                        item.get("size", 0),
                        item.get("created_at"),
                        item.get("modified_at"),
                        item.get("accessed_at"),
                        now,
                    ),
                )
        return {"deleted": len(stale_ids), "indexed": len(files)}

    def list_files(
        self,
        server_id: int = None,
        parent_path: str = None,
        extension: str = None,
        is_dir: bool = None,
        limit: int = 1000,
    ) -> List[Dict]:
        """列出文件"""
        conditions = []
        params = []

        if server_id is not None:
            conditions.append("server_id = ?")
            params.append(server_id)
        if parent_path is not None:
            conditions.append("path LIKE ?")
            params.append(f"{parent_path}/%")
        if extension is not None:
            conditions.append("extension = ?")
            params.append(extension)
        if is_dir is not None:
            conditions.append("is_dir = ?")
            params.append(int(is_dir))

        where = " AND ".join(conditions) if conditions else "1=1"
        params.append(limit)

        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT * FROM files WHERE {where} ORDER BY path LIMIT ?",
                params,
            )
            return [dict(row) for row in cursor.fetchall()]

    def search_files(
        self,
        keyword: str,
        server_id: int = None,
        extension: str = None,
        limit: int = 100,
    ) -> List[Dict]:
        """搜索文件"""
        conditions = ["(lower(name) LIKE lower(?) OR lower(path) LIKE lower(?))"]
        params = [f"%{keyword}%", f"%{keyword}%"]

        if server_id is not None:
            conditions.append("server_id = ?")
            params.append(server_id)
        if extension is not None:
            conditions.append("extension = ?")
            params.append(extension)

        where = " AND ".join(conditions)
        params.append(limit)

        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT * FROM files WHERE {where} ORDER BY name LIMIT ?",
                params,
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_file_stats(self, server_id: int = None) -> Dict:
        """获取文件统计"""
        condition = "WHERE server_id = ?" if server_id else ""
        params = [server_id] if server_id else []

        with self._conn() as conn:
            cursor = conn.cursor()

            cursor.execute(f"SELECT COUNT(*) FROM files {condition}", params)
            total = cursor.fetchone()[0]

            cursor.execute(
                f"SELECT COUNT(*) FROM files {condition} {'AND' if condition else 'WHERE'} is_dir = 0",
                params,
            )
            files = cursor.fetchone()[0]

            cursor.execute(
                f"SELECT COUNT(*) FROM files {condition} {'AND' if condition else 'WHERE'} is_dir = 1",
                params,
            )
            dirs = cursor.fetchone()[0]

            # 统计大小
            cursor.execute(
                f"SELECT SUM(size) FROM files {condition} {'AND' if condition else 'WHERE'} is_dir = 0",
                params,
            )
            total_size_result = cursor.fetchone()[0]
            total_size = int(total_size_result) if total_size_result else 0

            # 最新扫描时间
            cursor.execute(
                f"SELECT MAX(scanned_at) FROM files {condition}",
                params,
            )
            last_scanned = cursor.fetchone()[0]

            return {
                "total": total, 
                "files": files, 
                "directories": dirs, 
                "total_size": total_size,
                "last_scanned": last_scanned
            }

    def clear_files(self, server_id: int) -> int:
        """清空服务器的文件索引"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM files WHERE server_id = ?", (server_id,))
            return cursor.rowcount

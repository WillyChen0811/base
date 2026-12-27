"""识别报告的读写（扫描时从文件名认出来的那些报告）

以 mixin 并进 `Store`（见 store.py）：方法照旧挂在 store 实例上，
`store.list_reports(...)` 与拆分前逐字一致，调用方和测试打桩一处没动。
连接来自门面的 `self._conn()`——每次现开现关，跨线程安全。"""

from datetime import datetime
from typing import List, Dict, Optional


class DetectedReportMixin:

    def add_reports_batch(self, reports: List[Dict]) -> int:
        """批量添加识别报告"""
        now = datetime.now().isoformat()
        count = 0

        with self._conn() as conn:
            cursor = conn.cursor()
            for r in reports:
                cursor.execute(
                    """
                    INSERT INTO detected_reports
                    (server_id, file_id, project_code, report_type, project_path, confidence, match_reason, created_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    ON CONFLICT(file_id) DO UPDATE SET
                        project_code = excluded.project_code,
                        report_type = excluded.report_type,
                        project_path = excluded.project_path,
                        confidence = excluded.confidence,
                        match_reason = excluded.match_reason,
                        created_at = excluded.created_at
                    """,
                    (
                        r["server_id"],
                        r["file_id"],
                        r["project_code"],
                        r["report_type"],
                        r.get("project_path", ""),
                        r.get("confidence", 0),
                        r.get("match_reason", ""),
                        now,
                    ),
                )
                count += 1

        return count

    def get_report(self, record_id: int) -> Optional[Dict]:
        """获取识别报告"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT r.*, f.path, f.name as file_name, f.size, f.modified_at as modified_time, s.name as server_name
                FROM detected_reports r
                JOIN files f ON r.file_id = f.id
                JOIN servers s ON r.server_id = s.id
                WHERE r.id = ?
                """,
                (record_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def list_reports(
        self,
        server_id: int = None,
        project_code: str = None,
        limit: int = 10000,
    ) -> List[Dict]:
        """列出识别报告"""
        conditions = []
        params = []

        if server_id is not None:
            conditions.append("r.server_id = ?")
            params.append(server_id)
        if project_code is not None:
            conditions.append("lower(r.project_code) LIKE lower(?)")
            params.append(f"%{project_code}%")

        where = " AND ".join(conditions) if conditions else "1=1"
        params.append(limit)

        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"""
                SELECT r.*, f.path, f.name as file_name, f.size, f.modified_at as modified_time, s.name as server_name
                FROM detected_reports r
                JOIN files f ON r.file_id = f.id
                JOIN servers s ON r.server_id = s.id
                WHERE {where}
                ORDER BY r.project_code, r.report_type
                LIMIT ?
                """,
                params,
            )
            return [dict(row) for row in cursor.fetchall()]

    def clear_reports(self, server_id: int = None) -> int:
        """清空识别报告"""
        with self._conn() as conn:
            cursor = conn.cursor()
            if server_id:
                cursor.execute("DELETE FROM detected_reports WHERE server_id = ?", (server_id,))
            else:
                cursor.execute("DELETE FROM detected_reports")
            return cursor.rowcount

"""归档任务的读写（后台任务中心）

一行一个任务，`status` 流转 queued → running → done/failed；
`payload` 放各 task_type 自己的参数。客户端重启时 running 的要重置回 queued。

以 mixin 并进 `Store`（见 store.py）：方法照旧挂在 store 实例上，
`store.list_archive_tasks()` 与拆分前逐字一致，调用方和测试打桩一处没动。
连接来自门面的 `self._conn()`——每次现开现关，跨线程安全。"""

import json
from datetime import datetime
from typing import List, Dict, Optional


class ArchiveTaskMixin:

    # JSON 列：存取时自动序列化/反序列化
    _ARCHIVE_TASK_JSON_FIELDS = ("items", "skip_items", "done_files")
    # payload 也是 JSON，但空值是 {} 而不是 []（各 task_type 自己的参数）
    _ARCHIVE_TASK_DICT_FIELDS = ("payload",)

    def _row_to_archive_task(self, row) -> Dict:
        """sqlite Row -> dict，并解析 JSON 列"""
        task = dict(row)
        for fields, empty in (
            (self._ARCHIVE_TASK_JSON_FIELDS, []),
            (self._ARCHIVE_TASK_DICT_FIELDS, {}),
        ):
            for f in fields:
                raw = task.get(f)
                try:
                    task[f] = json.loads(raw) if raw else empty
                except (json.JSONDecodeError, TypeError):
                    task[f] = empty
        return task

    def create_archive_task(self, task: Dict) -> str:
        """创建归档任务，返回 task id

        task 需含 id；items/skip_items/done_files 传 list（内部转 JSON）。
        """
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO archive_tasks (
                    id, task_type, status, project_code, local_folder, remote_folder,
                    create_folder, new_folder_name, folder_created,
                    items, skip_items, done_files,
                    progress_current, progress_total, uploaded, skipped, failed,
                    error, payload, created_at, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    task["id"],
                    task.get("task_type", "archive"),
                    task.get("status", "queued"),
                    task.get("project_code", ""),
                    task.get("local_folder", ""),
                    task.get("remote_folder", ""),
                    1 if task.get("create_folder") else 0,
                    task.get("new_folder_name"),
                    1 if task.get("folder_created") else 0,
                    json.dumps(task.get("items", []), ensure_ascii=False),
                    json.dumps(task.get("skip_items", []), ensure_ascii=False),
                    json.dumps(task.get("done_files", []), ensure_ascii=False),
                    task.get("progress_current", 0),
                    task.get("progress_total", 0),
                    task.get("uploaded", 0),
                    task.get("skipped", 0),
                    task.get("failed", 0),
                    task.get("error"),
                    json.dumps(task.get("payload", {}), ensure_ascii=False),
                    now,
                    now,
                ),
            )
        return task["id"]

    def update_archive_task(self, task_id: str, **fields) -> bool:
        """更新归档任务的指定字段（JSON 列自动序列化）"""
        if not fields:
            return False
        fields["updated_at"] = datetime.now().isoformat()
        columns = []
        values = []
        for key, val in fields.items():
            if key in self._ARCHIVE_TASK_JSON_FIELDS or key in self._ARCHIVE_TASK_DICT_FIELDS:
                val = json.dumps(val, ensure_ascii=False)
            elif key in ("create_folder", "folder_created") and isinstance(val, bool):
                val = 1 if val else 0
            columns.append(f"{key} = ?")
            values.append(val)
        values.append(task_id)
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE archive_tasks SET {', '.join(columns)} WHERE id = ?",
                values,
            )
            return cursor.rowcount > 0

    def get_archive_task(self, task_id: str) -> Optional[Dict]:
        """获取单个归档任务"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM archive_tasks WHERE id = ?", (task_id,))
            row = cursor.fetchone()
            return self._row_to_archive_task(row) if row else None

    def list_archive_tasks(self, limit: int = 200) -> List[Dict]:
        """列出归档任务（按创建时间倒序）"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM archive_tasks ORDER BY created_at DESC LIMIT ?",
                (limit,),
            )
            return [self._row_to_archive_task(row) for row in cursor.fetchall()]

    def get_next_queued_archive_task(self) -> Optional[Dict]:
        """取最早排队的归档任务"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM archive_tasks WHERE status = 'queued' "
                "ORDER BY created_at ASC LIMIT 1"
            )
            row = cursor.fetchone()
            return self._row_to_archive_task(row) if row else None

    def delete_archive_task(self, task_id: str) -> bool:
        """删除归档任务记录"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM archive_tasks WHERE id = ?", (task_id,))
            return cursor.rowcount > 0

    def reset_running_archive_tasks(self) -> int:
        """应用启动时把遗留的 running 任务置为 paused（中断恢复），返回受影响数"""
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "UPDATE archive_tasks SET status = 'paused', "
                "error = '应用重启中断，可继续', updated_at = ? "
                "WHERE status = 'running'",
                (now,),
            )
            return cursor.rowcount

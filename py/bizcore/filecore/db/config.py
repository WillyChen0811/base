"""配置表的读写（一张 key/value 表）

值统一 JSON 序列化后入库，取出时自动反序列化——**调用方别再 loads 一次**。

以 mixin 并进 `Store`（见 store.py）：方法照旧挂在 store 实例上，
`store.get_config(...)` 与拆分前逐字一致，调用方和测试打桩一处没动。
连接来自门面的 `self._conn()`——每次现开现关，跨线程安全。"""

import json
from datetime import datetime
from typing import Dict, Any


class ConfigMixin:

    def get_config(self, key: str, default: Any = None) -> Any:
        """获取配置"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT value FROM config WHERE key = ?", (key,))
            row = cursor.fetchone()
            if row:
                try:
                    return json.loads(row[0])
                except (json.JSONDecodeError, TypeError):
                    return row[0]
            return default

    def set_config(self, key: str, value: Any) -> bool:
        """设置配置"""
        now = datetime.now().isoformat()
        value_str = json.dumps(value) if not isinstance(value, str) else value
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO config (key, value, updated_at)
                VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (key, value_str, now),
            )
            return True

    def get_all_config(self) -> Dict[str, Any]:
        """获取所有配置"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT key, value FROM config")
            result = {}
            for row in cursor.fetchall():
                try:
                    result[row[0]] = json.loads(row[1])
                except (json.JSONDecodeError, TypeError):
                    result[row[0]] = row[1]
            return result

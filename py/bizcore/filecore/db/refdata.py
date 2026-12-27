"""参考数据缓存的读写（病毒库 / 测试工具 / 测试设备）

三张表都是整表替换：服务器上是什么就是什么，本机不产生数据。

以 mixin 并进 `Store`（见 store.py）：方法照旧挂在 store 实例上，
`store.list_virus_lib()` 与拆分前逐字一致，调用方和测试打桩一处没动。
连接来自门面的 `self._conn()`——每次现开现关，跨线程安全。"""

from datetime import datetime
from typing import List, Dict


class RefDataMixin:

    def replace_virus_lib(self, items: List[Dict]) -> int:
        """整表替换病毒库缓存。items: [{id, software_name_and_version, release_date}, ...]"""
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM local_virus_lib")
            for it in items:
                cursor.execute(
                    """
                    INSERT INTO local_virus_lib
                    (id, software_name_and_version, release_date, synced_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    (
                        it["id"],
                        it.get("software_name_and_version", ""),
                        it.get("release_date", ""),
                        now,
                    ),
                )
            return len(items)

    def list_virus_lib(self) -> List[Dict]:
        """列出所有病毒库缓存"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM local_virus_lib ORDER BY id DESC")
            return [dict(row) for row in cursor.fetchall()]

    def replace_test_tools(self, items: List[Dict]) -> int:
        """整表替换测试工具缓存"""
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM local_test_tools")
            for it in items:
                cursor.execute(
                    """
                    INSERT INTO local_test_tools
                    (id, serial_number, name_and_spec, release_date, synced_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (
                        it["id"],
                        it.get("serial_number", ""),
                        it.get("name_and_spec", ""),
                        it.get("release_date"),
                        now,
                    ),
                )
            return len(items)

    def list_test_tools(self) -> List[Dict]:
        """列出所有测试工具缓存"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM local_test_tools ORDER BY id DESC")
            return [dict(row) for row in cursor.fetchall()]

    def replace_test_devices(self, items: List[Dict]) -> int:
        """整表替换测试设备缓存"""
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM local_test_devices")
            for it in items:
                cursor.execute(
                    """
                    INSERT INTO local_test_devices
                    (id, serial_number, name, hardware_config, software_config, os_info, created_at, synced_at)
                    VALUES (?, ?, ?, ?, ?, ?, ?, ?)
                    """,
                    (
                        it["id"],
                        it.get("serial_number") or "",
                        it.get("name", ""),
                        it.get("hardware_config"),
                        it.get("software_config"),
                        it.get("os_info"),
                        it.get("created_at"),
                        now,
                    ),
                )
            return len(items)

    def list_test_devices(self) -> List[Dict]:
        """列出所有测试设备缓存"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM local_test_devices ORDER BY id DESC")
            return [dict(row) for row in cursor.fetchall()]

    def clear_local_refdata(self) -> Dict[str, int]:
        """清空病毒库/测试工具/测试设备的本地缓存"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM local_virus_lib")
            v = cursor.rowcount
            cursor.execute("DELETE FROM local_test_tools")
            tt = cursor.rowcount
            cursor.execute("DELETE FROM local_test_devices")
            td = cursor.rowcount
            return {
                "virus_lib": v,
                "test_tools": tt,
                "test_devices": td,
            }

"""归档服务器的增删改查

密码经 pybase.crypto 加密入库，取出时解密；
`channel_priority` 决定取文件走 smb / webdav / filestation 的次序。

**密钥指纹方案**：加解密前一律经 `get_checked_encryption`（见 utils/encryption.py）
校验密钥状态，状态不是 ok（unreadable/mismatch）直接抛异常，不拿错的密钥读写数据。
`password_invalid` 是持久化列 `needs_password`（加密密钥重置后打上），不是"这次
解密失败"临时判断出来的——同一把密钥要么全部能解、要么全部不能解，没有"这一条
碰巧解不开"的中间态。

以 mixin 并进 `Store`（见 store.py）：方法照旧挂在 store 实例上，
`store.list_servers()` 与拆分前逐字一致，调用方和测试打桩一处没动。
连接来自门面的 `self._conn()`——每次现开现关，跨线程安全。"""

import logging
from datetime import datetime
from typing import List, Dict, Optional
from bizcore.filecore.utils.encryption import get_checked_encryption, FINGERPRINT_CONFIG_KEY

logger = logging.getLogger(__name__)


class ServerMixin:

    def add_server(
        self,
        name: str,
        address: str,
        share: str,
        username: str = "",
        password: str = "",
        port: int = 445,
        webdav_port: int = 5006,
        filestation_port: int = 5001,
        http_verify_ssl: bool = False,
        channel_priority: str = "smb,webdav,filestation",
    ) -> int:
        """添加服务器"""
        now = datetime.now().isoformat()

        # 加密密码
        encrypted_password = ""
        if password:
            try:
                encrypted_password = get_checked_encryption(self).encrypt(password)
            except Exception as e:
                logger.error(f"加密密码失败: {e}")
                raise

        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO servers (
                    name, address, port, share, username, password,
                    webdav_port, filestation_port, http_verify_ssl, channel_priority,
                    created_at, updated_at
                )
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                RETURNING id
                """,
                (
                    name, address, port, share, username, encrypted_password,
                    webdav_port, filestation_port, int(bool(http_verify_ssl)), channel_priority,
                    now, now,
                ),
            )
            return cursor.fetchone()[0]

    def update_server(
        self,
        server_id: int,
        name: str = None,
        address: str = None,
        share: str = None,
        username: str = None,
        password: str = None,
        port: int = None,
        webdav_port: int = None,
        filestation_port: int = None,
        http_verify_ssl: bool = None,
        channel_priority: str = None,
    ) -> bool:
        """更新服务器"""
        updates = []
        params = []

        if name is not None:
            updates.append("name = ?")
            params.append(name)
        if address is not None:
            updates.append("address = ?")
            params.append(address)
        if share is not None:
            updates.append("share = ?")
            params.append(share)
        if username is not None:
            updates.append("username = ?")
            params.append(username)
        if password is not None:
            # 加密密码；用户既然显式给了新密码（哪怕是空字符串），就是在解决
            # "需要重新输入密码"这件事，顺手把持久化标记清掉
            try:
                encrypted_password = get_checked_encryption(self).encrypt(password)
                updates.append("password = ?")
                params.append(encrypted_password)
                updates.append("needs_password = 0")
            except Exception as e:
                logger.error(f"加密密码失败: {e}")
                raise
        if port is not None:
            updates.append("port = ?")
            params.append(port)
        if webdav_port is not None:
            updates.append("webdav_port = ?")
            params.append(webdav_port)
        if filestation_port is not None:
            updates.append("filestation_port = ?")
            params.append(filestation_port)
        if http_verify_ssl is not None:
            updates.append("http_verify_ssl = ?")
            params.append(int(bool(http_verify_ssl)))
        if channel_priority is not None:
            updates.append("channel_priority = ?")
            params.append(channel_priority)

        if not updates:
            return False

        updates.append("updated_at = ?")
        params.append(datetime.now().isoformat())
        params.append(server_id)

        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"UPDATE servers SET {', '.join(updates)} WHERE id = ?",
                params,
            )
            return cursor.rowcount > 0

    def remove_server(self, server_id: int) -> bool:
        """删除服务器（级联删除相关数据）"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM servers WHERE id = ?", (server_id,))
            return cursor.rowcount > 0

    def _process_server_record(self, record: dict) -> dict:
        """处理服务器记录：解密密码；`password_invalid` 读持久化列 `needs_password`。

        密钥状态不是 ok 时 `get_checked_encryption` 直接抛异常（KeyFileError /
        EncryptionMismatchError），不在这里捕获——由调用方（RPC handler）按状态
        统一转成用户能看懂的提示。
        """
        if not record:
            return record

        server = dict(record)
        server["password_invalid"] = bool(server.pop("needs_password", 0))
        if server.get("password"):
            server["password"] = get_checked_encryption(self).decrypt(server["password"])
        return server

    def get_server(self, server_id: int) -> Optional[Dict]:
        """获取服务器"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM servers WHERE id = ?", (server_id,))
            row = cursor.fetchone()
            return self._process_server_record(row) if row else None

    def get_server_by_name(self, name: str) -> Optional[Dict]:
        """按名称获取服务器"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM servers WHERE name = ?", (name,))
            row = cursor.fetchone()
            return self._process_server_record(row) if row else None

    def list_servers(self) -> List[Dict]:
        """列出所有服务器"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT * FROM servers ORDER BY name")
            return [self._process_server_record(row) for row in cursor.fetchall()]

    def sample_ciphertext(self) -> Optional[str]:
        """任取一条已入库的密文（服务器密码或 encrypted_secret:*），没有返回 None。
        给首次记录指纹前试解用。"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT password FROM servers WHERE password != '' LIMIT 1")
            row = cursor.fetchone()
            if not row:
                cursor.execute(
                    "SELECT value FROM config WHERE key LIKE 'encrypted_secret:%' AND value != '' LIMIT 1"
                )
                row = cursor.fetchone()
            return row[0] if row else None

    def reset_encrypted_data(self, new_fingerprint: str) -> dict:
        """加密密钥重置后一次性清空受影响数据，一个事务：

        - 有密码的服务器：密码清空 + `needs_password = 1`（访客/空密码服务器不动，
          见 WHERE password != ''）
        - `config` 表里所有 `encrypted_secret:*`（AI API Key 等）整条删掉
        - 写入新密钥指纹

        由 `encryption.reset` RPC 调用，调用前必须已经确认过当前状态不是 ok。
        """
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("SELECT COUNT(*) FROM servers WHERE password != ''")
            affected = cursor.fetchone()[0]
            cursor.execute(
                "UPDATE servers SET password = '', needs_password = 1, updated_at = ? "
                "WHERE password != ''",
                (now,),
            )
            cursor.execute("DELETE FROM config WHERE key LIKE 'encrypted_secret:%'")
            cursor.execute(
                """
                INSERT INTO config (key, value, updated_at) VALUES (?, ?, ?)
                ON CONFLICT(key) DO UPDATE SET
                    value = excluded.value,
                    updated_at = excluded.updated_at
                """,
                (FINGERPRINT_CONFIG_KEY, new_fingerprint, now),
            )
            return {"servers_affected": affected}

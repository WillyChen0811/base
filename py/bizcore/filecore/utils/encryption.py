"""密码加密单例工厂——本项目的加密默认值收在这里，pybase 只留通用的 PasswordEncryption 类。

密钥文件（~/.filecore/encryption.key）只有 filecore 在用，backend 不加密任何数据。

**密钥指纹方案**：密钥的 SHA-256 指纹存在数据库 config 表（跟密文放一起，不跟密钥
文件放一起）。每次加解密前都拿当前密钥指纹跟库里存的比一次——这是唯一能可靠区分
"密钥文件暂时读不了"（unreadable，可能重启就好）和"密钥已经不是当初加密这批数据
的那把"（mismatch，旧密文必然作废）的办法。key_file 丢失后 pybase 会自动生成一把
新密钥，这种情况指纹对不上，自然落进 mismatch，不会被误判成"一切正常"。
"""

from typing import Optional

from pybase.crypto import PasswordEncryption, KeyFileError

_KEY_FILE = "~/.filecore/encryption.key"
_PASSPHRASE = b'filecore_smb_encryption'
_FALLBACK_SALT = b'filecore_default'

FINGERPRINT_CONFIG_KEY = "encryption_key_fingerprint"

_encryption: Optional[PasswordEncryption] = None


class EncryptionMismatchError(Exception):
    """密钥文件能读，但指纹跟库里存的不一致：密钥被换过（含 key_file 丢失后被
    pybase 自动重建成新密钥的情况），旧密文全部解不开。"""


def get_encryption() -> PasswordEncryption:
    """获取全局加密实例（项目默认值：key_file/passphrase/fallback_salt），只管密钥
    文件本身能不能读，不做指纹校验——校验见 `check_encryption_status`。

    构造失败（如 KeyFileError）时不缓存——赋值在构造之后，异常会让 `_encryption`
    保持 None，下次调用照常重试，不会把"坏一次"钉死成"永远坏"。
    """
    global _encryption
    if _encryption is None:
        _encryption = PasswordEncryption(
            key_file=_KEY_FILE,
            passphrase=_PASSPHRASE,
            fallback_salt=_FALLBACK_SALT,
        )
    return _encryption


def check_encryption_status(store) -> dict:
    """密钥状态判定，只有三种结果（库里还没指纹时：有旧密文先试解，解得开才算 ok 并
    记下指纹，解不开算 mismatch）：

      {"status": "ok"}
      {"status": "unreadable", "message": ...}   密钥文件读不了/内容无效
      {"status": "mismatch", "message": ...}     能读，但指纹跟库里存的不一样
    """
    try:
        encryption = get_encryption()
    except KeyFileError as e:
        return {"status": "unreadable", "message": str(e)}

    fp = encryption.fingerprint
    stored_fp = store.get_config(FINGERPRINT_CONFIG_KEY, None)
    if stored_fp is None:
        # 升级前的旧数据没有指纹：当前密钥可能早被旧逻辑悄悄换过，先试解一条已有密文，
        # 解得开才认定它就是原密钥并记下指纹
        sample = store.sample_ciphertext()
        if sample:
            try:
                encryption.decrypt(sample)
            except ValueError:
                return {
                    "status": "mismatch",
                    "message": "已保存的加密数据无法用当前密钥解开（密钥可能已被替换）",
                }
        store.set_config(FINGERPRINT_CONFIG_KEY, fp)
        return {"status": "ok"}
    if stored_fp == fp:
        return {"status": "ok"}
    return {
        "status": "mismatch",
        "message": "密钥与已保存数据不匹配（可能被替换或重新生成），旧密码/密钥已无法解密",
    }


def get_checked_encryption(store) -> PasswordEncryption:
    """加解密前必过的关卡：状态不是 ok 就不给密钥，不能拿错的密钥加密新数据、
    或去解密已经解不开的旧数据。"""
    status = check_encryption_status(store)
    if status["status"] == "unreadable":
        raise KeyFileError(status["message"])
    if status["status"] == "mismatch":
        raise EncryptionMismatchError(status["message"])
    return get_encryption()


def reset_encryption_key(store) -> str:
    """用户确认重置时调用，只管密钥本身（清空受影响业务数据是 RPC 层
    `encryption.reset` 的事，见 `Store.reset_encrypted_data`）：

    - unreadable：key_file 本身坏了/没了，删掉重新生成
    - mismatch：key_file 能读，当前就是一把有效新密钥（比如被自动重建过），
      不需要再 regenerate，直接采信它

    返回新指纹，调用方随后与清空业务数据一起写入同一个事务。
    """
    global _encryption
    status = check_encryption_status(store)
    if status["status"] == "unreadable":
        _encryption = PasswordEncryption.regenerate(
            key_file=_KEY_FILE,
            passphrase=_PASSPHRASE,
            fallback_salt=_FALLBACK_SALT,
        )
    return get_encryption().fingerprint


def require_password(server: dict) -> str:
    """连接前取密码；持久化的 `password_invalid` 标记为真时明确报错，而不是拿
    重置后已清空的密码去连 SMB。"""
    if server.get("password_invalid"):
        raise ValueError(
            f"服务器「{server.get('name', '')}」的密码需要重新输入"
            "（加密密钥已重置），请在服务器设置中重新输入密码"
        )
    return server.get("password") or ""

"""pybase.wechat.keychain —— 在 macOS 钥匙串里存 / 取 / 删微信账号主密钥。

账号主密钥是稳定的（除非微信把库换钥重建，见 mirror 的 salt_changed 告警），所以
抓一次存进钥匙串即可：之后解密 / 镜像 / 归档只要密钥 + 读库，跟 SIP 无关，SIP 可以
重新打开。只有真遇到换钥才需要在 SIP 关闭下重抓一次。

实现只调系统 `security` 命令，不引三方依赖，也不把密钥写进日志 / 明文文件。密钥以
十六进制存在一条 generic-password 条目里，service 固定为 SERVICE，account 用微信账号
目录名（如 Willy2011_0b0e），同一台机器上多个号互不覆盖。
"""
from __future__ import annotations

import subprocess

# 钥匙串条目的 service 名：取钥脚本与后台 worker 共用这一个常量来存 / 取。
SERVICE = "xxyi-wechat-key"


class KeychainError(Exception):
    """调用 `security` 命令失败，或存回来的不是合法密钥。"""


def save_key(account: str, key: bytes) -> None:
    """把 account 的主密钥（bytes）以 hex 存进钥匙串；同名条目已存在则覆盖（-U）。"""
    cmd = ["security", "add-generic-password", "-U",
           "-s", SERVICE, "-a", account, "-w", key.hex()]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise KeychainError(r.stderr.strip() or "security add-generic-password 失败")


def load_key(account: str) -> bytes | None:
    """从钥匙串取 account 的主密钥；没有该条目返回 None。首次被某个进程读回时，
    系统可能弹一次钥匙串授权，点"始终允许"即可。"""
    cmd = ["security", "find-generic-password", "-s", SERVICE, "-a", account, "-w"]
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        return None
    text = r.stdout.strip()
    try:
        return bytes.fromhex(text)
    except ValueError as exc:
        raise KeychainError(f"钥匙串里 {SERVICE}/{account} 存的不是合法 hex 密钥") from exc


def delete_key(account: str) -> bool:
    """删掉 account 的密钥条目；删成功返回 True，本来就没有返回 False。"""
    cmd = ["security", "delete-generic-password", "-s", SERVICE, "-a", account]
    return subprocess.run(cmd, capture_output=True, text=True).returncode == 0

"""pybase.wechat —— macOS 微信本地聊天记录的基础能力（仅限本机、本人账号）。

本文件是并行开发期的最小占位：子模块 `sqlcipher`/`mirror`/`archive`/`query`
与账号目录定位（`find_accounts`）由另一位协作者负责，合并时请以他写的
`__init__.py` 为准、把下面 `keycapture` 的延迟导出并进去。

- `keycapture`：取账号主密钥（截获进程内 PBKDF2 调用 + 校验），见该模块文档
"""

from __future__ import annotations


def __getattr__(name: str):
    if name in ("capture", "compile_hook", "prepare_app", "launch", "wait_for_key",
                "KeyCaptureError", "StepResult"):
        from . import keycapture
        return getattr(keycapture, name)
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


__all__ = [
    "capture",
    "compile_hook",
    "prepare_app",
    "launch",
    "wait_for_key",
    "KeyCaptureError",
    "StepResult",
]

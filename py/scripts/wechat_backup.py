#!/usr/bin/env python3
"""用钥匙串里存好的密钥，把微信聊天记录镜像 + 归档到一个持久目录（Mac only）。
**不需要 SIP**：只用密钥 + 只读微信库。首次是全量，之后每次跑都是增量更新。

前置：先跑过 wechat_savekey.py 把密钥存进钥匙串；装了 cryptography。

跑：
    cd <base 仓库根> && python3 py/scripts/wechat_backup.py
    # 自定义备份位置：python3 py/scripts/wechat_backup.py --work-dir ~/某处
    # 多账号：加 --account <账号目录名/路径/wxid>

产物（都在 work-dir 下）：
    mirror/        各库解密后的明文 SQLite 镜像
    archive.sqlite 只增不减的归档库（查询就查它）
    snap/          快照中转目录
默认 work-dir：~/Library/Application Support/xxyi/wechat/<账号名>
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

DEFAULT_BASE = Path.home() / "Library" / "Application Support" / "xxyi" / "wechat"


def _pick(accounts, want):
    if want is None:
        return accounts[0]
    for a in accounts:
        if want in (a["name"], a["path"]) or want == a["wxid"]:
            return a
    print(f"没找到账号 {want!r}；可选：{[a['name'] for a in accounts]}", file=sys.stderr)
    raise SystemExit(2)


def main() -> int:
    ap = argparse.ArgumentParser(description="用钥匙串密钥备份微信聊天记录到持久目录")
    ap.add_argument("--account", help="账号目录名/路径/wxid；默认取第一个")
    ap.add_argument("--work-dir", help="备份落脚目录；默认 ~/Library/Application Support/xxyi/wechat/<账号>")
    args = ap.parse_args()

    try:
        import cryptography  # noqa: F401
    except ImportError:
        print("缺 cryptography：python3 -m pip install --user cryptography", file=sys.stderr)
        return 2

    import pybase.wechat as wx

    accounts = wx.find_accounts()
    if not accounts:
        print("找不到微信账号目录；微信装了并登录过吗？", file=sys.stderr)
        return 1
    acc = _pick(accounts, args.account)

    key = wx.load_key(acc["name"])
    if key is None:
        print(f"钥匙串里没有 {acc['name']} 的密钥；先跑 py/scripts/wechat_savekey.py 存一次。",
              file=sys.stderr)
        return 3

    work = Path(args.work_dir).expanduser() if args.work_dir else DEFAULT_BASE / acc["name"]
    work.mkdir(parents=True, exist_ok=True)
    print(f"账号：{acc['name']}")
    print(f"备份目录：{work}\n开始同步（首次全量，之后增量）……")

    res = wx.sync(acc["path"], key, str(work),
                  progress=lambda phase, done, total: print(f"  [{phase}] {done}/{total}"))

    for e in res["errors"]:
        print(f"  ! {e}")
    for w in res["warnings"]:
        print(f"  (warning) {w}")
    print(f"\n同步 ok={res['ok']}  本次新增消息={res['new_messages']}  耗时={res['elapsed']:.2f}s")
    print(f"归档库：{res['archive']}")

    reader = wx.ArchiveReader(res["archive"])
    chats = reader.chats()
    print(f"\n归档里共有 {len(chats)} 个会话，最近 10 个：")
    for c in chats[:10]:
        print(f"  {c}")
    print("\n备份完成 ✅  再次运行本脚本即增量更新。查询就读上面那个 archive.sqlite。")
    return 0 if res["ok"] else 4


if __name__ == "__main__":
    raise SystemExit(main())

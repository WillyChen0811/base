#!/usr/bin/env python3
"""手动验证脚本（Mac only）：把微信「取密钥 → 同步镜像/归档 → 只读查询」整条链路走一遍，
证明第一批核心库在真机上通。只读你自己的微信，不改原版 WeChat.app，密钥不落盘。

前置条件：
  1. **SIP 必须关闭**（csrutil status 显示 disabled）。Apple Silicon 关 SIP 要进恢复模式，
     脚本做不了，得手动：关机 → 长按开机键进「选项」→ 实用工具/终端 → `csrutil disable` → 重启。
  2. 微信已登录、正在运行（抓钥靠一份重签名副本启动时解库，触发 CCKeyDerivationPBKDF）。
  3. 装了 cryptography：`python3 -m pip install --user cryptography`。

跑：
    cd <base 仓库根> && python3 py/scripts/wechat_verify.py
    # 多账号时指定：python3 py/scripts/wechat_verify.py --account <账号目录名或路径>

这个脚本只做手动验证，不进 pytest（CI 里没有真机微信，也没关 SIP）。
"""
from __future__ import annotations

import argparse
import sys
import tempfile
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _pick(accounts: list[dict], want: str | None) -> dict:
    if want is None:
        return accounts[0]
    for a in accounts:
        if want in (a["name"], a["path"]) or want == a["wxid"]:
            return a
    print(f"没找到账号 {want!r}；可选：{[a['name'] for a in accounts]}", file=sys.stderr)
    raise SystemExit(2)


def main() -> int:
    ap = argparse.ArgumentParser(description="微信取密钥→同步→查询 真机验证")
    ap.add_argument("--account", help="账号目录名/路径/wxid；默认取第一个")
    args = ap.parse_args()

    try:
        import cryptography  # noqa: F401
    except ImportError:
        print("缺 cryptography，先装：python3 -m pip install --user cryptography", file=sys.stderr)
        return 2

    import pybase.wechat as wx

    # 1) 找账号
    accounts = wx.find_accounts()
    if not accounts:
        print("找不到微信账号目录；微信装了并登录过吗？", file=sys.stderr)
        return 1
    print(f"找到 {len(accounts)} 个账号：")
    for a in accounts:
        print(f"  - {a['name']}  (wxid={a['wxid']})  {a['path']}")
    acc = _pick(accounts, args.account)
    print(f"\n使用：{acc['name']}\n")

    # 2) 抓密钥（重签名副本 + DYLD 注入；原版只读不碰；密钥只经返回值）
    print("开始抓密钥：会启动一份重签名的微信副本，请耐心等它完成解库……")
    cap = wx.capture(account_dir=acc["path"], progress=lambda ph, m: print(f"  [{ph}] {m}"))
    if not cap["ok"]:
        print(f"\n抓钥失败：{cap['error']}", file=sys.stderr)
        return 3
    key = bytes.fromhex(cap["key_hex"])
    print(f"\n抓到密钥 OK（{len(key)} 字节，已 verify_key 校验）\n")

    # 3) 完整同步到临时工作目录（退出即删）
    with tempfile.TemporaryDirectory(prefix="wxverify_") as work:
        print(f"同步到临时目录 {work} …")
        res = wx.sync(acc["path"], key, work,
                      progress=lambda phase, done, total: print(f"  [{phase}] {done}/{total}"))
        for e in res["errors"]:
            print(f"  ! {e}")
        for w in res["warnings"]:
            print(f"  (warning) {w}")
        print(f"\n同步 ok={res['ok']}  新增消息={res['new_messages']}  耗时={res['elapsed']:.2f}s")
        print(f"归档库：{res['archive']}")

        # 4) 只读查询，证明库真能读
        chats = wx.ArchiveReader(res["archive"]).chats()[:10]
        print(f"\n读到 {len(chats)} 个会话（前 10）：")
        for c in chats:
            print(f"  {c}")

    print("\n全链路验证完成 ✅  临时目录已清理，密钥未落盘。")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())

#!/usr/bin/env python3
"""抓一次微信账号主密钥，存进 macOS 钥匙串（Mac only）。存好后就能重新打开 SIP：
之后的解密 / 镜像 / 归档只用存下来的密钥 + 读库，跟 SIP 无关。

前置条件（跟 wechat_verify.py 一样）：
  1. **SIP 必须关闭**（抓钥要往进程注入；这是唯一需要关 SIP 的一步）。
  2. 微信已登录、正在运行前请先**彻底退出原版微信**（副本和原版同 id，开着会冲突崩溃）。
  3. 装了 cryptography：`python3 -m pip install --user cryptography`。

跑：
    cd <base 仓库根> && python3 py/scripts/wechat_savekey.py
    # 多账号：python3 py/scripts/wechat_savekey.py --account <账号目录名/路径/wxid>

抓到的密钥经 verify_key 校验后存进钥匙串（service=xxyi-wechat-key，account=账号目录名）。
后台 worker 以后用 pybase.wechat.load_key(account) 读回。密钥不打印、不落明文文件。
"""
from __future__ import annotations

import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))


def _pick(accounts, want):
    if want is None:
        return accounts[0]
    for a in accounts:
        if want in (a["name"], a["path"]) or want == a["wxid"]:
            return a
    print(f"没找到账号 {want!r}；可选：{[a['name'] for a in accounts]}", file=sys.stderr)
    raise SystemExit(2)


def main() -> int:
    ap = argparse.ArgumentParser(description="抓微信主密钥并存进 macOS 钥匙串")
    ap.add_argument("--account", help="账号目录名/路径/wxid；默认取第一个")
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
    print(f"找到 {len(accounts)} 个账号：")
    for a in accounts:
        print(f"  - {a['name']}  (wxid={a['wxid']})")
    acc = _pick(accounts, args.account)
    print(f"\n使用：{acc['name']}\n")

    print("开始抓密钥：会启动一份重签名的微信副本，请耐心等它完成解库（别按 Ctrl+C）……")
    cap = wx.capture(account_dir=acc["path"], progress=lambda ph, m: print(f"  [{ph}] {m}"))
    if not cap["ok"]:
        print(f"\n抓钥失败：{cap['error']}", file=sys.stderr)
        return 3
    key = bytes.fromhex(cap["key_hex"])

    try:
        wx.save_key(acc["name"], key)
    except wx.KeychainError as exc:
        print(f"\n抓到了密钥但存钥匙串失败：{exc}", file=sys.stderr)
        return 4

    # 读回确认
    back = wx.load_key(acc["name"])
    ok = back == key
    print(f"\n密钥已存进钥匙串（service={wx.keychain.SERVICE}, account={acc['name']}），"
          f"读回校验{'通过 ✅' if ok else '失败 ❌'}")
    print("现在可以重新打开 SIP 了——之后的同步只用这把存好的密钥，不再需要关 SIP。")
    print("（只有极少数情况微信把库换钥重建时，才需在 SIP 关闭下重跑本脚本一次。）")
    return 0 if ok else 5


if __name__ == "__main__":
    raise SystemExit(main())

"""websubmit 的出网方式：一律跟系统走，不经 wgtund，没有自己的网络设定。

pybase 的外连（SMB、AI 客户端、RPC/office 客户端等）走 `pybase.wgnet`：进程环境里有
`PYBASE_WGNET_PROXY` 就转给 wgtund 的 SOCKS5 口。wgtund 那套是 XXYI 的——XXYI 启动时
把这两个变量写进自己的环境，从它的环境拉起的 websubmit 进程会悄悄跟着走 wgtund
（传档找目录要列几千次目录，每次往返多绕一跳，打开对话框明显变慢）。

所以 websubmit 的每个**进程入口**（filecore 两个入口、backend 的 lifespan）一开始就调
`use_direct_network()`：清掉代理、关掉 strict，FileCore/backend 再起的子进程也跟着直连。

**只能在入口调，不能放进模块 import 时执行**：XXYI 会 import websubmit 的代码，
import 时清掉就把 XXYI 自己的 wgtund 设置也一起清了。
"""


def use_direct_network() -> None:
    """清掉继承来的 wgtund 代理设置。**绝不抛异常**：这一步失败不能让进程起不来。

    装的 pybase 早于 wgnet（2026-10-17 之前，backend 按 requirements 从 git 装的不是 -e，
    停在安装那天的版本）时 import 不到——那样的 pybase 外连本来就是系统直连，什么都不用做。
    """
    import logging
    import os

    try:
        from pybase import wgnet
    except ImportError:
        # 没有 wgnet 就不会经 wgtund；环境变量照样清掉，免得子进程装了新 pybase 又走回去
        os.environ.pop("PYBASE_WGNET_PROXY", None)
        os.environ["PYBASE_WGNET_STRICT"] = "0"
        return
    try:
        wgnet.configure(None, strict=False)
    except Exception:                                    # noqa: BLE001
        logging.getLogger(__name__).exception("清除 wgtund 代理设置失败（不影响启动）")

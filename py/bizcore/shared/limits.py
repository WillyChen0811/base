"""显式限量：后台自动跑 / 谁都能调的接口，缺省一律限量；不限量只给有人守着的手工入口，
而且必须由调用方显式要求（limit=0），不能靠缺省。

返回里带 total / truncated，让界面能告诉用户"只给了前 N 份，还有更多"。
"""

from typing import Any, Dict, List, Tuple

# 列服务器上一个项目的报告：一个项目 4-报告 下通常几份到几十份，200 与
# archive 里其他列表的上限同量级，正常用不到、只防异常目录
LIST_REMOTE_LIMIT = 200

# 项目目录表（shared/remote_dirs）一次对账最多读几个索引目录行。按层读、项目夹不往下钻，
# 读的行数约等于「项目夹 + 容器 + 容器的子目录」：真实规模（约 1500 个项目夹）几千行，
# 5 万是十倍余量；超过就整次不做（读一半就对账会把没读到的当成没了删掉）
PROJECT_DIRS_REBUILD_LIMIT = 50000
# 找项目时一次最多核实几个命中（每个一次 exists）；编号太泛命中一大片时不逐个问服务器
PROJECT_DIRS_VERIFY_LIMIT = 10
# 一次查一批编号（传档清理页 archive.scanRemote，常常几百个）时每个编号最多核实几个命中。
# 一个编号正常最多三处（公共在办 / 个人在办 / 存档）各一个，3 够用；再多就是编号太泛，按索引给
PROJECT_DIRS_BATCH_VERIFY_LIMIT = 3
# 查项目目录表时每个编号最多取几行；一个编号正常就一两个目录
PROJECT_DIRS_LOOKUP_LIMIT = 200


def cap(items: List[Any], limit: int) -> Tuple[List[Any], Dict[str, Any]]:
    """按 limit 截取。limit>0 取前 limit 个；limit==0 = 显式不限；负数抛错。

    Returns:
        (shown, meta)，meta = {"total": 总数, "truncated": 是否被截断, "limit": 实际限量}
    """
    limit = int(limit)
    if limit < 0:
        raise ValueError("limit 不能为负数；0 表示显式不限量")
    total = len(items)
    shown = items if limit == 0 else items[:limit]
    return shown, {"total": total, "truncated": len(shown) < total, "limit": limit}

"""跑之前，把这次要用的并发数与运行时间**直接写进 jmx**。

原先走的是 JMeter 的属性函数：jmx 里写 `${__P(users,1)}`，跑的时候 `-Jusers=500`
传进去。那条路是"跑起来才知道对不对"，而且**很容易在不知不觉间失效**：

- 用 JMeter GUI 打开保存一次，它按自己的 schema 写回，`stringProp` 的 scheduler
  变回 `boolProp`，属性函数没了；调度器没勾还会把 `ThreadGroup.duration` 整个删掉。
- 于是要有个「修好这个脚本」的按钮去把它改回来，而这个按钮本身又会漏改、
  会跟"检查"的判据对不上——修完还是灰的，用户干瞪眼。

所以整套撤掉：**这次跑 500 个用户、跑 200 秒，就把 500 和 200 写进文件里**。
打开 jmx 一眼就能核对，跟 JMeter GUI 手写的脚本长得一模一样，它再怎么保存也
不会把数字改没。命令行不再带 `-Jusers/-Jramp/-Jloops/-Jscheduler/-Jduration`。

代价是每次跑之前脚本文件会被改一下（并发/时间那几个数），这正是**想要的**：
文件里写的就是这次真跑的。

**按 XML 树改，不做文本替换**：jmx 里同名属性在别的元素下也有
（`LoopController.loops` 在别的控制器里也叫这个名字），只有线程组自己那几个该动。
**缺了就补一个**：JMeter 关掉调度器时会把 `ThreadGroup.duration` 删掉，
只改不建的话这份脚本永远设不上时间。

**只动主线程组 `ThreadGroup`，setUp/tearDown 一律不碰**。早先把
`SetupThreadGroup`/`PostThreadGroup` 也一起写，实测 500 并发 200 秒时：

    准备数据(SetupThreadGroup) → threads=500 duration=200 loops=-1 scheduler=true
    主(ThreadGroup)            → threads=500 duration=200 loops=-1 scheduler=true

而 setUp 组在 JMeter 里是**跑完才开始主测试**的，`loops=-1` 加 200 秒调度器就是
让它先用 500 个线程压满 200 秒——一次「开始压测」变成 400 秒，前 200 秒的采样还
全进了同一份 jtl，做出来的附表数字整个是错的，而界面上一个字都不会提。
setUp/tearDown 要开几个线程、跑几轮，是脚本作者为"准备数据/收尾"设计的，
不是"这次跑多少并发"要回答的问题。
"""

from __future__ import annotations

from typing import List, Optional

from lxml import etree

# JMeter 的线程组有好几种（还有 SetupThreadGroup / PostThreadGroup），
# 但**这次跑多少并发**说的只有主线程组这一种，见模块说明
_THREAD_GROUP_TAG = "ThreadGroup"


def apply(jmx_path: str, users: int = 1, ramp: int = 1, duration_s: int = 0,
          loops: Optional[int] = None) -> dict:
    """把并发/递增/时长/循环写进主线程组。

    口径与运行页一一对应：

        填了运行时间   → 开调度器、duration=秒数、循环 -1（跑不完，到点停）
        没填运行时间   → 关调度器、duration=0、循环 1（每个线程跑一遍）

    `loops` 一般不用传（按上面推），试跑那种要固定跑一遍的可以显式给 1。
    """
    try:
        tree = etree.parse(jmx_path)
    except (OSError, etree.XMLSyntaxError) as e:
        return {"ok": False, "error": f"读不了这个脚本：{e}"}

    duration_s = max(0, int(duration_s or 0))
    scheduled = duration_s > 0
    if loops is None:
        loops = -1 if scheduled else 1

    groups = _thread_groups(tree)
    if not groups:
        # 说清是"主"线程组：文件里明明有 SetupThreadGroup 时，笼统一句"没有线程组"
        # 会让人去 jmx 里找一个不存在的东西——而这句是硬挡住「开始压测」的
        return {"ok": False, "error": "这个脚本里没有主线程组（setUp/tearDown 组不算）"}

    for tg in groups:
        _set(tg, "ThreadGroup.num_threads", str(max(1, int(users or 1))))
        _set(tg, "ThreadGroup.ramp_time", str(max(0, int(ramp or 0)) or 1))
        # scheduler 用 boolProp——**这是 JMeter 自己的写法**，它保存时不会改动，
        # 也就不会再出现"用 GUI 存一次，设置就没了"
        _set(tg, "ThreadGroup.scheduler", "true" if scheduled else "false",
             tag="boolProp")
        _set(tg, "ThreadGroup.duration", str(duration_s))
        holder = _loop_controller(tg)
        if holder is not None:
            _set(holder, "LoopController.loops", str(int(loops)))
            # 循环 -1 时 GUI 上的"永远"要勾上，否则打开脚本看到的是"循环 -1 次"，
            # 跟实际行为对得上但没人这么读
            _set(holder, "LoopController.continue_forever",
                 "true" if int(loops) < 0 else "false", tag="boolProp")

    try:
        tree.write(jmx_path, encoding="UTF-8", xml_declaration=True)
    except OSError as e:
        return {"ok": False, "error": f"写不回去：{e}"}

    return {"ok": True, "users": int(users or 1), "ramp": int(ramp or 1),
            "duration_s": duration_s, "loops": int(loops),
            "scheduler": scheduled, "n_groups": len(groups)}


def read(jmx_path: str) -> dict:
    """脚本里现在写的是多少。界面用它核对"文件里的" 与 "我填的"对不对得上。

    **也只看主线程组**：`apply` 只写它，读的时候却把 setUp 组的数报上来，
    界面就会说"文件里写的与你填的对不上"，而实际是对得上的。

    `groups` 是**逐组**的清单（`apply` 改的就是这些组）；顶层那几个键是第一组的
    值，给只需要显示一组的老调用方用。
    """
    try:
        tree = etree.parse(jmx_path)
    except (OSError, etree.XMLSyntaxError):
        return {"ok": False}
    groups = []
    for tg in _thread_groups(tree):
        holder = _loop_controller(tg)
        groups.append({
            "name": tg.get("testname") or "",
            "users": _text(tg, "ThreadGroup.num_threads"),
            "ramp": _text(tg, "ThreadGroup.ramp_time"),
            "scheduler": (_text(tg, "ThreadGroup.scheduler") or "").lower() == "true",
            "duration_s": _text(tg, "ThreadGroup.duration"),
            "loops": _text(holder, "LoopController.loops") if holder is not None else "",
        })
    if not groups:
        return {"ok": False}
    # 顶层那几个键仍是第一组的值（界面核对"文件里的"与"我填的"用它）；
    # **判"要不要改写"必须看 `groups` 逐组**——`apply` 改的是所有主线程组，
    # 只看第一组的话，第一组恰好对得上、第二组不对时会一声不响地改掉它。
    return {"ok": True, "groups": groups, **{k: v for k, v in groups[0].items()
                                             if k != "name"}}


# ---------------------------------------------------------------- 内部

def _thread_groups(tree) -> List[etree._Element]:
    """主线程组。`iter()` 认的是标签全等，`SetupThreadGroup` 不会被它捎上。"""
    return list(tree.getroot().iter(_THREAD_GROUP_TAG))


def _loop_controller(tg):
    """线程组内层那个 LoopController（`ThreadGroup.main_controller` 底下）。
    循环次数得挂进去，挂在线程组下面 JMeter 读不到，等于没设。"""
    for el in tg.iter():
        if el.get("name") == "ThreadGroup.main_controller":
            return el
    return None


def _find(parent, name: str):
    """**在这个元素里面找**，不是全文档找：同名属性在别的控制器下也有。"""
    for el in parent.iter():
        if el.get("name") == name and el.tag.endswith("Prop"):
            return el
    return None


def _text(parent, name: str) -> str:
    el = _find(parent, name)
    return (el.text or "").strip() if el is not None else ""


def _set(parent, name: str, value: str, tag: str = "stringProp") -> None:
    """写一个属性，**没有就补一个**。

    JMeter 读属性是按 name 找的，新补的挂在末尾就行；缩进取 `parent.text`
    （子元素之间那段空白）——沿用上一个兄弟的 tail 会少两格，那是闭标签的缩进，
    而 jmx 是会被打开看的。
    """
    el = _find(parent, name)
    if el is None:
        sib = parent.text if (parent.text or "").strip() == "" else None
        el = etree.SubElement(parent, tag)
        el.set("name", name)
        prev = el.getprevious()
        if prev is not None:
            el.tail = prev.tail       # 原来的闭标签缩进归新元素
            if sib:
                prev.tail = sib       # 上一个兄弟改成缩进新元素
    el.tag = tag
    el.text = value

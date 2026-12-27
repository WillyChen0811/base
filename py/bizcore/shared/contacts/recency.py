"""排序：时间优先，次数只用来防笔误

**次数不能当推荐依据**。客户会搬家——在观日路待三年、去年搬走，旧地址的
次数永远压着新地址，照次数推荐就一直推一个已经搬走的地方。

所以列表**按最近用过的时间倒序**，看得见哪个新、哪个用得多。只有"默认帮你
选中哪一条"用一条防呆规则：最近那条累计满 5 次才自动选它，否则仍选用得最多
的那条——一两次笔误顶不上来，真搬家了几个月内自然就切过去。

**不自动合并写法。** 同一个地址写成「厦门市软件园二期…」「福建省厦门市软件园
二期…」是常事,但同一栋楼不同层是不同部门、确实是不同地址,机器分不清这两种
情况。所以一条不落地都列出来,只在旁边提一句"这几条像是同一处",合不合并由人点。
"""
import re
from typing import Dict, List, Optional

# 最近那条累计满几次就直接帮你选中（连着填错这么多次的概率很低）
PROMOTE_AFTER = 5

_NOISE = re.compile(r"[\s，,、。．.·\-—－()（）]")
_ADMIN = re.compile(
    r"^(中国|中华人民共和国)?"
    r"(北京|天津|上海|重庆|福建|广东|浙江|江苏|山东|河南|河北|湖南|湖北|江西|安徽|"
    r"四川|陕西|山西|辽宁|吉林|黑龙江|云南|贵州|广西|甘肃|青海|海南|宁夏|新疆|西藏|"
    r"内蒙古)?省?"
)


_CITY = re.compile(r"^[一-龥]{2,4}(市|自治州)")
_DISTRICT = re.compile(r"^[一-龥]{2,5}(区|县|新区|开发区|高新区)")


def _core(value: str) -> str:
    """去标点空白，剥掉省/市/区这些前缀——只用于"像不像"的提醒，不用于合并

    同一处地址前面挂几级行政区划全凭手感：「厦门火炬高新区软件园二期…」
    「福建省厦门市思明区软件园二期…」是同一个地方。剥到主体才比得出像不像。
    """
    text = _ADMIN.sub("", _NOISE.sub("", value or ""), count=1)
    for _ in range(3):  # 市、区、再一层开发区（「厦门市火炬高新区…」）
        stripped = _CITY.sub("", text, count=1)
        if stripped == text:
            stripped = _DISTRICT.sub("", text, count=1)
        if stripped == text or not stripped:
            break
        text = stripped
    return text


def looks_similar(a: str, b: str) -> bool:
    """两条像不像同一处——**只用来提醒，不据此合并**

    互为子串就提示。会有误报（同一栋不同楼层也会互相包含），所以摆给人看，
    人知道自己那些客户是怎么回事，机器不知道。
    """
    ka, kb = _core(a), _core(b)
    if not ka or not kb or ka == kb:
        return bool(ka and ka == kb)
    if min(len(ka), len(kb)) < 6:
        return False
    return ka in kb or kb in ka


def rank(observations: List[Dict], key: str = "value",
         ym_key: str = "report_ym",
         promote_after: int = PROMOTE_AFTER) -> List[Dict]:
    """把一组观测排成候选列表（原文照列，一条不合并）

    Args:
        observations: 同一个维度上的历次观测（如某公司历次填的地址），
            每条要有 value 与 report_ym。

    Returns:
        [{value, count, first_ym, last_ym, is_latest, is_default, similar}]
        顺序 = 最近用过的在前；similar 是"看着像同一处"的其它写法，供提醒。
    """
    rows = [o for o in observations if (o.get(key) or "").strip()]
    if not rows:
        return []

    stats: Dict[str, Dict] = {}
    for row in rows:
        value = row[key]
        ym = row.get(ym_key) or ""
        entry = stats.setdefault(value, {
            "value": value, "count": 0, "first_ym": ym, "last_ym": ym,
        })
        entry["count"] += 1
        if ym > entry["last_ym"]:
            entry["last_ym"] = ym
        if ym and (not entry["first_ym"] or ym < entry["first_ym"]):
            entry["first_ym"] = ym

    items = list(stats.values())
    # 最近用过的排前面；同期的次数多的在前
    items.sort(key=lambda e: (e["last_ym"], e["count"]), reverse=True)

    latest = items[0]
    latest["is_latest"] = True
    for item in items[1:]:
        item["is_latest"] = False

    # 默认选中：最近那条满 5 次才敢直接用，否则还是用得最多的那条
    if latest["count"] >= promote_after:
        default = latest
    else:
        default = max(items, key=lambda e: (e["count"], e["last_ym"]))
    for item in items:
        item["is_default"] = item is default

    # 提醒（不合并）：每条列出看着像同一处的其它写法
    for item in items:
        item["similar"] = [o["value"] for o in items
                           if o is not item and looks_similar(item["value"], o["value"])]
    return items


def grouped(observations: List[Dict], **kwargs) -> List[Dict]:
    """给界面用的分组视图：像是同一处的凑成一组占一个位置，展开才看明细

    **数据仍然一条不合并**，这一层只管"第一眼看得见"：同一处地址被写成五种
    写法时，每种各摊到一两次，按单条排全都挤不进前几行——而它其实是这家公司
    最近一直在用的地方。所以按组累计次数、按组内最近时间排，列表只显示三行
    也能保证这一组在里面；点开还是原样五条，谁是谁一目了然。

    Returns:
        [{value(代表写法), count(组内合计), last_ym, first_ym, entries(组内明细),
          is_default, is_latest, variant_count}]
    """
    items = rank(observations, **kwargs)
    if not items:
        return []

    # 相似关系传递地连成一组（A像B、B像C 就归一组）；宁可多归一起，
    # 反正展开看得到每一条，也不会替用户改数据
    parent = {item["value"]: item["value"] for item in items}

    def find(value):
        while parent[value] != value:
            parent[value] = parent[parent[value]]
            value = parent[value]
        return value

    for item in items:
        for other in item["similar"]:
            if other in parent:
                a, b = find(item["value"]), find(other)
                if a != b:
                    parent[a] = b

    buckets: Dict[str, List[Dict]] = {}
    for item in items:
        buckets.setdefault(find(item["value"]), []).append(item)

    groups = []
    for entries in buckets.values():
        # 代表**必须是点下去会填进报告的那一条**（组内的默认值），否则看到的
        # 写法和填进去的写法不是同一个，用户会以为填错了。组里没有默认值时
        # （默认值落在别的组）才退回用最近在用的那条当代表。
        entries.sort(key=lambda e: (e["last_ym"], e["count"]), reverse=True)
        head = next((e for e in entries if e["is_default"]), entries[0])
        # 明细里代表排最前，剩下的仍按最近在用排
        entries = [head] + [e for e in entries if e is not head]
        groups.append({
            "value": head["value"],
            "count": sum(e["count"] for e in entries),
            "last_ym": max(e["last_ym"] for e in entries),
            # 报告编号和报告日期里都取不到年月时 first_ym 是空的，
            # 整组都取不到就没有起始年月可言（default 不能省，否则 min() 抛 ValueError）
            "first_ym": min((e["first_ym"] for e in entries if e["first_ym"]), default=""),
            "variant_count": len(entries),
            "entries": entries,
            "is_latest": any(e["is_latest"] for e in entries),
            "is_default": any(e["is_default"] for e in entries),
        })

    groups.sort(key=lambda g: (g["last_ym"], g["count"]), reverse=True)
    return groups


def default_value(observations: List[Dict], **kwargs) -> Optional[str]:
    """一键填入时先填哪个（人仍可在列表里换、也可以自己手打）"""
    ranked = rank(observations, **kwargs)
    for item in ranked:
        if item["is_default"]:
            return item["value"]
    return ranked[0]["value"] if ranked else None

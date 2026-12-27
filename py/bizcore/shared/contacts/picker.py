"""从存档事实行里"拼画像"：定一个，其余的候选跟着收窄

真实情况是多对多——大公司几十个联系人、好几个办公地，同一个人还可能挂在
母公司和子公司底下。所以这里**不挑"正确值"**，只做一件事：按你已经定下的
条件过滤，把还没定的那几格的候选按相关度排出来，让你一步步选完。

身份的定法（真实数据打出来的）：
- **人 = 姓名 + 公司**。电话记不住、还会换（实测有人三个号），是属性不是身份。
- **地点分两类**：办公地址与测试地点各算各的，同一串地址两边都出现过很正常。

排序不在这里定规矩，一律交给 recency：时间优先（客户会搬家、会换人，次数多的
往往是旧的），最近那条累计满 5 次才自动选中，像是同一处的凑成一组占一行。
"""
from typing import Dict, List, Optional

from .recency import default_value, grouped, rank

# 四个可以"定"下来的维度
PICK_KEYS = ("company", "person", "address", "site")

PERSON_SEP = "@"  # 人的身份键：姓名@公司


def person_key(name: str, company: str) -> str:
    return f"{name}{PERSON_SEP}{company}"


def split_person(key: str) -> tuple:
    name, _, company = (key or "").partition(PERSON_SEP)
    return name, company


def subject_of(kind: str, value: str) -> str:
    """判断层里对象的写法：person:姓名@公司 / company:名称 / place:地址"""
    return f"{kind}:{value}"


def apply_decisions(rows: List[Dict], decisions: List[Dict]) -> List[Dict]:
    """把人工判断叠到派生数据上

    same 把一个身份归到另一个（"这两个名字是同一个人"），在聚合之前就替换掉，
    这样次数才会合并到一处；hide 在出候选时才滤（这里只登记）。
    """
    same: Dict[str, str] = {}
    for item in decisions or []:
        if item.get("action") == "same" and item.get("target"):
            same[item["subject"]] = item["target"]
    if not same:
        return rows

    def resolve(kind: str, value: str) -> str:
        seen = set()
        current = value
        while current:
            target = same.get(subject_of(kind, current))
            if not target or target in seen:  # 成环时就地停下，不死循环
                break
            seen.add(target)
            current = target.split(":", 1)[1] if ":" in target else target
        return current

    merged = []
    for row in rows:
        item = dict(row)
        if item.get("client_company"):
            item["client_company"] = resolve("company", item["client_company"])
        if item.get("contact_person") and item.get("client_company"):
            key = resolve("person", person_key(item["contact_person"], item["client_company"]))
            name, company = split_person(key)
            item["contact_person"] = name or item["contact_person"]
            if company:
                item["client_company"] = company
        # 办公地址与测试地点共用 place: 这个命名空间（同一串地址两边都可能出现），
        # 所以两边都要归一——只改一边的话，同一条"这两处是同一个"在单位地址列表里
        # 合并了、在测试地点列表里还是分开的，两个列表的次数对不上
        if item.get("client_address"):
            item["client_address"] = resolve("place", item["client_address"])
        if item.get("test_site"):
            item["test_site"] = resolve("place", item["test_site"])
        merged.append(item)
    return merged


def _hidden_pinned(decisions: List[Dict]) -> tuple:
    hidden = {d["subject"] for d in decisions or [] if d.get("action") == "hide"}
    pinned = {d["subject"] for d in decisions or [] if d.get("action") == "pin"}
    return hidden, pinned


def _matches(row: Dict, picked: Dict) -> bool:
    company = picked.get("company")
    if company and row.get("client_company") != company:
        return False
    person = picked.get("person")
    if person:
        name, person_company = split_person(person)
        if row.get("contact_person") != name:
            return False
        # 人的身份带公司，所以定了人就等于定了公司
        if person_company and row.get("client_company") != person_company:
            return False
    address = picked.get("address")
    if address and row.get("client_address") != address:
        return False
    site = picked.get("site")
    if site and row.get("test_site") != site:
        return False
    return True


def _observations(scope: List[Dict], field: str, keyword: str = "",
                  hidden=frozenset(), kind: str = "place") -> List[Dict]:
    """把某一格的历次填写摊成观测序列，交给 recency 去排

    连续性只有在时间序列上才数得出来，所以这里给的是**一条条原始观测**
    而不是聚合结果。hide 掉的值在这一步就剔走，剔完次数才是对的。
    """
    needle = (keyword or "").strip().lower()
    result = []
    for row in scope:
        value = (row.get(field) or "").strip()
        if not value:
            continue
        if needle and needle not in value.lower():
            continue
        if subject_of(kind, value) in hidden:
            continue
        result.append({"value": value, "report_ym": row.get("report_ym") or ""})
    return result


def _pin_first(items: List[Dict], kind: str, pinned) -> List[Dict]:
    """钉死的排最前。其余顺序是 recency 排好的（时间优先），不再动"""
    if not pinned:
        return items
    for item in items:
        values = [item["value"]] + [e["value"] for e in item.get("entries", [])]
        item["pinned"] = any(subject_of(kind, v) in pinned for v in values)
    items.sort(key=lambda e: 0 if e.get("pinned") else 1)
    return items


def candidates(rows: List[Dict], picked: Optional[Dict] = None,
               keyword: str = "", decisions: Optional[List[Dict]] = None,
               limit: int = 30) -> Dict:
    """按已定条件收窄，给出还没定的那几格的候选

    排序一律走 recency（时间优先、满 5 次才升第一、像是同一处的凑成一组），
    这里只管过滤与拼装——两套排序规矩并存的话，同一条值排第几就取决于
    走了哪个函数。

    Args:
        rows: 存档事实行
        picked: 已经定下的 {company/person/address/site}，缺的就是还没定的
        keyword: 搜索词，**只在还没定的维度上**做包含匹配。已经定了公司再打
            人名，若拿这个词去筛公司列表，那一列会整个变空，看着像刚才的
            选择丢了。
        decisions: 人工判断（同一人/别再推荐/钉最前）

    Returns:
        {matched: 命中报告数, companies/people/addresses/sites: [...],
         suggestion: 建议填进报告的那几格}
    """
    picked = {k: v for k, v in (picked or {}).items() if v}
    decisions = decisions or []
    rows = apply_decisions(rows, decisions)
    hidden, pinned = _hidden_pinned(decisions)

    scope = [r for r in rows if _matches(r, picked)]

    def word_for(dimension: str) -> str:
        """已经定下的那一维不再受搜索词影响"""
        return "" if picked.get(dimension) else keyword

    def cut(items):
        return items[:limit] if limit else items

    companies = grouped(_observations(scope, "client_company", word_for("company"),
                                      hidden, "company"))
    addresses = grouped(_observations(scope, "client_address", word_for("address"),
                                      hidden, "place"))
    sites = grouped(_observations(scope, "test_site", word_for("site"),
                                  hidden, "place"))

    return {
        "matched": len(scope),
        "picked": picked,
        "companies": cut(_pin_first(companies, "company", pinned)),
        "people": cut(_pin_first(_people(scope, word_for("person"), hidden), "person", pinned)),
        "addresses": cut(_pin_first(addresses, "place", pinned)),
        "sites": cut(_pin_first(sites, "place", pinned)),
        "suggestion": suggestion(scope),
    }


def _people(scope: List[Dict], keyword: str, hidden) -> List[Dict]:
    """人的候选：身份是姓名+公司，电话/邮箱是挂在人身上的属性

    人名不像地址那样有多种写法，所以不做"像是同一处"的分组（同名不同公司
    是两个人，要不要当成一个人由用户点，走 same 判断）。电话/邮箱同样按
    时间优先排——换了号之后，旧号不该再排在最前面。
    """
    needle = (keyword or "").strip().lower()
    buckets: Dict[str, Dict] = {}
    for row in scope:
        name, company = row.get("contact_person"), row.get("client_company")
        if not name:
            continue
        key = person_key(name, company or "")
        if needle and needle not in key.lower():
            continue
        if subject_of("person", key) in hidden:
            continue
        entry = buckets.setdefault(key, {
            "value": key, "name": name, "company": company or "",
            "observations": [], "phones": [], "emails": [],
        })
        ym = row.get("report_ym") or ""
        entry["observations"].append({"value": key, "report_ym": ym})
        for field, bucket in (("phone", "phones"), ("email", "emails")):
            if row.get(field):
                entry[bucket].append({"value": row[field], "report_ym": ym})

    items = []
    for entry in buckets.values():
        ranked = rank(entry["observations"])
        head = ranked[0] if ranked else {"count": 0, "last_ym": "", "first_ym": ""}
        items.append({
            "value": entry["value"],
            "name": entry["name"],
            "company": entry["company"],
            "count": len(entry["observations"]),
            "last_ym": head["last_ym"],
            "first_ym": head["first_ym"],
            "phones": [p["value"] for p in rank(entry["phones"])],
            "emails": [e["value"] for e in rank(entry["emails"])],
        })
    items.sort(key=lambda e: (e["last_ym"], e["count"]), reverse=True)
    return items


def suggestion(scope: List[Dict]) -> Dict:
    """当前范围里建议填入的一组值

    每一格都按时间优先挑（default_value）：搬了家、换了号之后，次数最多的
    往往是旧的。只是个起点，填进表单后每一格都还能改。
    """
    def pick(field: str) -> str:
        return default_value(_observations(scope, field)) or ""

    return {
        "委托单位": pick("client_company"),
        "单位地址": pick("client_address"),
        "邮编": pick("postal_code"),
        "联系人": pick("contact_person"),
        "电话": pick("phone"),
        "邮箱": pick("email"),
        "测试地点": pick("test_site"),
    }


def same_name_across_companies(rows: List[Dict]) -> List[Dict]:
    """同名出现在不同公司的人——多半是跳槽或母子公司兼任

    **不自动合并**（合并不可逆），只挑出来并排摆着，由用户点一下确认。
    """
    by_name: Dict[str, Dict[str, int]] = {}
    for row in rows:
        name, company = row.get("contact_person"), row.get("client_company")
        if not name or not company:
            continue
        by_name.setdefault(name, {})
        by_name[name][company] = by_name[name].get(company, 0) + 1

    result = []
    for name, companies in by_name.items():
        if len(companies) < 2:
            continue
        result.append({
            "name": name,
            "companies": [{"company": c, "count": n}
                          for c, n in sorted(companies.items(), key=lambda kv: -kv[1])],
        })
    result.sort(key=lambda e: -len(e["companies"]))
    return result

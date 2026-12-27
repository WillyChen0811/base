"""项目目录表的命中该不该登记进位置表（``project_locations``）。**纯函数，不碰库。**

用户定的规矩（2026-11-05）：一个编号在某个位置**只命中一个、且那个位置还没登记** → 自动登记；
**多个** → 列出来让人选。位置按 place 分（在办 / 个人在办 / 存档），同 ``archive/locations.discover``
按 ``stage_kind`` 分组的口径。另外两种也交给人，不自动登记：

- 那个位置**已经登记了别的目录**（目录改过名、挪过，或者本来就有两份）——自动登记会在同一个位置
  并排挂两条，传档、核对、「本地那份能不能删」都不知道该认哪条；
- 命中的是**待判**（名字里带编号、程序认不准是不是项目夹）。

真正写库由调用方经 ``archive/locations.upsert`` 做；这里只给计划。
"""

from typing import Dict, Iterable, List

from .places import PLACE_LABELS, VAULT, WORKING, norm_path, place_of_location, prepare

MULTIPLE, REGISTERED_OTHER, PENDING = "multiple", "registered_other", "pending"
REASON_LABELS = {MULTIPLE: "这个位置命中了不止一个目录",
                 REGISTERED_OTHER: "这个位置已经登记了别的目录",
                 PENDING: "目录名里带编号，但还没判定是不是项目夹"}


def plan_registration(project_code: str, locations: Iterable[Dict], hits: Iterable[Dict],
                      roots: Iterable[Dict]) -> Dict:
    """算出该自动登记哪些、哪些待人选。

    Args:
        project_code: 登记到哪个编号名下（项目**当前**的编号；命中可能是按旧编号找到的）。
        locations: 这个项目现有的位置行（``locations.list_locations`` 的形状：kind / path / root_path）。
        hits: ``find_remote_dirs`` 返回的 folders（要 place / kind / path / root_path / status）。
        roots: 传档根目录配置（算现有位置行属于哪个 place）。

    Returns:
        ``{"auto": [...], "choose": [...], "known": [...]}``：

        - auto：``{project_code, kind, path, root_path, place, source: "index"}``，可以直接交给 ``locations.upsert``；
        - choose：每个位置一组 ``{place, place_label, reason, reason_label, candidates: [命中...], registered: [已登记的路径...]}``；
        - known：已经登记过的命中（原样）。
    """
    rs = prepare(roots)
    registered: Dict[str, List[str]] = {}
    known_paths = set()
    for loc in locations or []:
        place = place_of_location(loc.get("kind"), loc.get("path", ""), loc.get("root_path", ""), rs)
        if place is None:
            continue
        path = norm_path(loc.get("path"))
        registered.setdefault(place, []).append(path)
        known_paths.add((place, path))

    groups: Dict[str, List[Dict]] = {}
    known = []
    for hit in hits or []:
        place = hit.get("place")
        path = norm_path(hit.get("path"))
        if place not in PLACE_LABELS or not path:
            continue
        if (place, path) in known_paths:
            known.append(hit)
            continue
        groups.setdefault(place, []).append(hit)

    auto, choose = [], []
    for place, items in groups.items():
        taken = registered.get(place, [])
        if taken:
            reason = REGISTERED_OTHER
        elif len(items) > 1:
            reason = MULTIPLE
        elif items[0].get("status") != "project":
            reason = PENDING
        else:
            hit = items[0]
            auto.append({"project_code": project_code, "kind": VAULT if place == VAULT else WORKING,
                         "path": norm_path(hit.get("path")), "root_path": norm_path(hit.get("root_path")),
                         "place": place, "source": "index"})
            continue
        choose.append({"place": place, "place_label": PLACE_LABELS[place], "reason": reason,
                       "reason_label": REASON_LABELS[reason], "candidates": items, "registered": list(taken)})
    return {"auto": auto, "choose": choose, "known": known}

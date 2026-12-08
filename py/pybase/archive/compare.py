"""Project document comparison and version retention for registered locations."""

import logging
import os
from typing import Dict, List

from .inventory_compat import walk_local, walk_remote
from .versions import VersionError, VersionStore, is_document

logger = logging.getLogger(__name__)


def same_as_remote(client, local_full, remote_path, local_ident, entry, cache=None,
                    force=False):
    """本地这份内容，与服务器上那份算不算一致。**三态**：

    - `True`  —— 一样
    - `False` —— 确实不一样
    - `None`  —— 这次判不出来（下载失败、本地这份读不动）

    判据：

    - **大小不同**：内容必然不是同一版，不用下载比，直接当作不一致
      （真要入库时才去下载那一次）。
    - **大小相同、秒级 mtime 不同**：下载下来比内容——拷贝、同步常把
      时间改了而内容没变，这时按内容说了算，不能被 mtime 骗成"不一致"。
    - **大小、mtime 都相同**：一致，不下载。

    `force=True`（`locations.verifyAll` 用）：跳过大小+mtime 这层快路，
    一律下载下来比内容——这一步存在的全部意义就是不再信大小+mtime。

    **读不动不等于不一样**：原先下载失败、本地读失败都返回 `False`，于是
    界面上说"内容不同、请选一份"，而真相是这一份这次压根没比过——用户会
    照着一个没有依据的差异去覆盖文件。判不出来就说判不出来，由调用方记进
    `unknown` 并报给用户。

    `cache` 供调用方按远端路径复用这次下载的结果，不重复下载同一份。
    """
    if not force:
        if local_ident[0] != entry["size"]:
            return False
        if local_ident[1] == entry["mtime"]:
            return True
    if client is None:
        return None
    try:
        if cache is not None and remote_path in cache:
            data = cache[remote_path]
        else:
            data = client.download_file(remote_path)
            if cache is not None:
                cache[remote_path] = data
    except Exception as exc:                                  # noqa: BLE001
        logger.warning(f"下载失败，这一份这次判不出来 {remote_path}: {exc}")
        return None
    try:
        with open(local_full, "rb") as f:
            return f.read() == data
    except OSError as exc:
        logger.warning(f"本地这份读不动，判不出来 {local_full}: {exc}")
        return None


def compare_with_servers(client, local_path, vaults, force_hash=False, *,
                         kind_labels=None, local_walker=walk_local, remote_walker=walk_remote):
    """本地正位这些文档，与**每个**服务器位置各自比一遍——**不合并**。

    这是「已归档」结论与传档清理"服务器上有没有一份对得上"的共用底子：
    一处对得上不能替另一处背书——存档目录里根本没有这份文件时，不能因为
    在办那份对得上就说这份材料"已经在存档"。反过来，一处读不动也不该
    拖垮另一处：某个存档根这次列不出来，不影响照样看出在办那份有没有
    差异摆给用户处理。

    判据是大小 + 秒级 mtime，对不上就下载下来比内容（`same_as_remote`）；
    `force_hash=True`（`locations.verifyAll` 用）跳过这层快路，一律下载
    比对——那一步存在的全部意义就是不再信大小+mtime。

    返回 `{"local_ok", "local_rels", "by_location", "downloaded", "failed"}`：

    - `local_ok=False`：本地这层读不出来（目录不存在，或目录树里有读不到
      的子目录）——这次什么都比不了，`by_location` 是空的。
    - `local_rels`：本地这一份的相对路径清单，`local_ok=True` 时才有意义。
    - `by_location[location_id]`：`None` 表示**这一个位置**这次没能读全
      （目录列不出来、连接异常）；否则是
      `{"kind", "root", "location_id", "diff": [rel,...], "unknown": [rel,...],
      "entries": {rel: 远端条目 or None}}`。
      `diff` 一并覆盖"这里缺这份文件""这里内容不同""这里多出本地没有的"
      三种情形；`entries[rel]` 为 `None` 就是"这里压根没有这份文件"，
      没有远端副本可下载。
      `unknown` 是**这次没比成**的那几份（下载失败、本地这份读不动）——
      它们既不在 `diff` 里也不算一致，`stage()` 见到它就不下"已归档"这个
      结论，`failed` 里也会有对应的一句。
    - `downloaded`：这一路下载过的内容，按远端路径缓存，供 `retrieve_missing`
      直接用、不重复下载。
    - `failed`：可读的失败原因清单（哪个位置、哪些目录），供调用方拼进
      界面消息——**判不出来要说判不出来，不能只留一个空 `diff`**。
    """
    result = {"local_ok": False, "by_location": {}, "downloaded": {}, "failed": []}
    path = (local_path or "").strip()
    if not path or not os.path.isdir(path):
        result["failed"].append(f"本地目录读取失败（未关联或不存在）：{path or '（未设置）'}")
        return result
    on_disk, failed_dirs = local_walker(path, include_media=False)
    if failed_dirs:
        result["failed"] += [f"本地目录（{path}/{d}）读取失败" if d else f"本地目录（{path}）读取失败"
                            for d in failed_dirs]
        return result
    result["local_ok"] = True
    here = {e["rel_path"]: (e["size"], e["mtime"]) for e in on_disk}
    result["local_rels"] = set(here)

    kind_labels = kind_labels or {}
    for vault in vaults:
        loc_id = vault.get("id")
        root = vault["path"]
        label = kind_labels.get(vault.get("kind"), vault.get("kind") or "")
        try:
            there = client.exists(root)
            if there is None:
                # 在不在都判不出来（权限、断线）——**不能当成"这里没有"**：
                # 那会让整个位置的材料一起被报成"存档缺失"
                result["by_location"][loc_id] = None
                result["failed"].append(f"{label}（{root}）这次读不到，在不在判不出来")
                continue
            if not there:
                entries_by_rel, failed_remote = {}, []
            else:
                entries, failed_remote = remote_walker(root, client.list_dir,
                                                         include_media=False)
                entries_by_rel = {e["rel_path"]: e for e in entries}
        except Exception as exc:                              # noqa: BLE001
            result["by_location"][loc_id] = None
            result["failed"].append(f"{label}（{root}）读取失败：{exc}")
            continue
        if failed_remote:
            result["by_location"][loc_id] = None
            result["failed"] += [f"{label}（{root}/{d}）读取失败" if d else f"{label}（{root}）读取失败"
                                for d in failed_remote]
            continue

        cache, rel_diff, entry_map, rel_unknown = {}, [], {}, []
        for rel, ident in here.items():
            entry = entries_by_rel.get(rel)
            if entry is None:
                rel_diff.append(rel)
                entry_map[rel] = None
                continue
            remote_path = f"{root.rstrip('/')}/{rel}"
            local_full = os.path.join(path, rel.replace("/", os.sep))
            same = same_as_remote(client, local_full, remote_path, ident, entry, cache,
                                  force=force_hash)
            if same is None:                 # 这一份这次判不出来，**既不算同也不算异**
                rel_unknown.append(rel)
                continue
            if not same:
                rel_diff.append(rel)
                entry_map[rel] = entry
        for rel in entries_by_rel:
            if rel not in here:                                # 存档上有、本地没有
                rel_diff.append(rel)
                entry_map[rel] = entries_by_rel[rel]
        rel_diff.sort()
        rel_unknown.sort()
        if rel_unknown:
            result["failed"].append(
                f"{label}（{root}）有 {len(rel_unknown)} 份这次没比成："
                + "、".join(rel_unknown[:5]) + ("…" if len(rel_unknown) > 5 else ""))
        result["by_location"][loc_id] = {"kind": vault.get("kind"), "root": root,
                                         "location_id": loc_id, "diff": rel_diff,
                                         "entries": entry_map,
                                         # 这次没比成的那几份（下载失败、本地读不动）。
                                         # **不进 diff**：它们不是"不一样"，是"不知道"；
                                         # 但也不能当成一致，所以 `stage()` 见到它就
                                         # 不下"已归档"这个结论
                                         "unknown": rel_unknown,
                                         # 这个位置完整的远端清单（不止差异的那几条）
                                         # ——`locations.verifyAll` 拿它算"一共核查了
                                         # 几份"，一致的那些不会出现在 diff/entries 里
                                         "all_rels": set(entries_by_rel)}
        result["downloaded"].update(cache)
    return result


def retrieve_missing(client, seen, subdirs, *, store_factory=VersionStore):
    """把这次比出来的每一条差异，**两份都存进版本库**，不碰正位文件。

    本地那份、服务器那份，只要不在这份文档的历史版本里就先各自入库；
    用户选哪份，就把哪份 `checkout`（`versions.restore`）到正位——两份
    都在库里，覆盖不会丢、也不会错。

    本地这份走 `ensure_stored`（它可能还没入过库）；服务器那份走
    `store_bytes`，**按 sha256 去重**，内容已经在这份文档的历史版本里
    就不会新建一版——不必自己另记一份"见过没有"。

    只做文档。下载失败、入库失败都只记一句带回界面：核对这件事本身已经
    有结论了，不该被一次失败带垮。

    `locations.verifyAll` 复用这一段（与 `locations.check` 共用
    `compare_with_servers`，只是 `force_hash` 开关不同）：查出的不一致
    同样要入库、出同样形状的一行 `diff`，不该另写一套。

    `seen["by_location"]` 是**按位置分开**的比对结果（见
    `compare_with_servers`）；这里把它按 `rel_path` 合并成"这条差异要
    下载哪几份远端副本"——一个 rel 可能在好几个位置上各出一条差异
    （或某个位置压根没有这份文件、没有可下载的副本）。

    返回 `(diff, stored, notes)`：`diff` 是结构化的差异清单（每一条两份
    都已入库），`stored` 是这次实际新插入的版本数。
    """
    local_path = seen.get("local")
    downloaded = seen.get("downloaded") or {}
    diff_entries: Dict[str, List[Dict]] = {}
    missing_at: Dict[str, List[Dict]] = {}
    for info in (seen.get("by_location") or {}).values():
        if not info:
            continue
        entries = info.get("entries") or {}
        for rel in info.get("diff") or []:
            bucket = diff_entries.setdefault(rel, [])
            entry = entries.get(rel)
            if entry is not None:
                bucket.append({"root": info["root"], "location_id": info.get("location_id"),
                               "size": entry["size"], "mtime": entry["mtime"]})
            else:
                # 这个位置压根没有这份文件。**记下是哪个位置**——原先只知道
                # "服务器上没有"，多个位置时用户看不出缺的是在办还是存档，
                # 而这两件事要做的处理完全不同
                missing_at.setdefault(rel, []).append(
                    {"location_id": info.get("location_id"), "kind": info.get("kind"),
                     "root": info["root"]})
    diff_rels = sorted(diff_entries)
    if not local_path or not diff_rels:
        return [], 0, []
    try:
        store = store_factory(local_path, subdirs)
    except VersionError as exc:
        return [], 0, [f"打不开版本库，这次没有把差异存进版本历史：{exc}"]

    def _counts():
        return {f["path"]: f["version_count"] for f in store.list_files()}

    before = _counts()
    diff, notes = [], []
    for rel in diff_rels:
        if not is_document(rel):
            continue
        local_full = os.path.join(local_path, rel.replace("/", os.sep))
        local_version_id, file_id = None, None
        if os.path.isfile(local_full):
            try:
                v = store.ensure_stored(local_full, source="核对")
                local_version_id, file_id = (v["id"], v["file_id"]) if v else (None, None)
            except VersionError as exc:
                notes.append(f"{rel}：本地这份没能入库（{exc}）")

        # 只入库这一条真正不一致的那几份远端副本——同路径下对得上的那些
        # 已经在逐份判定那一步排除掉了，不必再下载一遍去确认它"没问题"
        entries = diff_entries.get(rel) or []
        gone = missing_at.get(rel) or []
        if not entries:
            # 服务器上没有这一份：只有本地那一版可看，`file_id` 要给，
            # 否则界面上"打开本地这版"拿着空 id 调不动
            diff.append({"rel_path": rel, "file_id": file_id,
                        "local_version_id": local_version_id,
                        "remote_version_id": None, "remote_location_id": None,
                        "remote_path": None, "missing_at": gone})
            continue
        for entry in entries:
            remote_path = f"{entry['root'].rstrip('/')}/{rel}"
            try:
                data = (downloaded[remote_path] if remote_path in downloaded
                       else client.download_file(remote_path))
            except Exception as exc:                          # noqa: BLE001
                notes.append(f"{rel}：{exc}")
                continue
            try:
                v = store.store_bytes(
                    local_full, data, source="从服务器取回",
                    metadata={"remote_path": remote_path, "remote_size": len(data),
                              "remote_mtime": entry["mtime"]})
            except VersionError as exc:
                notes.append(f"{rel}：{exc}")
                continue
            diff.append({"rel_path": rel, "file_id": v["file_id"],
                        "local_version_id": local_version_id,
                        "remote_version_id": v["id"],
                        "remote_location_id": entry.get("location_id"),
                        "remote_path": remote_path,
                        # 同一份材料可能在这个位置上内容不同、在另一个位置上
                        # 干脆没有——两件事都要让用户看见
                        "missing_at": gone})
    after = _counts()
    stored = sum(after.get(k, 0) - before.get(k, 0) for k in after)
    return diff, stored, notes


def local_baseline(local_path, subdirs, *, store_factory=VersionStore):
    """先扫本地建基线：每份文档问版本库有没有这一版，没有就入库。

    没入过库、或被改过的文档都会被 `scan_documents()` 收进去（它自己按
    内容哈希判断要不要新建一版，幂等）。

    返回 `(新存了几版, notes)`。**打不开版本库、有文档没能入库都要说**——
    原先一律当 0 咽下去，界面上只会显示"基线 0 版"，与"本来就都存过了"
    长得一模一样，用户于是以为本地这份已经备份好了，再去按差异覆盖正位，
    覆盖掉的那一版并不在库里。

    出错也不挡后面的服务器比对：核对这件事本身还有结论，只是这一趟没能
    把本地这份全存住，照实说出来就是了。
    """
    if not local_path or not os.path.isdir(local_path):
        return 0, []
    try:
        store = store_factory(local_path, subdirs)
    except VersionError as exc:
        return 0, [f"打不开版本库，这次没有给本地这份建基线：{exc}"]

    def _total():
        return sum(f["version_count"] for f in store.list_files())

    before = _total()
    try:
        errors = store.scan_documents() or []
    except Exception as exc:                                  # noqa: BLE001
        logger.exception("建本地基线失败")
        return 0, [f"本地基线没建成：{exc}"]
    notes = []
    if errors:
        shown = "；".join(f"{e.get('path')}（{e.get('message')}）" for e in errors[:5])
        notes.append(f"有 {len(errors)} 份本地文档没能存进版本历史：{shown}"
                    + ("…" if len(errors) > 5 else ""))
    return _total() - before, notes

"""基线:一份"出厂数据",让新装的一套开箱能用。

新装一台服务器、或者拿一台离线的现场机,灌完默认值之后仍然是**一份模版都没有**
——导不出任何东西。默认值(shared/seeding)管的是关键字、文档类型这类清单;模版、
材料包、组装配置、参考数据这几样一直是"从别处同步来的",于是从零起步的机器没人管。

**一份基线,两种装法**:内容是同一套(同一批模版、同一批材料包),两端差的只是存进
哪张表(`material_templates` vs `local_material_templates`)与两三个时间戳列。所以
包里用**中性表名**存一份,装的时候按目标端映射。

**关联一律用业务键表达,不存 id**(`模版 = display_name`、`材料包 = name`):
目标库里那些 id 早被别的东西占了,存 id 就得整套重映射(现场包那边踩过);而业务键
既是稳定的,又让 `data/*.json` 能直接读、能 diff——基线是要进仓库、要评审的。

**只补缺,不覆盖**:装基线不该动用户已经改过的模版与配置。已经有同名的就跳过,
并在结果里逐条说明——"装了 12 条、跳过 8 条"比"装好了"有用得多。
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Callable, Dict, List, Optional, Tuple

from sqlalchemy import MetaData, Table, insert, inspect, select
from sqlalchemy.engine import Engine

FORMAT_ID = "websubmit-baseline"
FORMAT_VERSION = 1


class BaselineError(ValueError):
    """基线包无效或装不进去。"""


@dataclass(frozen=True)
class Spec:
    """一张表在基线里的样子。

    Attributes:
        table: 中性表名(= 服务端那套表名)
        label: 界面上怎么称呼
        fields: 进基线的内容列(不含 id 与各端自己的时间戳)
        key: 业务键,用来判"目标库里已经有了"
        refs: 关联列 → (被指向的中性表, 那张表里用哪一列当业务键)
        files: 这张表的行带文件(模版版本)
    """

    table: str
    label: str
    fields: Tuple[str, ...]
    key: Tuple[str, ...]
    refs: Dict[str, Tuple[str, str]] = None
    files: bool = False


SPECS: Tuple[Spec, ...] = (
    Spec("material_templates", "材料模版",
         ("display_name", "category", "initial_code", "components", "date_source",
          "writeback_date", "repeat_source", "doc_type", "enhancements"),
         ("display_name",)),
    Spec("template_versions", "模版版本文件",
         ("effective_date", "markers", "file_size"),
         ("material_template_id", "effective_date"),
         refs={"material_template_id": ("material_templates", "display_name")},
         files=True),
    Spec("material_packages", "材料包",
         ("name", "display_name", "description", "generate_pdf"), ("name",)),
    Spec("package_templates", "材料包与模版的关联",
         ("sort_order",), ("package_id", "material_template_id"),
         refs={"package_id": ("material_packages", "name"),
               "material_template_id": ("material_templates", "display_name")}),
    Spec("table_templates", "表格组件",
         ("template_type", "config_key", "template_xml", "description",
          "extra_metadata", "schema_key"),
         ("template_type", "config_key")),
    Spec("table_assemblies", "表格组装配置",
         ("name", "description", "table_template_type", "table_config_key",
          "anchor", "data_source", "caption", "sort_order", "enabled"),
         ("material_template_id", "name"),
         refs={"material_template_id": ("material_templates", "display_name")}),
    Spec("virus_libraries", "病毒库",
         ("software_name_and_version", "release_date"),
         ("software_name_and_version", "release_date")),
    Spec("test_tools", "测试工具",
         ("serial_number", "name_and_spec", "release_date"), ("serial_number",)),
    Spec("test_devices", "测试设备",
         ("serial_number", "name", "hardware_config", "software_config", "os_info"),
         ("serial_number",)),
)

# 中性表名 → 各端真实表名。两端字段一致,差的只是表名与自己的时间戳列
_LOCAL_NAMES = {
    "material_templates": "local_material_templates",
    "template_versions": "local_template_versions",
    "material_packages": "local_material_packages",
    "package_templates": "local_package_templates",
    "virus_libraries": "local_virus_lib",
    "test_tools": "local_test_tools",
    "test_devices": "local_test_devices",
}


def table_name(canonical: str, source: str) -> str:
    if source == "local":
        return _LOCAL_NAMES.get(canonical, canonical)
    return canonical


def _spec(canonical: str) -> Spec:
    for s in SPECS:
        if s.table == canonical:
            return s
    raise KeyError(canonical)


# ---------------------------------------------------------------- 读库

def _rows(engine: Engine, table: str) -> List[Dict[str, Any]]:
    meta = MetaData()
    t = Table(table, meta, autoload_with=engine)
    with engine.connect() as conn:
        return [dict(r._mapping) for r in conn.execute(select(t))]


def _existing(engine: Engine, source: str) -> set:
    return set(inspect(engine).get_table_names())


def build(engine: Engine, template_root: str | Path, source: str = "local",
          note: str = "") -> Tuple[bytes, Dict[str, Any]]:
    """从这台机器上导出一份基线。返回 `(zip 字节, 摘要)`。

    模版文件按 `<模版名>/<生效日期>.docx` 放进包里——**用业务键当路径**,包解开
    之后人能看出哪份是哪份;用 id 的话解开是一堆数字。
    """
    have = _existing(engine, source)
    payload: Dict[str, List[Dict]] = {}
    files: List[Dict[str, Any]] = []
    missing_files = 0
    blobs: Dict[str, bytes] = {}
    summary: List[Dict[str, Any]] = []
    root = Path(template_root).expanduser()

    # 先把模版 id → 名字备好，关联列要靠它翻译
    id_names: Dict[str, Dict[Any, str]] = {}
    for spec in SPECS:
        real = table_name(spec.table, source)
        if real not in have:
            continue
        rows = _rows(engine, real)
        name_col = next((c for c in ("display_name", "name") if c in spec.fields), None)
        if name_col:
            id_names[spec.table] = {r.get("id"): r.get(name_col) for r in rows}

    for spec in SPECS:
        real = table_name(spec.table, source)
        if real not in have:
            summary.append({"table": spec.table, "label": spec.label, "rows": 0,
                            "note": "这台机器上没有这张表"})
            continue
        out = []
        for row in _rows(engine, real):
            item = {f: row.get(f) for f in spec.fields}
            for col, (ref_table, _ref_col) in (spec.refs or {}).items():
                item[col] = id_names.get(ref_table, {}).get(row.get(col))
                if item[col] is None:
                    item = None
                    break
            if item is None:
                continue          # 指向的东西不在基线里，这一行也就没意义
            if spec.files:
                got = _read_file(row.get("file_path"), root)
                if not got:
                    # 文件不在了就别把这条版本记进基线，但**要数出来报给调用方**：
                    # 库里路径是相对 backend 目录写的，在别处跑就一份都读不到，
                    # 出来的是一份 0 个模版文件的基线——装完一份材料也导不出，
                    # 而生成时只显示"模版版本文件 0 条"，不说是为什么
                    missing_files += 1
                    continue
                content, suffix = got
                tpl = item.get("material_template_id") or "未命名"
                arc = f"files/{_safe(tpl)}/{_safe(str(item.get('effective_date')))}{suffix}"
                blobs[arc] = content
                item["file"] = arc
                files.append({"path": arc, "sha256": hashlib.sha256(content).hexdigest(),
                              "size": len(content)})
            out.append(item)
        payload[spec.table] = out
        item_summary = {"table": spec.table, "label": spec.label, "rows": len(out)}
        if spec.files and missing_files:
            item_summary["note"] = (f"⚠ {missing_files} 条的文件没读到（路径按库里存的解，"
                                    f"相对路径要在库所在目录下跑），这些版本没进基线")
        summary.append(item_summary)

    manifest = {
        "format": FORMAT_ID,
        "version": FORMAT_VERSION,
        "created_at": datetime.now().isoformat(timespec="seconds"),
        "note": note,
        "tables": {k: len(v) for k, v in payload.items()},
        "files": files,
    }

    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        z.writestr("manifest.json", json.dumps(manifest, ensure_ascii=False, indent=1))
        for table, rows in payload.items():
            z.writestr(f"data/{table}.json",
                       json.dumps(rows, ensure_ascii=False, indent=1, default=str))
        for arc, content in blobs.items():
            z.writestr(arc, content)
    return buf.getvalue(), {"manifest": manifest, "summary": summary}


def _safe(name: str) -> str:
    """能当路径用的名字。基线是要进仓库、被人翻的，名字得看得懂。"""
    bad = '/\\:*?"<>|'
    out = "".join("_" if c in bad else c for c in str(name or "")).strip(" .")
    return out or "未命名"


def _read_file(file_path: Any, root: Path) -> Optional[Tuple[bytes, str]]:
    if not file_path:
        return None
    p = Path(str(file_path)).expanduser()
    if not p.is_file():
        p = root / p.name
        if not p.is_file():
            return None
    return p.read_bytes(), (p.suffix or ".docx")


# ---------------------------------------------------------------- 装

def load(path: str | Path) -> bytes:
    """基线在磁盘上有两种样子,都能读:

    - **展开的目录**(仓库与安装包里就是这个):`manifest.json` + `data/*.json` +
      `files/…`。**进仓库的必须是它**——zip 是二进制,`git diff` 看不出改了哪条模版、
      加了哪条参考数据,而基线是要评审的。
    - **一个 zip**:导出/分发时顺手打的。

    统一读成 zip 字节,后面只有一条路。
    """
    p = Path(path).expanduser()
    if p.is_file():
        return p.read_bytes()
    if not (p / "manifest.json").is_file():
        raise BaselineError(f"这个目录里没有基线：{p}")
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, "w", zipfile.ZIP_DEFLATED) as z:
        for f in sorted(p.rglob("*")):
            if f.is_file():
                z.write(f, str(f.relative_to(p)).replace(os.sep, "/"))
    return buf.getvalue()


def read_manifest(blob: bytes) -> Dict[str, Any]:
    """看看这个包里有什么(不动库)。"""
    try:
        with zipfile.ZipFile(io.BytesIO(blob)) as z:
            manifest = json.loads(z.read("manifest.json").decode("utf-8"))
    except (KeyError, ValueError, zipfile.BadZipFile) as e:
        raise BaselineError(f"这不是一个基线包：{e}") from e
    if manifest.get("format") != FORMAT_ID:
        raise BaselineError("这不是一个基线包（格式标识对不上）")
    if int(manifest.get("version") or 0) > FORMAT_VERSION:
        raise BaselineError("这个基线包比当前程序新，请先升级程序")
    return manifest


def status(engine: Engine, source: str = "local") -> Dict[str, Any]:
    """现在这台机器缺什么 —— 界面据此提示"还没有模版,要不要按基线初始化"。"""
    have = _existing(engine, source)
    out = []
    for spec in SPECS:
        real = table_name(spec.table, source)
        n = len(_rows(engine, real)) if real in have else 0
        out.append({"table": spec.table, "label": spec.label, "rows": n})
    templates = next(x["rows"] for x in out if x["table"] == "material_templates")
    return {"items": out, "ready": templates > 0}


def apply(engine: Engine, blob: bytes, template_root: str | Path,
          source: str = "local", tables: Optional[List[str]] = None) -> Dict[str, Any]:
    """把基线装进这台机器。**只补缺,不覆盖**。

    Returns:
        每张表 `{added, skipped}` + 落了几个文件。skipped 是"目标库里已经有同名的",
        要逐条摆给用户看——"装了 12 条、跳过 8 条"比"装好了"有用得多。
    """
    manifest = read_manifest(blob)
    have = _existing(engine, source)
    root = Path(template_root).expanduser()
    want = set(tables or [s.table for s in SPECS])
    report: List[Dict[str, Any]] = []
    copied = 0
    # 业务键 → 目标库里的 id，关联列靠它翻回去
    ids: Dict[str, Dict[str, Any]] = {}

    with zipfile.ZipFile(io.BytesIO(blob)) as z:
        for spec in SPECS:
            real = table_name(spec.table, source)
            entry = f"data/{spec.table}.json"
            if real not in have or entry not in z.namelist():
                continue
            rows = json.loads(z.read(entry).decode("utf-8"))
            meta = MetaData()
            t = Table(real, meta, autoload_with=engine)
            cols = {c.name for c in t.columns}
            name_col = next((c for c in ("display_name", "name") if c in spec.fields), None)

            existing_keys, existing_ids = _index(engine, t, spec, ids, name_col)
            ids.setdefault(spec.table, {}).update(existing_ids)

            added = skipped = 0
            skipped_names: List[str] = []
            if spec.table in want:
                for item in rows:
                    values, key = _resolve(item, spec, cols, ids)
                    if values is None:
                        skipped += 1
                        skipped_names.append(str(item.get(name_col) or key))
                        continue
                    if key in existing_keys:
                        skipped += 1
                        skipped_names.append(str(item.get(name_col) or key))
                        continue
                    _fill_required(t, values)
                    if spec.files:
                        path = _place_file(z, item.get("file"), root, values, ids, spec)
                        if not path:
                            skipped += 1
                            continue
                        values["file_path"] = path
                        copied += 1
                    with engine.begin() as conn:
                        new_id = conn.execute(insert(t).values(**values)).inserted_primary_key[0]
                    existing_keys.add(key)
                    if name_col and item.get(name_col) is not None:
                        ids.setdefault(spec.table, {})[str(item[name_col])] = new_id
                    added += 1
            report.append({"table": spec.table, "label": spec.label,
                           "added": added, "skipped": skipped,
                           "skipped_names": skipped_names[:20]})
    return {"manifest": manifest, "tables": report, "files_copied": copied}


def _fill_required(t: Table, values: Dict) -> None:
    """把目标表上"非空又没有默认值"的列补齐。

    两端的表各有各的时间戳列(`created_at` / `synced_at` / `uploaded_at`),它们不属于
    基线内容——内容是同一套,记账列各记各的。**按目标表的实际约束补,不写死列名**:
    写死的话换一端就漏一个,而漏的表现是 `NOT NULL constraint failed`,一装就炸。
    """
    now = datetime.now().isoformat(timespec="seconds")
    for col in t.columns:
        if col.primary_key or col.name in values:
            continue
        if col.nullable or col.default is not None or col.server_default is not None:
            continue
        name = col.name.lower()
        if name.endswith("_at") or name in {"created", "updated"}:
            values[col.name] = now
        elif isinstance(col.type.python_type, type) and col.type.python_type is int:
            values[col.name] = 0
        else:
            values[col.name] = ""


def _index(engine: Engine, t: Table, spec: Spec, ids: Dict, name_col):
    """目标库里已经有哪些(按业务键)，顺便把"名字 → id"记下来给关联列用。"""
    keys = set()
    by_name = {}
    with engine.connect() as conn:
        for r in conn.execute(select(t)):
            row = dict(r._mapping)
            key = tuple(str(row.get(c)) for c in spec.key)
            keys.add(key)
            if name_col and row.get(name_col) is not None:
                by_name[str(row[name_col])] = row.get("id")
    return keys, by_name


def _resolve(item: Dict, spec: Spec, cols: set, ids: Dict):
    """把一行基线数据翻成能插进这张表的值;关联列由业务键翻回 id。

    翻不出来(它指向的东西这次没装、目标库里也没有)就返回 None —— **跳过而不是
    插一行指向空的**:一条挂在不存在模版上的版本记录，比缺一条更难查。
    """
    values = {f: item.get(f) for f in spec.fields if f in cols}
    for col, (ref_table, _c) in (spec.refs or {}).items():
        name = item.get(col)
        target = ids.get(ref_table, {}).get(str(name))
        if target is None:
            return None, ()
        values[col] = target
    key = tuple(str(values.get(c)) for c in spec.key)
    return values, key


def _place_file(z: zipfile.ZipFile, arc: Optional[str], root: Path,
                values: Dict, ids: Dict, spec: Spec) -> str:
    """模版文件落到这一端的模版目录:`<root>/<模版id>/<文件名>`,与同步下来的一致。"""
    if not arc or arc not in z.namelist():
        return ""
    tpl_id = values.get("material_template_id") or "0"
    folder = root / str(tpl_id)
    folder.mkdir(parents=True, exist_ok=True)
    name = Path(arc).name
    target = folder / name
    n = 2
    while target.exists():
        target = folder / f"{Path(name).stem}-{n}{Path(name).suffix}"
        n += 1
    target.write_bytes(z.read(arc))
    return str(target)

"""本地模板缓存的读写（材料模板 / 版本 / 材料包 / 包-模板关联）

四张表是服务器那份模板库在本机的镜像，按 synced_at 增量同步；
版本按 effective_date 取「当天生效的那一版」。

以 mixin 并进 `Store`（见 store.py）：方法照旧挂在 store 实例上，
`store.list_material_templates()` 与拆分前逐字一致，调用方和测试打桩一处没动。
连接来自门面的 `self._conn()`——每次现开现关，跨线程安全。"""

import json
from datetime import datetime
from typing import List, Dict, Optional, Tuple


def _id_filter(column: str, ids: List[int], negate: bool = True) -> Tuple[str, list]:
    """`column NOT IN (?, ?, …)` 的片段与参数；**空列表时不写 NOT IN**。

    `NOT IN ()` 在 PostgreSQL 是语法错误（SQLite 宽容地接受了，但同一句 SQL 要在
    两种方言上跑）。空清单的语义本来也不是"筛掉列表里那几个"而是"一个都没留下"，
    所以空列表直接给恒真/恒假：`negate=True` → 全都要（全删），`False` → 都不要。
    """
    values = list(ids or [])
    if not values:
        return ("1=1" if negate else "1=0"), []
    placeholders = ", ".join("?" * len(values))
    return f"{column} {'NOT IN' if negate else 'IN'} ({placeholders})", values


class TemplateMixin:

    @staticmethod
    def _kept_template_fields(cursor, template: Dict, names, defaults: Dict) -> Dict:
        """取这几个字段的值：服务器给了就用它的，没给（老服务端）保留本地现值

        这几个字段客户端没有界面可改，一次同步抹成空就只能手改库才能恢复，
        所以"服务器没提到"与"服务器要求清空"必须分开——None 是前者。
        """
        missing = [n for n in names if template.get(n) is None]
        current: Dict = {}
        if missing:
            cursor.execute(
                f"SELECT {', '.join(missing)} FROM local_material_templates WHERE id = ?",
                (template["id"],),
            )
            row = cursor.fetchone()
            if row:
                current = dict(zip(missing, row))
        return {
            n: template.get(n) if template.get(n) is not None
            else (current.get(n) or defaults[n])
            for n in names
        }

    def save_material_template(self, template: Dict) -> int:
        """保存材料模板（从服务端同步）"""
        now = datetime.now().isoformat()
        components = template.get("components", [])
        # 如果 components 已经是字符串，不再序列化
        if isinstance(components, str):
            components_str = components
        else:
            components_str = json.dumps(components)

        with self._conn() as conn:
            cursor = conn.cursor()

            # 服务器清单里没有 repeat_source（老服务端）时保留本地现值，不清空：
            # 这个字段没有界面可改，被同步抹掉后只能手改库才能恢复。
            # 老服务端的清单里没有这几个字段，取到 None 时保留本地现值而不是清空：
            # 它们没有本地界面可改，被同步抹掉后只能手改库才能恢复。
            kept = self._kept_template_fields(
                cursor, template,
                ("repeat_source", "doc_type", "enhancements"),
                defaults={"repeat_source": "", "doc_type": "", "enhancements": "[]"},
            )
            enhancements = kept["enhancements"]
            if not isinstance(enhancements, str):
                enhancements = json.dumps(enhancements)

            cursor.execute(
                """
                INSERT INTO local_material_templates
                (id, display_name, category, initial_code, date_source, writeback_date, repeat_source, doc_type, enhancements, components, synced_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    display_name = excluded.display_name,
                    category = excluded.category,
                    initial_code = excluded.initial_code,
                    date_source = excluded.date_source,
                    writeback_date = excluded.writeback_date,
                    repeat_source = excluded.repeat_source,
                    doc_type = excluded.doc_type,
                    enhancements = excluded.enhancements,
                    components = excluded.components,
                    synced_at = excluded.synced_at
                """,
                (
                    template["id"],
                    template["display_name"],
                    template.get("category", ""),
                    template.get("initial_code", ""),
                    template.get("date_source", "manual") or "manual",
                    1 if template.get("writeback_date") else 0,
                    kept["repeat_source"],
                    kept["doc_type"],
                    enhancements,
                    components_str,
                    now,
                ),
            )
            return template["id"]

    def get_material_template(self, template_id: int) -> Optional[Dict]:
        """获取材料模板"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM local_material_templates WHERE id = ?",
                (template_id,),
            )
            row = cursor.fetchone()
            if row:
                result = dict(row)
                if result.get("components"):
                    try:
                        parsed = json.loads(result["components"])
                        # 处理双重序列化的情况
                        if isinstance(parsed, str):
                            parsed = json.loads(parsed)
                        result["components"] = parsed
                    except json.JSONDecodeError:
                        result["components"] = []
                return result
            return None

    def list_material_templates(self, category: str = None) -> List[Dict]:
        """列出所有材料模板"""
        with self._conn() as conn:
            cursor = conn.cursor()
            if category:
                cursor.execute(
                    "SELECT * FROM local_material_templates WHERE category = ? ORDER BY display_name",
                    (category,),
                )
            else:
                cursor.execute(
                    "SELECT * FROM local_material_templates ORDER BY display_name"
                )
            results = []
            for row in cursor.fetchall():
                result = dict(row)
                if result.get("components"):
                    try:
                        parsed = json.loads(result["components"])
                        # 处理双重序列化的情况
                        if isinstance(parsed, str):
                            parsed = json.loads(parsed)
                        result["components"] = parsed
                    except json.JSONDecodeError:
                        result["components"] = []
                results.append(result)
            return results

    def delete_material_template(self, template_id: int) -> bool:
        """删除材料模板（级联删除版本）"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM local_material_templates WHERE id = ?",
                (template_id,),
            )
            return cursor.rowcount > 0

    def save_template_version(self, version: Dict) -> int:
        """保存模板版本（从服务端同步）"""
        now = datetime.now().isoformat()

        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO local_template_versions
                (id, material_template_id, effective_date, file_path, file_size, server_hash, local_hash, markers, verified_at, synced_at)
                VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    material_template_id = excluded.material_template_id,
                    effective_date = excluded.effective_date,
                    file_path = excluded.file_path,
                    file_size = excluded.file_size,
                    server_hash = excluded.server_hash,
                    local_hash = excluded.local_hash,
                    markers = excluded.markers,
                    verified_at = excluded.verified_at,
                    synced_at = excluded.synced_at
                """,
                (
                    version["id"],
                    version["material_template_id"],
                    version["effective_date"],
                    version.get("file_path", ""),
                    version.get("file_size", 0),
                    version.get("server_hash", ""),
                    version.get("local_hash", ""),
                    version.get("markers"),
                    version.get("verified_at"),
                    now,
                ),
            )
            return version["id"]

    def remove_conflicting_versions(self, template_id: int, effective_date: str,
                                     keep_id: int, protect_from: Optional[int] = None) -> List[Dict]:
        """删掉本机「同一模板、同一生效日期」上别的版本行，返回被删的行（含 file_path）

        本机 `local_template_versions` 上写着 `UNIQUE(material_template_id,
        effective_date)`：一个模板在同一天只能有一版。服务器上把旧版删掉、同一天重新
        上传一份（新版本号是新的 id）之后，本机若只按 id upsert 就会撞这个唯一约束——
        异常被 handler 咽成 `{"success": false}`，旧行连同旧文件一直留着，导出按日期
        取版本取到的还是旧的。所以存新版之前必须先把同期的旧行挪开。

        被删行的 `file_path` 交回调用方删文件（这里不碰磁盘，与
        `prune_templates_not_in` 同一个口径：库归这里，文件归 handler）。

        `protect_from` 给了就只挪开 id < protect_from 的旧行，id ≥ 它的（本机自己上传的）
        不动，由调用方决定跳过这一版。不传则不设下限。
        """
        cond, params = _id_filter("id", [keep_id], negate=True)
        where = "material_template_id = ? AND effective_date = ? AND " + cond
        args = [template_id, effective_date] + params
        if protect_from is not None:
            where += " AND id < ?"
            args.append(int(protect_from))
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                f"SELECT * FROM local_template_versions WHERE {where}", args)
            rows = [dict(row) for row in cursor.fetchall()]
            if not rows:
                return []
            cursor.execute(
                f"DELETE FROM local_template_versions WHERE {where}", args)
            return rows

    def get_template_version(self, version_id: int) -> Optional[Dict]:
        """获取模板版本"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM local_template_versions WHERE id = ?",
                (version_id,),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def list_template_versions(self, template_id: int) -> List[Dict]:
        """列出模板的所有版本"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT * FROM local_template_versions
                WHERE material_template_id = ?
                ORDER BY effective_date DESC
                """,
                (template_id,),
            )
            return [dict(row) for row in cursor.fetchall()]

    def get_effective_version(self, template_id: int, date: str = None) -> Optional[Dict]:
        """获取指定日期生效的版本（找最近的生效日期）"""
        if date is None:
            date = datetime.now().strftime("%Y-%m-%d")

        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT * FROM local_template_versions
                WHERE material_template_id = ? AND effective_date <= ?
                ORDER BY effective_date DESC
                LIMIT 1
                """,
                (template_id, date),
            )
            row = cursor.fetchone()
            return dict(row) if row else None

    def update_version_local_hash(self, version_id: int, local_hash: str) -> bool:
        """更新版本的本地哈希值"""
        now = datetime.now().isoformat()
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                UPDATE local_template_versions
                SET local_hash = ?, verified_at = ?
                WHERE id = ?
                """,
                (local_hash, now, version_id),
            )
            return cursor.rowcount > 0

    def get_versions_needing_sync(self) -> List[Dict]:
        """获取需要同步的版本（本地哈希与服务端不一致或本地文件不存在）"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT v.*, t.display_name as template_name
                FROM local_template_versions v
                JOIN local_material_templates t ON v.material_template_id = t.id
                WHERE v.local_hash IS NULL
                   OR v.local_hash = ''
                   OR v.local_hash != v.server_hash
                   OR v.file_path IS NULL
                   OR v.file_path = ''
                ORDER BY v.material_template_id, v.effective_date DESC
                """
            )
            return [dict(row) for row in cursor.fetchall()]

    def save_material_package(self, package: Dict) -> int:
        """保存材料包（从服务端同步）"""
        now = datetime.now().isoformat()

        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                INSERT INTO local_material_packages
                (id, name, display_name, description, generate_pdf, synced_at)
                VALUES (?, ?, ?, ?, ?, ?)
                ON CONFLICT(id) DO UPDATE SET
                    name = excluded.name,
                    display_name = excluded.display_name,
                    description = excluded.description,
                    generate_pdf = excluded.generate_pdf,
                    synced_at = excluded.synced_at
                """,
                (
                    package["id"],
                    package["name"],
                    package.get("display_name", package["name"]),
                    package.get("description", ""),
                    int(package.get("generate_pdf", False)),
                    now,
                ),
            )
            return package["id"]

    def get_material_package(self, package_id: int) -> Optional[Dict]:
        """获取材料包"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM local_material_packages WHERE id = ?",
                (package_id,),
            )
            row = cursor.fetchone()
            if row:
                result = dict(row)
                result["generate_pdf"] = bool(result.get("generate_pdf", 0))
                return result
            return None

    def get_material_package_by_name(self, name: str) -> Optional[Dict]:
        """按名称获取材料包"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM local_material_packages WHERE name = ?",
                (name,),
            )
            row = cursor.fetchone()
            if row:
                result = dict(row)
                result["generate_pdf"] = bool(result.get("generate_pdf", 0))
                return result
            return None

    def list_material_packages(self) -> List[Dict]:
        """列出所有材料包"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "SELECT * FROM local_material_packages ORDER BY display_name"
            )
            results = []
            for row in cursor.fetchall():
                result = dict(row)
                result["generate_pdf"] = bool(result.get("generate_pdf", 0))
                results.append(result)
            return results

    def delete_material_package(self, package_id: int) -> bool:
        """删除材料包（级联删除关联）"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                "DELETE FROM local_material_packages WHERE id = ?",
                (package_id,),
            )
            return cursor.rowcount > 0

    def save_package_templates(self, package_id: int, template_ids: List[int]) -> bool:
        """保存包-模板关联"""
        with self._conn() as conn:
            cursor = conn.cursor()
            # 先删除原有关联
            cursor.execute(
                "DELETE FROM local_package_templates WHERE package_id = ?",
                (package_id,),
            )
            # 插入新关联
            for idx, template_id in enumerate(template_ids):
                cursor.execute(
                    """
                    INSERT INTO local_package_templates
                    (package_id, material_template_id, sort_order)
                    VALUES (?, ?, ?)
                    """,
                    (package_id, template_id, idx),
                )
            return True

    def get_package_templates(self, package_id: int) -> List[Dict]:
        """获取包内的模板列表"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute(
                """
                SELECT t.*, pt.sort_order
                FROM local_material_templates t
                JOIN local_package_templates pt ON t.id = pt.material_template_id
                WHERE pt.package_id = ?
                ORDER BY pt.sort_order
                """,
                (package_id,),
            )
            results = []
            for row in cursor.fetchall():
                result = dict(row)
                if result.get("components"):
                    try:
                        parsed = json.loads(result["components"])
                        # 处理双重序列化的情况
                        if isinstance(parsed, str):
                            parsed = json.loads(parsed)
                        result["components"] = parsed
                    except json.JSONDecodeError:
                        result["components"] = []
                results.append(result)
            return results

    def prune_templates_not_in(self, template_ids: List[int], version_ids: List[int],
                               protect_from: Optional[int] = None) -> Dict:
        """按服务器清单修剪本机：清单里没有的模板与版本删掉，返回被删的行

        WebSubmit 本机没有「自己建模板/版本」的入口（`template.*` 里只有 `saveFromServer`
        会写这两张表，反向同步也是先把本机已有的版本传上服务器再整份重拉），所以
        **本机的模板与版本全部来自服务器，清单里没有的就是服务器上已删的**，删掉是安全的。
        此前的同步只 upsert，服务器上删掉的版本、整个删掉的模板在本机永远赖着不走。

        一个事务里按外键方向删：版本 → 包-模板关联 → 模板。**材料包行本身不删**
        （包是本机导出用的配置，服务器删模板不该把包带走；只是不再引用它）。

        两个清单都为空同样是"清空"而不是"什么都不做"（见 `_id_filter`）：调用方必须
        在清单确实取到了之后才调它，取清单失败时不要拿空清单来调。

        `protect_from`（本机能自建模板的宿主传本机 id 下限）给了就守住本机自己造的东西：
        - id ≥ protect_from 的模板与版本一条都不删；
        - 服务器上已删、但名下还挂着本机版本的模板留着，只删它名下来自服务器的版本；
        - 包-模板关联只跟着真正删掉的模板走。
        不传时清单里没有就删。

        返回 `{"templates": [...], "versions": [...]}`，版本行带 `file_path`，
        文件由调用方删（这里不碰磁盘）。
        """
        with self._conn() as conn:
            cursor = conn.cursor()

            # 要删的模板：清单里没有的那批（这些 id 也就是"服务器上已删的模板"）
            tpl_cond, tpl_params = _id_filter("id", template_ids, negate=True)
            if protect_from is not None:
                tpl_cond, tpl_params = f"({tpl_cond}) AND id < ?", tpl_params + [int(protect_from)]
            cursor.execute(
                f"SELECT * FROM local_material_templates WHERE {tpl_cond}", tpl_params)
            removed_templates = [dict(row) for row in cursor.fetchall()]

            # 本机版本还挂在上面的模板不删（模板行得给它们当家）
            if protect_from is not None and removed_templates:
                hold_cond, hold_params = _id_filter(
                    "material_template_id", [row["id"] for row in removed_templates], negate=False)
                cursor.execute(
                    f"SELECT DISTINCT material_template_id FROM local_template_versions "
                    f"WHERE {hold_cond} AND id >= ?", hold_params + [int(protect_from)])
                keep = {row[0] for row in cursor.fetchall()}
                removed_templates = [row for row in removed_templates if row["id"] not in keep]
            removed_template_ids = [row["id"] for row in removed_templates]

            # 要删的版本：清单里没有的，外加挂在被删模板名下的（同一句里判完再删，
            # 免得留下指向已删模板的孤儿行——SQLite 默认不启用外键，不会自动带走）
            ver_cond, ver_params = _id_filter("id", version_ids, negate=True)
            own_cond, own_params = _id_filter("material_template_id",
                                              removed_template_ids, negate=False)
            ver_where = f"({ver_cond} OR {own_cond})"
            ver_args = ver_params + own_params
            if protect_from is not None:
                ver_where += " AND id < ?"
                ver_args = ver_args + [int(protect_from)]
            cursor.execute(
                f"SELECT * FROM local_template_versions WHERE {ver_where}", ver_args)
            removed_versions = [dict(row) for row in cursor.fetchall()]

            cursor.execute(
                f"DELETE FROM local_template_versions WHERE {ver_where}", ver_args)
            # 按上面筛剩的 id 点名删模板与关联（空清单时 `_id_filter` 给 1=0，一条都不动）
            pkg_cond, pkg_params = _id_filter("material_template_id", removed_template_ids, negate=False)
            cursor.execute(f"DELETE FROM local_package_templates WHERE {pkg_cond}", pkg_params)
            tpl_del, tpl_del_params = _id_filter("id", removed_template_ids, negate=False)
            cursor.execute(f"DELETE FROM local_material_templates WHERE {tpl_del}", tpl_del_params)

            return {"templates": removed_templates, "versions": removed_versions}

    def clear_local_templates(self) -> Dict[str, int]:
        """清空所有本地模板数据"""
        with self._conn() as conn:
            cursor = conn.cursor()
            cursor.execute("DELETE FROM local_package_templates")
            pkg_tpl = cursor.rowcount
            cursor.execute("DELETE FROM local_material_packages")
            pkgs = cursor.rowcount
            cursor.execute("DELETE FROM local_template_versions")
            versions = cursor.rowcount
            cursor.execute("DELETE FROM local_material_templates")
            templates = cursor.rowcount
            return {
                "templates": templates,
                "versions": versions,
                "packages": pkgs,
                "package_templates": pkg_tpl,
            }

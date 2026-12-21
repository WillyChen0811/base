# pybase.archive —— 传档共用库（查找、目标判定、清单比对、备份、版本库、上传）

这个包是「项目档案传档」的共用底座：查服务器上新旧编号对应的项目目录（缓存 + SMB 只读核实），
按策略判定上传目标（同步 / 新建 / 分叉 / 人工选 / 受阻），采集与比对本地和服务器项目清单，
覆盖前备份远端文档，维护项目本地的不可变文档版本库（SQLite 台账 + 快照），并执行已确认的
上传计划。目前由两个宿主调用：WebSubmit 的 `filecore/filecore/archive/`（走
`websubmit_compat` 兼容策略与旧 RPC 形状）和 xxyi-work 的
`xxyi_work/biz/funcs/archive_base.py`（走 `three_place` 策略）。包本身零业务默认值：
根目录、编号、SMB 客户端、缓存、项目链接判定全部由宿主注入（见「宿主要提供什么」）。

## 模块一览

| 模块 | 做什么 | 主要函数/类 |
| --- | --- | --- |
| `models` | 查找与目标判定之间的数据结构（路径均为 SMB 共享内相对路径） | `Root`、`Candidate`、`RootCheck`、`LookupResult`、`TargetDecision`、`norm_path(path)`、`root_for(path, roots, *, include_root=False)` |
| `cache` | 宿主的目录索引缓存：读快照、核实结果回写 | `CacheRead`、`VerificationEvent`、`DirectoryCache`（Protocol）、`MemoryDirectoryCache`（测试替身） |
| `lookup` | 查缓存、根第一层与已知候选，SMB 只读核实 | `LookupPolicy`、`DirectoryReader`（Protocol）、`lookup_project(codes, roots, cache, smb, *, policy, preset=None) -> LookupResult` |
| `target` | 根据查找结果选上传目标（不做任何 I/O） | `decide_target(lookup, *, policy, preset=None) -> TargetDecision`、`folder_name(code, short_name) -> str` |
| `inventory` | 有界项目清单读取与纯比对（本地目录或 SMB 项目子树） | `read_inventory(source, *, scope, smb=None) -> Inventory`、`compare_inventories(inventories, *, fingerprints=None) -> ConflictTable`、`validate_relative_path(path) -> str`、`to_seconds(value) -> str` |
| `inventory_compat` | WebSubmit 现有对账协议的清单采集（dict 形状） | `walk_local(root, include_media=False)`、`walk_remote(root, list_dir, include_media=False)`、`list_local_contents(local_folder)` |
| `conflicts` | WebSubmit 旧上传 RPC 的冲突检测 mixin | `FileConflict`、`ConflictMixin.detect_conflicts(local_items, remote_folder, remote_may_be_missing=False)`、`recheck_identical(conflicts, *, local_digest, remote_digest)` |
| `backup` | 本机项目备份与远端覆盖前留存 | `prepare_backup(project_dir, inventory, *, store, smb, draft_id) -> BackupResult`、`preserve_before_overwrite(store, smb, entry) -> VersionRef \| None`、`OverwriteEntry`、`BackupItem`、`BackupResult` |
| `transfer` | 执行已确认的上传计划（兼容/确认两种语义） | `apply_upload(plan, *, smb, store, progress=None, checkpoint=None, control=None, ledger=None) -> UploadResult`、`UploadPlan`、`UploadTarget`、`ExpectedVersion`、`UploadResult`、`SentLedgerMixin` |
| `compare` | 本地文档与各服务器位置逐一比对、差异入库、本地基线 | `same_as_remote(client, local_full, remote_path, local_ident, entry, cache=None, force=False)`、`compare_with_servers(client, local_path, vaults, force_hash=False, *, kind_labels=None, local_walker=walk_local, remote_walker=walk_remote)`、`retrieve_missing(client, seen, subdirs, *, store_factory=VersionStore)`、`local_baseline(local_path, subdirs, *, store_factory=VersionStore)` |
| `paths` | 历史版本路径保护规则（防符号链接绕过） | `HISTORY_DIR`（`"历史版本"`）、`is_history_relpath(path)`、`is_legacy_backup_path(path)`、`is_history_path(path)` |
| `versions` | 项目本地不可变文档版本库（SQLite 台账 + 快照 + JSON 索引导出） | `VersionStore`、`open_version_store(project_dir, *, subdirs=(), allow_project_link=None, default_category=DEFAULT_CATEGORY)`、`is_document(path)`、`find_project_root(path, *, allow_project_link=None, is_project_layout=None)`、`is_managed(path, *, allow_project_link=None, is_project_layout=None)` |
| `document_diff` | 有界、确定性的文档内容差异摘要（不作删除依据） | `compare_documents(left, right) -> dict` |

`__init__.py` 只导出查找/目标判定一层：`CacheRead`、`Candidate`、`DirectoryCache`、
`LookupPolicy`、`LookupResult`、`MemoryDirectoryCache`、`Root`、`RootCheck`、
`TargetDecision`、`VerificationEvent`、`decide_target`、`folder_name`、`lookup_project`。

## 两种目标策略

`decide_target(lookup, *, policy, ...)` 与 `lookup_project(..., policy=...)` 接受
`PolicyName = "three_place" | "websubmit_compat"`（`lookup.py`）。

### websubmit_compat

兼容 WebSubmit 旧行为（`target.py::_compat`）：

- 目标 place：预设（preset）`kind` 为 `existing`/`new` 且预设根是 `working_personal`
  根时选个人在办，否则选公共在办；`lookup` 阶段 `working_only` 时 `vault` 候选被过滤。
- 预设 `kind="existing"` 且带 `path`：该路径命中缓存里 `source="registered"` 且
  `presence="unknown"` 的登记项时 → `blocked`（PRESET_UNREADABLE，读不到登记目录在不在）；
  在该路径出现在候选中时 → `sync` 到它。
- 目标 place 内候选恰有 1 个，且（`status="project"` 且 `presence="present"`，或
  `status="project"` 且 `verification="parent_unreadable"`）→ `sync`；
  有多个或未能核实 → `choose`；
  一个都没有 → `create`（预设根存在且不是 `vault` 时带上它作为 `create_roots`）。

### three_place

`three_place` 判定规则（照 `target.py::decide_target` 实际代码）。术语：
候选按 place 分组时 `presence="missing"` 的不算数；「已核实」= `status="project"`
且 `presence="present"`（`_sure`）。前置：任一 place 没有配置任何根 → 追加警告
「未配置X根目录，按无项目处理」；任一根的 `RootCheck` 缺失或 `listing` 不是
`checked`/`empty` → 视为根不可读；索引覆盖不完整（`deeper_covered` 为假或
`truncated`）→ 产生索引警告。按下表自上而下取第一条命中的分支：

| 公共在办 | 个人在办 | 存档 | 其他条件 | 动作 |
| --- | --- | --- | --- | --- |
| 任意 | 任意 | 任意 | 任一 place 候选多于 1 个，或存在未核实候选，或根不可读 | 公共/个人在办有已核实候选 → `choose`（请人工确认目标）；否则 `blocked` |
| 有 | 有 | 任意 | 上面未命中（两边各恰 1 个已核实） | `fork`：目标=个人在办那份，`requires_confirmation=True`，`compare_ids`=公共+个人的全部已核实候选 |
| 有 | 无 | 任意 | | `sync`：公共在办那份，无需确认 |
| 无 | 有 | 有 | | `sync`：个人在办那份（「同步个人在办」），无需确认 |
| 无 | 有 | 无 | | `sync`：个人在办那份，`requires_confirmation=True`（特殊情况） |
| 无 | 无 | 有 | 个人在办没配根 | `blocked`（请先配置个人在办根目录） |
| 无 | 无 | 无 | 公共在办没配根 | `blocked`（请先配置公共在办根目录） |
| 无 | 无 | 任意 | 索引覆盖不完整 | `blocked`（先刷新索引再确认是否新建） |
| 无 | 无 | 任意 | 目标 place 有多个根 | `choose`：选一个根新建 |
| 无 | 无 | 有 | 个人在办恰 1 个根 | `create`：在个人在办新建 |
| 无 | 无 | 无 | 公共在办恰 1 个根 | `create`：在公共在办新建 |

`fork`/`sync` 之外，`create` 时 `create_roots` 是目标 place 的全部根；`target.py` 的
`folder_name(code, short_name)` 生成新目录名「编号 空格 简称」（编号不得含目录名非法
字符，简称须 1–7 个汉字/英文字母/数字）。

## 关键数据结构（`models.py`、`inventory.py`、`backup.py`、`transfer.py`、`cache.py`）

- `Place = "working" | "working_personal" | "vault"`（公共在办 / 个人在办 / 存档）；
  `PLACES` 按此顺序。
- `Root(id, path, place, order=0, scan_depth=1)`：一个配置根；路径是共享内相对路径。
- `Candidate(id, path, root_id, place, status, presence="unknown", source="cache", verification="")`：
  `status ∈ "project"|"pending"`，`presence ∈ "present"|"missing"|"unknown"`，
  `source ∈ "cache"|"registered"|"first_level"`。
- `RootCheck(listing="not_checked", deeper_covered=False, truncated=False, unverified=False, limited=False)`：
  每个根本次核实状态；`listing ∈ "checked"|"empty"|"failed"|"not_checked"`。
- `LookupResult(roots, candidates=(), root_checks={}, index_time=None, requests=0, warnings=(), cache_hits=0)`；
  属性 `candidates_by_place` 返回各 place 中 `presence != "missing"` 的候选。
- `TargetDecision(action, reason="", target_id=None, create_roots=(), candidates_by_place={}, compare_ids=(), warnings=(), requires_confirmation=False)`；
  `action ∈ "sync"|"create"|"fork"|"choose"|"blocked"`。
- `CacheRead(candidates=(), registered=(), index_time=None, covered_roots=frozenset(), truncated_roots=frozenset(), warnings=())`；
  `VerificationEvent(action, candidate)`，`action ∈ "confirmed"|"removed"|"discovered"`。
- 清单侧：`InventorySource(id, path, kind="local")`（`kind ∈ "local"|"working"|"working_personal"|"vault"`）、
  `InventoryScope(documents_only=False, paths=())`、`InventoryEntry(rel_path, size, mtime="", is_dir=False)`、
  `Inventory(source, entries, unread=(), errors=(), scope)`、`InventoryIssue(kind, rel_path, message, source_ids=(), paths=())`。
- `FileVariant(variant_id, source_id, availability, size=None, mtime="", digest=None, snapshot_ref=None, can_open=False)`；
  `ConflictRow(row_id, rel_path, kind, variants, state, allowed_choices=(), selected=None)`
  （`state ∈ "same"|"different"|"missing"|"unread"|"probably_same"`；choice 只有
  `"upload_local"`/`"keep_server"`，且仅在恰好两个来源=1 本地 + 1 可写端时给出）；
  `ConflictTable(sources, rows, incomplete_sources=(), errors=(), draft_id=None, revision=0)`。
- 备份侧：`OverwriteEntry(local_path, remote_path)`、`BackupItem(rel_path, source_id, outcome, version_id=None, sha256=None)`
  （`outcome ∈ "created"|"reused"|"out_of_scope"|"failed"`）、
  `BackupResult(state, history_path, items, errors)`（`state ∈ "ready"|"failed"`）。
- 上传侧：`UploadTarget(path, place="working", new_folder_name=None)`、
  `ExpectedVersion(local_sha256, remote_sha256)`（`None` 表示已确认远端不存在）、
  `UploadPlan(task_id, draft_id, revision, project_dir, target, files, expected_versions={}, kept_items=(), done_items=(), project_codes=(), creation_roots=(), compatibility=False)`、
  `UploadProgress(file=None, bytes=None)`、`UploadCheckpoint(file_done=None, folder_created=None)`、
  `UploadResult(status, target_path, total=0, uploaded=[], kept=[], failed=[], done_items=[], errors=[], folder_created=False)`
  （`status ∈ "completed"|"failed"|"paused"|"canceled"`；`legacy_result()` 出旧 RPC 形状）。

## 版本库（`versions.py`、`paths.py`）

- 位置：`<项目目录>/<分类>/历史版本`。分类默认 `DEFAULT_CATEGORY = "6-其他"`，
  可由 `subdirs` 里第一个名字含「其他」的目录替代；若某子目录下已有
  `历史版本/档案台账.sqlite3`（`DB_NAME`）或 `历史版本/档案索引.json`（`INDEX_NAME`）
  则沿用现有台账，出现多个直接报错「项目存在多个历史台账」。台账旁有 `档案索引.json`
  导出与 `.lock` 文件锁（跨进程 OS 锁）。
- 快照命名：`历史版本/文档/<file_id>/V<序号:03d>_<uuid4 hex 前 8 位>_<原文件名>`，
  如 `V001_0123abcd_检测报告.txt`。
- 不变量：所有版本（含正位那一版）都在库里，正位文件只是选中版本的一份拷贝；
  「当前是哪一版」不设指针，按内容哈希现场判定（`current_version_id()`/`current_version()`）。
  覆盖前 `ensure_stored()` 一句即可，永不丢东西。文件路径记相对路径，整项目搬迁不改变
  文件身份（`relocate()`）。
- 只有 `is_document(path)`（按扩展名，见 `DOCUMENT_EXTENSIONS`）的文件才留快照；
  非文档（录屏、zip 等）一律不入快照库。
- 旧格式兼容：历史上 `supersede.keep_old` 在「其他」目录生成平铺时间戳备份
  `<原文件名>_YYYYMMDD-HHMMSS[-序号].<扩展名>`。该机制已退场，但识别保留
  （`paths.py::_LEGACY_BACKUP`、`is_legacy_backup_path()`），这类文件不算正式报告，
  且 `scan_documents()` 会以 `source="legacy"` 把它们收进台账
  （见 `tests/archive/test_versions.py`）。
- 占用提醒阈值 `ARCHIVE_USAGE_ALERT_BYTES = 500 * 1024 * 1024`（唯一绝对数，供
  `usage()` 文案用），不做自动瘦身。
- 只写空位：`replace()` 的 `expected_sha256` 为空（`""` 或 `None`，新建、另存）时，用「目标已存在就失败」的
  原子操作落盘（`os.link`；不支持硬链接时退回 `O_CREAT|O_EXCL` 独占创建再拷贝），撞名报 `VersionConflict`，
  外来文件不动；有期望值（覆盖）时照旧 `os.replace`。独占创建的退路在建出目标之后出错（写一半失败、写完发现
  目标已被换掉）一律不按路径删目标，把这次的版本和事件记为 `conflict`，报「写入未完整确认」。
- 已知限制：
  - **冲突记录提交失败**：台账写不进时，即使提示未确认，重新打开后也可能把内容相同的外来文件记为写入成功，
    请核对文件来源。
  - **Ctrl-C 等中断原样抛出**：中断后重新打开时，按文件内容判断是否写完，无法区分内容相同的替换文件。
  - **保留半成品**：写入失败后，目标位置可能留有不完整的文件，请核对后再使用或清理。

## 宿主要提供什么（注入点）

- **缓存适配器**：实现 `cache.DirectoryCache` Protocol——`server_key`、
  `read(server_key, codes, roots) -> CacheRead`、`apply_verification(server_key, events)`；
  测试可用 `MemoryDirectoryCache`。
- **SMB 只读接口**（查找阶段）：`lookup.DirectoryReader` Protocol——三态
  `exists(path) -> bool | None`、`list_dir(path) -> list[dict]`（条目含 `name`/`is_dir`，
  远端清单还需 `size`/`modified_at`）。
- **SMB 写侧客户端**（备份/上传阶段）：`download_file`、`exists`、`mkdir`（兼容）、
  `mkdir_exclusive`（确认策略建目录）、`upload_to_project(source, remote_path, project_root=..., replace_existing=..., byte_progress_callback=..., mtime_ns=...)`，
  可选 `upload_file`、`upload_if_unchanged`（条件写入；确认策略覆盖已有远端文件时没有它会暂停）。
- **项目链接判定**：`VersionStore`/`open_version_store`/`find_project_root`/`is_managed`
  接受 `allow_project_link(path) -> bool`（宿主放行项目根上的符号链接时用）与
  `is_project_layout(names) -> bool`（没有台账时按目录布局识别项目根）。
- **上传执行回调**：`apply_upload` 的 `progress`（文件/字节进度）、`checkpoint`
  （`file_done`/`folder_created` 断点持久化，宿主负责保存）、`control()`（返回
  `continue`/`pause`/`cancel`）、`ledger`（WebSubmit 定版/时间戳/去向记录入口，
  缺省 `_Ledger`）。
- **比对注入**：`compare_with_servers` 的 `kind_labels`、`local_walker`/`remote_walker`；
  `retrieve_missing`/`local_baseline` 的 `store_factory` 与 `subdirs`；
  `compare_inventories` 的 `fingerprints`（(来源 id, 相对路径) → 摘要）；
  `recheck_identical` 的 `local_digest`/`remote_digest`。

## 怎么跑测试

测试在 `py/tests/archive/`（`test_archive.py`、`test_archive_inventory.py`、
`test_archive_transfer.py`、`test_versions.py`），全部用假 SMB/内存缓存，不碰真服务器。
按仓库规矩**不在本机跑测试套件**——在 Studio 测试机上经 `testhost` 跑，例如：

```bash
python3 base/testhost/client.py --host omlxwake@192.168.147.196 --key ~/.ssh/xxyi_testhost \
  run --repo base=base --env-file py/testenv.json --workdir base py/tests/archive
```

（`--env-file` 是相对被测仓库根的路径，`py/testenv.json` 是 base/py 的环境描述；
单个测试文件路径可以替换末尾参数，只跑一个文件也行。）宿主仓库侧联动的端到端验证在各自仓库做：xxyi-work 用
`tests/testenv.json`，websubmit 用 `testhost.json`。

"""「6-其他」子目录名的解析 —— 原「覆盖前先挪旧版」机制退场后留下的唯一活儿。

**这个模块原来管的是"覆盖之前把旧文件挪进 6-其他、改名留时间戳"**（`keep_old`/
`restore`）。那套补救机制存在的唯一理由是"覆盖可能丢东西"：现在 `VersionStore`
落地了"所有版本都在版本库里、正位只是当前选中那一版的一份拷贝"这条不变量
（见 `filecore/archive/versions.py`），覆盖之前 `ensure_stored()`/`replace()`
内部的基准捕获就已经保证旧内容进了库，前提不成立了，`keep_old`/`restore`
连同它们生成的带时间戳旧文件一起下线——不再挪文件、不再有 `xxx_20260822-143012.docx`
这种命名、也不需要"写失败要挪回来"（`replace()` 只在暂存文件就绪后才
`os.replace()` 到正位，中途失败正位那份原样未动，不必额外挪回）。

**`target_subdir` 留下来**：它答的是"『6-其他』这个标准子目录，用户改没改名"
这个更基础的问题，`merge_local`（把散落的材料合并、冲突的放「其他」）仍要用它，
与 supersede 机制本身是否存在无关。

**存量的带时间戳旧文件不会自己消失**：这套机制上线有一阵了，用户磁盘上已经
躺着历史上产生的 `xxx_20260822-143012.docx`。识别这批文件的逻辑
（`shared.archive_policy.is_legacy_backup_path`，格式体检的 `exclude_superseded`
就靠它）因此**要留着**，不要因为"没人再生成它了"就把识别一起删掉——那会让
存量文件重新被统计进"当前有效材料"，格式体检的数字就不对了。
"""

from typing import List, Optional

# 找不到配置时的默认写法。清单里认"其他"两个字——用户可能改成 `6-其他资料`
DEFAULT_SUBDIR = "6-其他"


def target_subdir(subdirs: Optional[List[str]] = None) -> str:
    """标准子目录清单里名字带"其他"的那一条；取不到就用默认写法，不报错。"""
    for name in subdirs or []:
        if "其他" in name:
            return name
    return DEFAULT_SUBDIR

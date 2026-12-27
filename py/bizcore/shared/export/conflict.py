"""文件冲突检测与处理

提供导出时的文件冲突检测和处理功能。
"""

import os
from typing import List, Dict, Any, Optional
from dataclasses import dataclass, field, replace


@dataclass
class FileConflict:
    """文件冲突信息"""
    name: str              # 文件名
    category: str          # 分类目录
    path: str              # 完整路径
    size: int              # 已存在文件大小

    def to_dict(self) -> Dict[str, Any]:
        return {
            'name': self.name,
            'category': self.category,
            'path': self.path,
            'size': self.size,
        }


@dataclass
class ExportFile:
    """待导出的一份材料：`ExportPlanner` 排出来、后半截照着写盘。

    **这是前半截与后半截之间唯一的货币**，两端六条路径都用它，不要在某一端
    另揣一份并行的信息（组件配置原先就是这样：本地在写盘那一步又回头
    `get_material_template` 查了一遍库）。
    """
    template_id: int
    display_name: str
    source_path: str
    output_subdir: str
    output_name: str
    version_markers: list = None  # 选中版本声明的定位符列表（None=版本无声明）
    # 按设备展开的材料（repeat_source='device'）勾选的设备/工具，每项 {name, serial}。
    # None=普通材料，不做展开。空列表=出一张待人工填写的空表。
    repeat_devices: list = None
    components: list = None       # 已解析的组件流水线配置
    enhancements: tuple = ()      # 这份模版勾选启用的排版增强名
    category: str = ""            # 材料分类内部标识（output_subdir 是它换算出的目录名）
    # 这一趟**实际用掉**的日期：选版本用它，按 date_source 回填也用它。
    # 回填绝不回头再取一遍导出参数，见 shared/export/date_writeback.py
    use_date: str = ""
    # `use_date` 是用户在导出界面上给的，还是程序兜底借来的。**借来的不回填**：
    # 报告日期空着时兜底会退到接收日期，文件照出、封面照印，但把接收日期的值
    # 写进报告日期是程序自己编的。这只是回填的门，不改 `use_date` 本身
    date_from_user: bool = False
    date_source: str = ""         # receipt/report/testing/manual
    writeback_date: bool = False  # 这份模版的导出日期要不要回填进报告
    # 这份文档上**印的**编号（`shared.codes.DocCodes`），按 `use_date` 定新旧两套。
    # 查数据仍用报告身份 (project_code, report_serial)，这个只管关键字与文件名
    doc_codes: Any = None

    def to_dict(self) -> Dict[str, Any]:
        return {
            'template_id': self.template_id,
            'display_name': self.display_name,
            'source_path': self.source_path,
            'output_subdir': self.output_subdir,
            'output_name': self.output_name,
        }


@dataclass
class ExportResult:
    """单个文件的导出结果"""
    name: str
    category: str
    status: str              # created, overwritten, renamed, skipped, error
    path: Optional[str] = None
    error: Optional[str] = None
    # 覆盖时上一版在版本库里的快照路径。**原先这里是"旧件被挪去哪了"**
    # （`6-其他/<原名>_<时间戳>.docx`），那套挪文件的补救机制已经退场——现在
    # 所有版本（含当前那版）本来就都在版本库里，覆盖之前先入库即可，不必再挪。
    # 但"上一版还找得回来"这件事仍然必须告诉用户，否则他只知道"已覆盖"。
    # **这是快照路径，不是给人看的**（目录名是 UUID），界面上只说"在版本历史里"，
    # 不要把它拼给用户看
    superseded: Optional[str] = None
    # Word 刷新页数与警告（XXYI 导出用；页数给了才写进结果）
    page_count: Optional[int] = None
    warnings: list = field(default_factory=list)

    def to_dict(self) -> Dict[str, Any]:
        result = {
            'name': self.name,
            'category': self.category,
            'status': self.status,
        }
        if self.path:
            result['path'] = self.path
        if self.error:
            result['error'] = self.error
        if self.page_count is not None:
            result['page_count'] = self.page_count
            result['warnings'] = self.warnings
        if self.superseded:
            result['superseded'] = self.superseded
        return result


@dataclass
class ExportSummary:
    """导出汇总结果"""
    success: bool = True
    message: str = ""
    project_folder: str = ""
    total_files: int = 0
    total_overwritten: int = 0
    total_renamed: int = 0
    total_skipped: int = 0
    files: List[ExportResult] = field(default_factory=list)
    errors: List[Dict[str, str]] = field(default_factory=list)
    # 这一趟里"没做成/没做全"的事：模版没有有效版本被跳过、某一节没数据被移除、
    # 附表或第一章结论没生成……**原先这些只进日志**，用户拿到的是"导出完成"，
    # 而少了一份材料他不数是不会发现的
    notes: List[str] = field(default_factory=list)

    # 导出日期回填的结果（见 shared/export/date_writeback.py）。
    # **两条分支都要带上**：有冲突那次也已经回填过了（回填在渲染之前、
    # 查冲突之前），界面据此决定要不要刷新报告列表。
    fields_written: Dict[str, str] = field(default_factory=dict)
    fields_preserved: List[str] = field(default_factory=list)

    # 冲突相关
    has_conflicts: bool = False
    conflicts: List[FileConflict] = field(default_factory=list)
    total_templates: int = 0

    def to_dict(self) -> Dict[str, Any]:
        result = {
            'success': self.success,
            'message': self.message,
            'fields_written': dict(self.fields_written),
            'fields_preserved': list(self.fields_preserved),
        }

        if self.has_conflicts:
            result['has_conflicts'] = True
            result['conflicts'] = [c.to_dict() for c in self.conflicts]
            result['project_folder'] = self.project_folder
            result['total_templates'] = self.total_templates
        else:
            result['project_folder'] = self.project_folder
            result['total_files'] = self.total_files
            result['total_overwritten'] = self.total_overwritten
            result['total_renamed'] = self.total_renamed
            result['total_skipped'] = self.total_skipped
            result['files'] = [f.to_dict() for f in self.files]
            if self.errors:
                result['errors'] = self.errors
            if self.notes:
                result['notes'] = self.notes

        return result


def detect_conflicts(
    files: List[ExportFile],
    project_folder: str
) -> List[FileConflict]:
    """检测文件冲突

    Args:
        files: 待导出的文件列表
        project_folder: 项目文件夹路径

    Returns:
        冲突文件列表
    """
    conflicts = []
    for f in files:
        output_path = os.path.join(project_folder, f.output_subdir, f.output_name)
        if os.path.exists(output_path):
            conflicts.append(FileConflict(
                name=f.output_name,
                category=f.output_subdir,
                path=output_path,
                size=os.path.getsize(output_path),
            ))
    return conflicts


def generate_unique_filename(target_dir: str, filename: str) -> str:
    """生成不重复的文件名

    Args:
        target_dir: 目标目录
        filename: 原始文件名

    Returns:
        唯一的文件名
    """
    base, ext = os.path.splitext(filename)
    counter = 1
    new_name = filename
    while os.path.exists(os.path.join(target_dir, new_name)):
        new_name = f"{base}_{counter}{ext}"
        counter += 1
    return new_name


def resolve_output_name_conflicts(files: List[ExportFile]) -> List[ExportFile]:
    """解决输出文件名冲突（同一批次内）

    当多个模板生成同名输出文件时，自动添加序号。

    Args:
        files: 待导出的文件列表

    Returns:
        处理后的文件列表（原列表不变）
    """
    result = []
    seen_keys = set()

    for f in files:
        key = f"{f.output_subdir}/{f.output_name}"
        if key in seen_keys:
            # 名称冲突，添加序号
            base, ext = os.path.splitext(f.output_name)
            counter = 2
            while f"{f.output_subdir}/{base}_{counter}{ext}" in seen_keys:
                counter += 1
            new_name = f"{base}_{counter}{ext}"
            # 换个名字而已，**别顺手把别的信息弄丢**：原先这里是逐字段重建
            # 对象，于是重名的那一份会掉光 version_markers / repeat_devices
            # （改名之后定位符声明没了，那份文档就是按"版本无声明"渲染的）。
            # 用 `replace` 只动名字，以后加字段也不会再漏。
            f = replace(f, output_name=new_name)
            key = f"{f.output_subdir}/{new_name}"

        seen_keys.add(key)
        result.append(f)

    return result

"""统一数据模型

定义 backend 和 filecore 共用的数据结构。
"""

from dataclasses import dataclass, field
from typing import Optional, List, Dict, Any


@dataclass
class Requirement:
    """需求数据模型"""
    requirement_seq: str = ""
    requirement_name: str = ""
    requirement_description: str = ""
    requirement_type: str = "功能"
    test_result: Optional[str] = None
    test_conclusion: Optional[str] = None
    # 稳定身份标识（下游关联挂靠用），见 shared/db/models.NeedsData.requirement_uid
    requirement_uid: Optional[str] = None

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典"""
        return {
            'requirement_seq': self.requirement_seq,
            'requirement_name': self.requirement_name,
            'requirement_description': self.requirement_description,
            'requirement_type': self.requirement_type,
            'test_result': self.test_result,
            'test_conclusion': self.test_conclusion,
            'requirement_uid': self.requirement_uid,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> 'Requirement':
        """从字典创建"""
        return cls(
            requirement_seq=data.get('requirement_seq', ''),
            requirement_name=data.get('requirement_name', ''),
            requirement_description=data.get('requirement_description', ''),
            requirement_type=data.get('requirement_type', '功能'),
            test_result=data.get('test_result'),
            test_conclusion=data.get('test_conclusion'),
            requirement_uid=data.get('requirement_uid'),
        )


@dataclass
class TestCase:
    """测试用例数据模型"""
    case_id: str = ""
    requirement_seq: str = ""
    case_name: str = ""
    precondition: str = "系统正常使用"
    step: str = "1"
    operation: str = ""
    expected_result: str = ""
    actual_result: str = "与预期一致"

    def to_list(self) -> List[str]:
        """转换为列表"""
        return [
            self.case_id,
            self.requirement_seq,
            self.case_name,
            self.precondition,
            self.step,
            self.operation,
            self.expected_result,
            self.actual_result,
        ]


@dataclass
class ComponentContext:
    """组件执行上下文"""
    document_path: str
    project_code: str
    report_serial: str
    workspace_path: str = ""
    metadata: Dict[str, Any] = field(default_factory=dict)
    errors: List[str] = field(default_factory=list)
    warnings: List[str] = field(default_factory=list)

    def add_error(self, message: str):
        """添加错误信息"""
        self.errors.append(message)

    def add_warning(self, message: str):
        """添加警告信息"""
        self.warnings.append(message)

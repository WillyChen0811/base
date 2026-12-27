"""统一的报告数据提供者接口

设计原则：
- 定义统一的数据格式
- backend 和 filecore 都实现相同的返回格式
- 无数据时返回空对象/空列表，不抛异常
"""

from dataclasses import dataclass, field
from typing import List, Dict, Optional, Any


@dataclass
class ReportData:
    """统一的报告数据格式

    所有数据获取接口都必须返回此格式
    """
    # 标识
    project_code: str
    report_serial: str
    report_serials: List[str] = field(default_factory=list)

    # 基本信息
    report_info: Dict[str, Any] = field(default_factory=dict)

    # 需求列表（统一格式）
    features: List[Dict[str, Any]] = field(default_factory=list)

    # 环境信息（无数据时为空字典，不是 None）
    env_info: Dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> Dict[str, Any]:
        """转换为字典格式"""
        return {
            "project_code": self.project_code,
            "report_serial": self.report_serial,
            "report_serials": self.report_serials,
            "report_info": self.report_info,
            "features": self.features,
            "env_info": self.env_info,
        }

    @classmethod
    def from_dict(cls, data: Dict[str, Any]) -> "ReportData":
        """从字典创建实例"""
        return cls(
            project_code=data.get("project_code", ""),
            report_serial=data.get("report_serial", ""),
            report_serials=data.get("report_serials", []),
            report_info=data.get("report_info", {}),
            features=data.get("features", []),
            env_info=data.get("env_info", {}),
        )


class ReportProvider:
    """报告数据提供者基类

    定义统一的接口，backend 和 filecore 都实现此接口
    """

    def get_report(self, project_code: str, report_serial: str) -> ReportData:
        """获取完整报告数据

        返回统一格式的 ReportData
        无数据时：report_info={}, features=[], env_info={}
        """
        raise NotImplementedError

    def save_report(self, project_code: str, report_serial: str, data: ReportData) -> bool:
        """保存报告数据

        返回是否成功
        """
        raise NotImplementedError

    def list_reports(self, **kwargs) -> List[Dict[str, Any]]:
        """列出报告

        返回报告列表
        """
        raise NotImplementedError

    def delete_report(self, project_code: str, report_serial: str = None) -> bool:
        """删除报告

        返回是否成功
        """
        raise NotImplementedError

    def get_report_serials(self, project_code: str) -> List[str]:
        """获取项目下所有报告编号

        返回编号列表，无数据时返回空列表
        """
        raise NotImplementedError

"""上传检查逻辑（纯函数）

提供上传前的各种检查功能，不依赖数据库。
"""

from typing import Tuple, List, Optional, Dict, Any


class UploadChecker:
    """上传检查器（纯逻辑）

    提供以下检查功能：
    - 检查必要信息是否缺失
    - 检查格式警告
    - 检查序号变更
    """

    @staticmethod
    def check_missing_info(
        report_info_dict: Dict[str, Any],
        detected_project_code: Optional[str],
        report_serial: Optional[str],
    ) -> Tuple[Optional[str], Optional[str], List[str]]:
        """检查必要信息是否缺失

        Args:
            report_info_dict: 解析出的报告信息字典
            detected_project_code: 检测到的项目编号
            report_serial: 报告流水号

        Returns:
            Tuple[project_code, report_serial, missing_fields]:
            - project_code: 最终的项目编号（可能为 None）
            - report_serial: 最终的报告流水号（可能为 None）
            - missing_fields: 缺失字段列表
        """
        missing_fields = []

        # 检查 project_code：页眉/文件名检测值优先，表格解析值只作兜底
        project_code = detected_project_code or report_info_dict.get("项目编号")
        if not project_code:
            missing_fields.append("project_code")

        # 检查 report_serial
        final_report_serial = report_serial
        if not final_report_serial:
            missing_fields.append("report_serial")

        return project_code, final_report_serial, missing_fields

    @staticmethod
    def has_format_warning(format_warning: Optional[str]) -> bool:
        """是否有格式警告

        Args:
            format_warning: 格式警告信息

        Returns:
            是否存在格式警告
        """
        return bool(format_warning)

    @staticmethod
    def has_seq_changes(seq_changes: Optional[List[Dict]]) -> bool:
        """是否有序号变更

        Args:
            seq_changes: 序号变更列表

        Returns:
            是否存在序号变更
        """
        return bool(seq_changes)

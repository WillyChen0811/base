"""模板同步模块

从远程服务器同步表格模板到本地
"""

import logging
from typing import List, Dict, Any

from pybase.rpc.client import RPCClient, RPCError

logger = logging.getLogger(__name__)


def sync_table_templates(
    remote_client: RPCClient,
    local_db,
    template_type: str = None,
) -> Dict[str, Any]:
    """从远程同步表格模板到本地

    Args:
        remote_client: 远程 RPC 客户端
        local_db: 本地 TableTemplateDB 实例
        template_type: 可选，只同步指定类型

    Returns:
        同步结果 {synced: int, skipped: int, errors: [...]}
    """
    result = {
        "synced": 0,
        "skipped": 0,
        "errors": [],
    }

    try:
        # 1. 从远程获取模板列表
        response = remote_client.call("tableTemplate.list", template_type=template_type)

        if not response.get("success"):
            result["errors"].append(f"获取远程模板失败: {response.get('message')}")
            return result

        templates = response.get("templates", [])
        logger.info(f"从远程获取到 {len(templates)} 个模板")

        # 2. 逐个同步到本地
        for template in templates:
            try:
                template_type = template.get("template_type")
                config_key = template.get("config_key")
                template_xml = template.get("template_xml")

                if not all([template_type, config_key, template_xml]):
                    result["skipped"] += 1
                    continue

                # 保存到本地
                local_db.save(
                    template_type=template_type,
                    config_key=config_key,
                    template_xml=template_xml,
                    description=template.get("description"),
                    metadata=template.get("extra_metadata"),
                )
                result["synced"] += 1
                logger.debug(f"同步模板: {template_type}/{config_key}")

            except Exception as e:
                error_msg = f"同步 {template.get('template_type')}/{template.get('config_key')} 失败: {e}"
                result["errors"].append(error_msg)
                logger.error(error_msg)

    except RPCError as e:
        result["errors"].append(f"RPC 错误: {e}")
    except Exception as e:
        result["errors"].append(f"同步失败: {e}")

    logger.info(f"同步完成: {result['synced']} 成功, {result['skipped']} 跳过, {len(result['errors'])} 错误")
    return result


def sync_single_template(
    remote_client: RPCClient,
    local_db,
    template_type: str,
    config_key: str,
) -> Dict[str, Any]:
    """同步单个模板

    Args:
        remote_client: 远程 RPC 客户端
        local_db: 本地 TableTemplateDB 实例
        template_type: 模板类型
        config_key: 配置键

    Returns:
        同步结果
    """
    try:
        # 从远程获取
        response = remote_client.call(
            "tableTemplate.get",
            template_type=template_type,
            config_key=config_key,
        )

        if not response.get("success"):
            return {"success": False, "message": response.get("message", "获取失败")}

        template = response.get("template")
        if not template:
            return {"success": False, "message": "模板不存在"}

        # 保存到本地
        template_id = local_db.save(
            template_type=template.get("template_type"),
            config_key=template.get("config_key"),
            template_xml=template.get("template_xml"),
            description=template.get("description"),
            metadata=template.get("extra_metadata"),
        )

        return {
            "success": True,
            "template_id": template_id,
            "message": f"同步成功: {template_type}/{config_key}",
        }

    except RPCError as e:
        return {"success": False, "message": f"RPC 错误: {e}"}
    except Exception as e:
        return {"success": False, "message": f"同步失败: {e}"}

"""Tool: backup_list — 列出系统备份（只读）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "backup_list"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出系统备份（按时间倒序）：id/名称/类型/状态/文件大小/表数/记录数/创建人/时间/备注。"
        "仅管理员可见；恢复与出厂重置不在 AI 工具范围（必须走管理页人工操作）。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_admin(ctx, 'GET', '/backups')
    items = data if isinstance(data, list) else []
    backups = [{
        'id': b.get('id'),
        'name': b.get('name'),
        'type': b.get('type'),
        'status': b.get('status'),
        'fileSize': b.get('fileSize'),
        'tablesCount': b.get('tablesCount'),
        'recordsCount': b.get('recordsCount'),
        'createdBy': b.get('createdBy'),
        'createdAt': b.get('createdAt'),
        'note': b.get('note') or '',
    } for b in items]
    return json.dumps({'total': len(backups), 'backups': backups}, ensure_ascii=False)

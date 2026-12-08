"""Tool: backup_create — 创建一次全量手动备份。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "backup_create"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "创建一次全量手动备份（数据库 + 数据文件等，产物较大、耗时可能数分钟，超时上限 10 分钟）。"
        "高风险变更（批量删改数据、发布编排）前可建议用户先跑一次，并在执行前用 question 确认。"
        "仅支持创建与列表；**恢复/出厂重置严禁通过 AI 执行**。需要 admin.backup 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "note": {"type": "string", "description": "备份备注（建议写明用途）"},
        },
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'backup_create')
    note = ((input or {}).get('note') or '').strip()
    body = {'note': note} if note else {}
    data = forward_admin(ctx, 'POST', '/backups', body, timeout=600)
    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': 'created',
        'id': row.get('id'), 'name': row.get('name'),
        'fileSize': row.get('fileSize'),
        'createdAt': row.get('createdAt'),
        'next': '用 backup_list 查看备份记录',
    }, ensure_ascii=False)

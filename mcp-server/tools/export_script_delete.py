"""Tool: export_script_delete — 删除导出脚本。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "export_script_delete"

from tools.registry import register_meta
register_meta(NAME, group='exec', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "删除一个导出脚本。**不可逆**：所有数据页上登记的该脚本会被自动移除。"
        "调用前先用 list_export_scripts 确认，并用 question 工具向用户确认。"
        "需要 admin.export_scripts 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "脚本 id"},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'export_script_delete')
    sid = ((input or {}).get('id') or '').strip()
    if not sid:
        raise ValueError('id 必填（先用 list_export_scripts 查脚本）')
    forward_admin(ctx, 'DELETE', f'/exportScripts/{sid}')
    return json.dumps({'deleted': True, 'id': sid,
                       'note': '数据页上的该脚本登记已自动移除'}, ensure_ascii=False)

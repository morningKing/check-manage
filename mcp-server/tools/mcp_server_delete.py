"""Tool: mcp_server_delete — 删除外部 MCP 服务。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "mcp_server_delete"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "删除一个**外部** MCP 服务（内置 check-manage 不可删）。**不可逆**，"
        "对新建会话生效（已存在的会话不受影响）。调用前用 question 工具确认。"
        "需要 admin.ai_settings 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "外部 MCP 服务 id（来自 mcp_server_list）"},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'mcp_server_delete')
    sid = ((input or {}).get('id') or '').strip()
    if not sid:
        raise ValueError('id 必填（先用 mcp_server_list 查服务）')
    forward_admin(ctx, 'DELETE', f'/ai/mcp-servers/{sid}')
    return json.dumps({'deleted': True, 'id': sid,
                       'note': '对新建 AI 会话生效'}, ensure_ascii=False)

"""Tool: mcp_server_list — 列出内置与外部 MCP 服务（只读）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "mcp_server_list"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出 AI 可用的 MCP 服务：内置 check-manage（不可通过工具修改）与外部服务"
        "（id/名称/类型/url/命令/是否启用）。外部服务会合并进每个新建 AI 会话的 "
        "opencode.json。需要 admin.ai_settings 权限。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_admin(ctx, 'GET', '/ai/mcp-servers')
    out = data if isinstance(data, dict) else {}
    servers = [{
        'id': s.get('id'),
        'name': s.get('name'),
        'type': s.get('type'),
        'url': s.get('url'),
        'command': s.get('command') or [],
        'enabled': bool(s.get('enabled')),
        'createdAt': s.get('createdAt') or s.get('created_at'),
    } for s in (out.get('servers') or [])]
    return json.dumps({
        'total': len(servers),
        'servers': servers,
        'internal': out.get('internal') or {},
        'note': '内置 check-manage 由平台托管，不通过 mcp_server_save/delete 修改',
    }, ensure_ascii=False)

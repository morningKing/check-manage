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
        "（id/名称/类型/url/命令/是否启用，以及凭据托管状态）。外部服务会合并进每个新建 "
        "AI 会话的 opencode.json。带 credential 的外部服务，其请求头凭据由平台托管："
        "调用它的工具返回鉴权失败时，用 mcp_credential_refresh 刷新后重试。"
        "需要 admin.ai_settings 权限。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def credential_summary(cred) -> dict:
    """凭据托管的模型可见摘要：状态与版本，不含请求头的值，也不含刷新脚本命令。"""
    if not cred:
        return {}
    return {
        'header': cred.get('header'),
        'trigger': cred.get('trigger') or 'probe',
        'version': cred.get('version') or 0,
        'expiresAt': cred.get('expiresAt'),
        'lastStatus': cred.get('lastStatus'),
        'lastRefreshAt': cred.get('lastRefreshAt'),
        'lastRefreshBy': cred.get('lastRefreshBy'),
        'lastError': cred.get('lastError'),
        'autoRefresh': bool((cred.get('autoRefresh') or {}).get('enabled')),
    }


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_admin(ctx, 'GET', '/ai/mcp-servers')
    out = data if isinstance(data, dict) else {}
    servers = []
    for s in (out.get('servers') or []):
        item = {
            'id': s.get('id'),
            'name': s.get('name'),
            'type': s.get('type'),
            'url': s.get('url'),
            'command': s.get('command') or [],
            'enabled': bool(s.get('enabled')),
            'createdAt': s.get('createdAt') or s.get('created_at'),
        }
        summary = credential_summary(s.get('credential'))
        if summary:
            item['credential'] = summary
        servers.append(item)
    return json.dumps({
        'total': len(servers),
        'servers': servers,
        'internal': out.get('internal') or {},
        'note': '内置 check-manage 由平台托管，不通过 mcp_server_save/delete 修改；'
                '外部服务的请求头值与刷新脚本不在此列出',
    }, ensure_ascii=False)

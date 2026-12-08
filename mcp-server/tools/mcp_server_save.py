"""Tool: mcp_server_save — 新建或更新外部 MCP 服务。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "mcp_server_save"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='write')

_MERGE = ('name', 'type', 'url', 'command', 'headers', 'environment', 'enabled')

TOOL = types.Tool(
    name=NAME,
    description=(
        "新建或更新一个**外部** MCP 服务（remote=URL / local=命令）。不传 id = 新建"
        "（必填 name、type；remote 需 url，local 需 command）；传 id = 更新（只传要改的键）。"
        "服务会合并进新建 AI 会话的 opencode.json，已存在的会话不生效（需新会话）。"
        "新增能改变 AI 可用工具面，保存前必须用 question 工具向用户确认。"
        "内置 check-manage 不能通过本工具修改。需要 admin.ai_settings 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "服务 id（传了就是更新）"},
            "name": {"type": "string", "description": "服务名称（会话内唯一标识）"},
            "type": {"type": "string", "enum": ["remote", "local"],
                     "description": "remote（远程 URL）/ local（本地命令）"},
            "url": {"type": "string", "description": "remote 的 MCP URL"},
            "command": {"type": "array", "items": {"type": "string"},
                        "description": "local 的启动命令数组"},
            "headers": {"type": "object", "description": "remote 请求头（可空）"},
            "environment": {"type": "object", "description": "local 环境变量（可空）"},
            "enabled": {"type": "boolean", "description": "是否启用（默认 true）"},
        },
        "additionalProperties": False,
    },
)


def _norm_body(inp: dict) -> dict:
    body = {}
    for k in ('name', 'url'):
        if inp.get(k) is not None:
            body[k] = str(inp[k]).strip()
    if inp.get('type') is not None:
        body['type'] = str(inp['type']).strip()
    if inp.get('command') is not None:
        if not isinstance(inp['command'], list):
            raise ValueError('command 必须是数组')
        body['command'] = [str(c) for c in inp['command']]
    for k in ('headers', 'environment'):
        if inp.get(k) is not None:
            if not isinstance(inp[k], dict):
                raise ValueError(f'{k} 必须是对象')
            body[k] = inp[k]
    if inp.get('enabled') is not None:
        body['enabled'] = bool(inp['enabled'])
    if body.get('type') and body['type'] not in ('remote', 'local'):
        raise ValueError("type 只支持 remote / local")
    return body


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'mcp_server_save')
    inp = input or {}
    sid = (inp.get('id') or '').strip()
    patch = _norm_body(inp)
    if sid:
        current = forward_admin(ctx, 'GET', '/ai/mcp-servers')
        servers = (current or {}).get('servers') or []
        cur = next((s for s in servers if s.get('id') == sid), None)
        if not cur:
            raise ValueError(f'外部 MCP 服务不存在（内置服务不可改）: {sid}')
        body = {k: cur.get(k) for k in _MERGE}
        body.update(patch)
        data = forward_admin(ctx, 'PUT', f'/ai/mcp-servers/{sid}', body)
        action = 'updated'
    else:
        body = patch
        if not body.get('name') or not body.get('type'):
            raise ValueError('新建外部 MCP 必填 name 与 type')
        if body['type'] == 'remote' and not body.get('url'):
            raise ValueError('remote 类型必须提供 url')
        if body['type'] == 'local' and not (body.get('command') or []):
            raise ValueError('local 类型必须提供 command')
        data = forward_admin(ctx, 'POST', '/ai/mcp-servers', body)
        action = 'created'
    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': action,
        'server': {'id': row.get('id'), 'name': row.get('name'),
                   'type': row.get('type'), 'enabled': row.get('enabled')},
        'note': '对新建 AI 会话生效（已有会话需新开会话）',
    }, ensure_ascii=False)

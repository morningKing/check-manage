"""Tool: mcp_credential_refresh — 刷新外部 MCP 服务的请求头凭据，并让它在当前会话生效。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import AdminApiError, forward_admin
from tools._data_api import ensure_writable

NAME = "mcp_credential_refresh"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='write')

# 平台内置服务由平台托管，凭据不对外部开放
INTERNAL_NAMES = ('check-manage',)

TOOL = types.Tool(
    name=NAME,
    description=(
        "刷新一个外部 MCP 服务的请求头凭据，并让它在**当前会话立即生效**（平台重连该服务）。"
        "何时调用：调用某外部 MCP 的工具返回 Unauthorized / token expired / 凭据无效 / "
        "认证失败 等鉴权类错误时——先调用本工具（server=该服务名，可用 mcp_server_list 查看），"
        "再在下一步重新调用刚才失败的工具。新值由管理员配置的刷新脚本产生，不需要你提供，"
        "也不会返回给你。内置 check-manage 不能通过本工具刷新。需要 admin.ai_settings 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "server": {"type": "string",
                       "description": "外部 MCP 服务名或 id（来自 mcp_server_list）"},
        },
        "required": ["server"],
        "additionalProperties": False,
    },
)


def _find(servers, key):
    for s in servers:
        if s.get('id') == key or s.get('name') == key:
            return s
    return None


def _next_step(result: dict) -> str:
    """告诉模型接下来做什么：刷新只是前半程，重试才是目的。"""
    sess = result.get('session') or {}
    retry = '请在下一步重新调用刚才失败的工具。'
    caveat = ('若你把本工具与该服务的工具放在同一批并行调用里，那一批里的调用仍会失败'
              '（连接刚被替换），属正常，重试即可。')
    if not sess:
        return '凭据已刷新。' + retry
    if sess.get('pushed') and sess.get('status') == 'connected':
        tail = '本会话已用新凭据重连成功。'
    elif sess.get('pushed'):
        tail = (f"本会话重连返回 {sess.get('status')}（{sess.get('error') or '无详情'}），"
                "通常是新凭据仍被上游拒绝。")
    else:
        tail = (f"本会话未能热重连（{sess.get('error')}），"
                "新凭据会在下次回合开始时生效。")
    return tail + retry + caveat


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, NAME)
    key = str((input or {}).get('server') or '').strip()
    if not key:
        raise ValueError('server 必填（外部 MCP 服务名或 id，可用 mcp_server_list 查看）')
    if key in INTERNAL_NAMES:
        raise ValueError('内置 check-manage 由平台托管，不能通过本工具刷新')
    listing = forward_admin(ctx, 'GET', '/ai/mcp-servers') or {}
    servers = listing.get('servers') or []
    server = _find(servers, key)
    if not server:
        names = ', '.join(str(s.get('name')) for s in servers) or '（无）'
        raise ValueError(f'外部 MCP 服务不存在: {key}。现有外部服务: {names}')
    if not server.get('credential'):
        raise ValueError(
            f'外部 MCP 服务「{server.get("name")}」未配置凭据托管，无法自动刷新；'
            '请告知管理员在 AI 配置的外部 MCP 服务里配置刷新脚本')
    try:
        result = forward_admin(
            ctx, 'POST', f'/ai/mcp-servers/{server["id"]}/credential/refresh',
            {'source': 'llm', 'sessionId': getattr(ctx, 'session_id', None)})
    except AdminApiError as e:
        # 路由的错误信息不含密钥（刷新服务已保证），原样交给模型
        raise ValueError(e.message or f'刷新失败（{e.status}）') from None
    result = result if isinstance(result, dict) else {}
    return json.dumps({
        'ok': True,
        'server': result.get('name') or server.get('name'),
        'status': result.get('status'),            # refreshed / unchanged / cooldown
        'version': result.get('version'),
        'header': result.get('header'),
        'headerValue': result.get('headerValue'),  # 脱敏值
        'expiresAt': result.get('expiresAt'),
        'session': result.get('session') or {},
        'next': _next_step(result),
    }, ensure_ascii=False)

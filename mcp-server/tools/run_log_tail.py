"""Tool: run_log_tail — 读取平台运行日志尾部（只读）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "run_log_tail"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='read')

_LOG_FILES = ('chat', 'serve', 'flask-stdout', 'flask-stderr', 'server',
              'proxy-run', 'proxy-backend', 'proxy-mcp', 'proxy-opencode')

TOOL = types.Tool(
    name=NAME,
    description=(
        "读取平台运行日志的尾部（只读）。file 默认 chat（AI 对话日志）；"
        "serve=OpenCode serve 日志（诊断 AI 回合卡死/提供商错误首选），"
        "flask-stdout/flask-stderr=后端输出。offset=-1 表示从文件末尾按行取；"
        "offset>=0 是字节偏移（配合上次返回的 nextOffset 增量跟读）。"
        "limit 最大 1000。日志含聊天内容与提示词，需要 admin.ai_chat_admin 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "file": {"type": "string", "enum": list(_LOG_FILES),
                     "description": "日志逻辑名（默认 chat）"},
            "offset": {"type": "integer", "description": "字节偏移（-1=从末尾）"},
            "limit": {"type": "integer", "description": "最多返回行数（默认 200，最大 1000）"},
        },
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    inp = input or {}
    name = (inp.get('file') or 'chat').strip()
    if name not in _LOG_FILES:
        raise ValueError(f'file 只支持 {"/".join(_LOG_FILES)}')
    q = {'file': name}
    if inp.get('offset') is not None:
        q['offset'] = int(inp['offset'])
    if inp.get('limit') is not None:
        q['limit'] = int(inp['limit'])
    data = forward_admin(ctx, 'GET', '/ai/logs/tail', query_params=q)
    return json.dumps(data if isinstance(data, dict) else {}, ensure_ascii=False)

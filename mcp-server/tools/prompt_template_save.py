"""Tool: prompt_template_save — 新建或更新提示词模板。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "prompt_template_save"

from tools.registry import register_meta
register_meta(NAME, group='automation', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "新建或更新提示词模板（当前用户私有）。不传 id = 新建；传 id = 整体更新"
        "（name 与 content 都要给）。模板可在创建批任务时通过 template_id 复用，"
        "action_checks 可携带动作门禁期望（批任务自动继承）。模板名对同一用户唯一，"
        "重名会返回冲突错误。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "模板 id（传了就是更新）"},
            "name": {"type": "string", "description": "模板名称（必填）"},
            "content": {"type": "string", "description": "提示词正文（必填）"},
            "action_checks": {
                "type": "array", "items": {"type": "object"},
                "description": "动作门禁期望（可空）",
            },
        },
        "required": ["name", "content"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    inp = input or {}
    name = (inp.get('name') or '').strip()
    content = (inp.get('content') or '').strip()
    if not name or not content:
        raise ValueError('name 与 content 必填')
    body = {'name': name, 'content': content}
    if inp.get('action_checks') is not None:
        if not isinstance(inp['action_checks'], list):
            raise ValueError('action_checks 必须是数组')
        body['action_checks'] = inp['action_checks']
    tid = (inp.get('id') or '').strip()
    if tid:
        data = forward_route(ctx, 'PUT', f'/ai/chat/prompt-templates/{tid}', body)
        action = 'updated'
    else:
        data = forward_route(ctx, 'POST', '/ai/chat/prompt-templates', body)
        action = 'created'
    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': action,
        'template': {'id': row.get('id'), 'name': row.get('name')},
    }, ensure_ascii=False)

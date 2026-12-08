"""Tool: prompt_template_delete — 删除提示词模板。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "prompt_template_delete"

from tools.registry import register_meta
register_meta(NAME, group='automation', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "删除一个提示词模板。**不可逆**；已有批任务不受影响（模板只在创建时引用）。"
        "调用前先用 prompt_template_list 确认，并用 question 工具向用户确认删除。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "模板 id（来自 prompt_template_list）"},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    tid = ((input or {}).get('id') or '').strip()
    if not tid:
        raise ValueError('id 必填（先用 prompt_template_list 查模板）')
    forward_route(ctx, 'DELETE', f'/ai/chat/prompt-templates/{tid}')
    return json.dumps({'deleted': True, 'id': tid}, ensure_ascii=False)

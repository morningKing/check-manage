"""Tool: prompt_template_list — 列出当前用户的提示词模板。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "prompt_template_list"

from tools.registry import register_meta
register_meta(NAME, group='automation', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出当前用户的提示词模板（批量任务可复用、可携带动作门禁）。"
        "返回 id/名称/内容/门禁配置/更新时间。保存或删除模板前先用它确认现有模板，"
        "避免重名（模板名对同一用户唯一）。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_route(ctx, 'GET', '/ai/chat/prompt-templates')
    items = data if isinstance(data, list) else []
    templates = [{
        'id': t.get('id'),
        'name': t.get('name'),
        'content': t.get('content'),
        'actionChecks': t.get('action_checks') or t.get('actionChecks'),
        'updatedAt': t.get('updated_at') or t.get('updatedAt'),
    } for t in items]
    return json.dumps({'total': len(templates), 'templates': templates},
                      ensure_ascii=False)

"""Tool: batch_list — 列出当前用户的批任务（最近在前）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "batch_list"

from tools.registry import register_meta
register_meta(NAME, group='batch', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "分页列出当前用户的批任务（最近在前），返回 id/名称/状态/总数/完成/失败/"
        "取消/暂停/模型/创建时间。AI 定时任务触发的运行也会出现在这里"
        "（名称带「AI定时·」前缀）。查看单个批的子任务明细用 batch_get。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "page": {"type": "integer", "description": "页码，默认 1"},
            "page_size": {"type": "integer", "description": "每页条数，默认 20，最大 100"},
        },
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    inp = input or {}
    try:
        page = max(1, int(inp.get('page') or 1))
        page_size = min(100, max(1, int(inp.get('page_size') or 20)))
    except (TypeError, ValueError):
        raise ValueError('page / page_size 必须是整数')
    data = forward_route(ctx, 'GET', '/ai/chat/batches',
                         query_params={'page': page, 'pageSize': page_size})
    items = (data or {}).get('items') or []
    batches = [{
        'id': b.get('id'),
        'name': b.get('name'),
        'status': b.get('status'),
        'total': b.get('total'),
        'completed': b.get('completed'),
        'failed': b.get('failed'),
        'cancelled': b.get('cancelled'),
        'paused': b.get('paused'),
        'agent': b.get('agent'),
        'model': b.get('model'),
        'createdAt': b.get('created_at'),
    } for b in items]
    return json.dumps({'total': (data or {}).get('total'),
                       'page': page, 'pageSize': page_size,
                       'batches': batches}, ensure_ascii=False)

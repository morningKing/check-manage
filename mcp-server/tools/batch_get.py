"""Tool: batch_get — 批任务详情与子任务状态。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "batch_get"

from tools.registry import register_meta
register_meta(NAME, group='batch', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "查看单个批任务的详情：批次状态/进度/提示词，以及每个子会话的状态、模型、"
        "错误信息、门禁通过与失败数。排查「为什么这条没跑完」时先用它定位是哪个子任务，"
        "再用 analyze_trace(session_id=子会话 id) 深入分析。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "batch_id": {"type": "string", "description": "批任务 id（来自 batch_list）"},
        },
        "required": ["batch_id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    bid = ((input or {}).get('batch_id') or '').strip()
    if not bid:
        raise ValueError('batch_id 必填（先用 batch_list 查批任务）')
    data = forward_route(ctx, 'GET', f'/ai/chat/batches/{bid}')
    batch = (data or {}).get('batch') or {}
    sessions = (data or {}).get('sessions') or []
    prompt = batch.get('prompt') or ''
    out = {
        'batch': {
            'id': batch.get('id'),
            'name': batch.get('name'),
            'status': batch.get('status'),
            'total': batch.get('total'),
            'completed': batch.get('completed'),
            'failed': batch.get('failed'),
            'cancelled': batch.get('cancelled'),
            'paused': batch.get('paused'),
            'agent': batch.get('agent'),
            'model': batch.get('model'),
            'createdAt': batch.get('created_at'),
            'prompt': prompt[:800] + ('…' if len(prompt) > 800 else ''),
        },
        'sessions': [{
            'id': s.get('id'),
            'status': s.get('status'),
            'batchSeq': s.get('batch_seq'),
            'model': s.get('model'),
            'error': s.get('error_message'),
            'lastMessage': s.get('last_message_preview'),
            'gateFailed': s.get('gate_failed'),
            'gatePassed': s.get('gate_passed'),
        } for s in sessions],
    }
    return json.dumps(out, ensure_ascii=False)

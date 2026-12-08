"""Tool: batch_control — 暂停/恢复/中断/重试批任务。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route
from tools._data_api import ensure_writable

NAME = "batch_control"

from tools.registry import register_meta
register_meta(NAME, group='batch', access='write')

_ACTIONS = {
    'pause': 'pause',
    'resume': 'resume',
    'cancel': 'cancel',
    'retry_failed': 'retry-failed',
}

TOOL = types.Tool(
    name=NAME,
    description=(
        "控制批任务：pause=暂停（可 resume 续跑）、resume=继续暂停或中断的子任务、"
        "cancel=中断整批（可 resume 恢复）、retry_failed=把失败子任务重置后重跑。"
        "cancel / retry_failed 会中断或重跑正在执行的任务，调用前用 question 工具确认。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "batch_id": {"type": "string", "description": "批任务 id"},
            "action": {"type": "string",
                       "enum": list(_ACTIONS),
                       "description": "pause / resume / cancel / retry_failed"},
        },
        "required": ["batch_id", "action"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'batch_control')
    inp = input or {}
    bid = (inp.get('batch_id') or '').strip()
    action = (inp.get('action') or '').strip()
    if not bid:
        raise ValueError('batch_id 必填')
    if action not in _ACTIONS:
        raise ValueError(f'action 必须是 {"/".join(_ACTIONS)}')
    data = forward_route(ctx, 'POST', f'/ai/chat/batches/{bid}/{_ACTIONS[action]}')
    result = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': action,
        'batchId': bid,
        'result': result,
        'next': '用 batch_get(batch_id) 查看最新状态',
    }, ensure_ascii=False)

"""Tool: scan_task_delete — 删除 AI 定时任务（需 admin.ai_scan）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "scan_task_delete"

from tools.registry import register_meta
register_meta(NAME, group='automation', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "删除一个 AI 定时任务。**不可逆**：任务删除后，其正在处理中的记录会被"
        "回退为待处理状态。调用前必须用 question 工具向用户确认。需要 admin.ai_scan 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "任务 id（来自 scan_task_list）"},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    tid = ((input or {}).get('id') or '').strip()
    if not tid:
        raise ValueError('id 必填（先用 scan_task_list 查任务）')
    forward_route(ctx, 'DELETE', f'/ai-scan-tasks/{tid}')
    return json.dumps({'deleted': True, 'id': tid,
                       'note': '处理中的记录已回退为待处理状态'},
                      ensure_ascii=False)

"""Tool: scan_task_run — 立即触发一次 AI 定时任务（需 admin.ai_scan）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "scan_task_run"

from tools.registry import register_meta
register_meta(NAME, group='automation', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "立即触发一次 AI 定时任务（不等下个调度周期）。任务会认领待处理记录并创建"
        "批任务执行；本次运行结果用 batch_list / batch_get 查看。"
        "不改变任务的启用状态与调度周期。需要 admin.ai_scan 权限。"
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
    data = forward_route(ctx, 'POST', f'/ai-scan-tasks/{tid}/run-now')
    return json.dumps({
        'triggered': True,
        'message': (data or {}).get('message') or '已触发一次扫描',
        'next': '用 batch_list 查看本次运行创建的批任务进度',
    }, ensure_ascii=False)

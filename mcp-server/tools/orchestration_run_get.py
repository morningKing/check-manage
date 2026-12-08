"""Tool: orchestration_run_get — 查看编排 run 详情与节点进度。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "orchestration_run_get"

from tools.registry import register_meta
register_meta(NAME, group='orchestration', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "查看单个编排 run 的详情：状态、节点进度、当前步骤与输出。"
        "失败排查先看哪个节点状态异常，再用 analyze_trace 分析该步骤的子会话。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "run_id": {"type": "string", "description": "run id（来自 orchestration_run_list）"},
        },
        "required": ["run_id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    rid = ((input or {}).get('run_id') or '').strip()
    if not rid:
        raise ValueError('run_id 必填（先用 orchestration_run_list）')
    data = forward_admin(ctx, 'GET', f'/ai/orchestrations/runs/{rid}')
    return json.dumps(data if isinstance(data, dict) else {}, ensure_ascii=False)

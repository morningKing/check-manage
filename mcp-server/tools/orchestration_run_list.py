"""Tool: orchestration_run_list — 列出编排 run。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "orchestration_run_list"

from tools.registry import register_meta
register_meta(NAME, group='orchestration', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出编排 run（最近在前）：id/定义 id 与版本/状态/发起人/创建时间。"
        "单个 run 的节点进度与输出用 orchestration_run_get。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_admin(ctx, 'GET', '/ai/orchestrations/runs')
    runs = (data or {}).get('runs') if isinstance(data, dict) else data
    items = runs if isinstance(runs, list) else []
    out = [{
        'id': r.get('id'),
        'definitionId': r.get('definitionId') or r.get('definition_id'),
        'definitionVersion': r.get('definitionVersion') or r.get('definition_version'),
        'status': r.get('status'),
        'requestedBy': r.get('requestedBy') or r.get('requested_by'),
        'createdAt': r.get('createdAt') or r.get('created_at'),
    } for r in items]
    return json.dumps({'total': len(out), 'runs': out}, ensure_ascii=False)

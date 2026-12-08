"""Tool: orchestration_def_list — 列出编排定义（最新版本）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "orchestration_def_list"

from tools.registry import register_meta
register_meta(NAME, group='orchestration', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出编排定义（每个 id 的最新已发布版本）：id/版本/名称/描述/发布时间。"
        "编排是 DAG：agent（AI 执行）/approval（人工审批）/join（汇聚）三类节点，"
        "节点间用 advance/join/compensation 边连接。查看某个定义的节点与边用 "
        "orchestration_def_get。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_admin(ctx, 'GET', '/ai/orchestrations/definitions')
    defs = (data or {}).get('definitions') if isinstance(data, dict) else data
    items = defs if isinstance(defs, list) else []
    out = [{
        'id': d.get('id'),
        'version': d.get('version'),
        'name': d.get('name'),
        'description': d.get('description') or '',
        'publishedAt': d.get('publishedAt') or d.get('published_at'),
    } for d in items]
    return json.dumps({'total': len(out), 'definitions': out}, ensure_ascii=False)

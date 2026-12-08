"""Tool: dashboard_list — 列出当前用户可见的仪表盘（全局 + 自己的）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._dashboard_api import execute

NAME = "dashboard_list"

from tools.registry import register_meta
register_meta(NAME, group='dashboard', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出当前用户可见的仪表盘（全局 + 本人创建），返回 id/名称/描述/是否全局/"
        "图表数量。新建图表前先用它确认目标仪表盘；用户想新建仪表盘时把列表作为"
        "question 工具的选项，并提供「新建仪表盘」选项。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = execute(ctx, 'GET', '/dashboards')
    items = data if isinstance(data, list) else []
    out = [{
        'id': it.get('id'),
        'name': it.get('name'),
        'description': it.get('description') or '',
        'isGlobal': bool(it.get('isGlobal')),
        'widgetCount': len(it.get('layout') or []),
        'updatedAt': it.get('updatedAt'),
    } for it in items]
    return json.dumps({'dashboards': out, 'total': len(out)}, ensure_ascii=False)

"""Tool: dashboard_get — 读取单个仪表盘的完整布局（图表配置）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._dashboard_api import DashboardApiError, execute

NAME = "dashboard_get"

from tools.registry import register_meta
register_meta(NAME, group='dashboard', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "读取指定仪表盘的完整布局（每个图表的 type/title/config/metrics/groupBy）。"
        "用于新建图表前查看已有图表、避免重复或参考同类配置。"
        "参数：dashboard_id（必填，来自 dashboard_list）。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "dashboard_id": {"type": "string", "description": "仪表盘 ID"},
        },
        "required": ["dashboard_id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    dashboard_id = ((input or {}).get('dashboard_id') or '').strip()
    if not dashboard_id:
        raise DashboardApiError(400, 'dashboard_id 必填')
    data = execute(ctx, 'GET', f'/dashboards/{dashboard_id}')
    return json.dumps(data, ensure_ascii=False, default=str)

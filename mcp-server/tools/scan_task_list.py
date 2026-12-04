"""Tool: scan_task_list — 列出 AI 定时任务（需 admin.ai_scan 权限）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "scan_task_list"

from tools.registry import register_meta
register_meta(NAME, group='automation', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出全部 AI 定时任务（扫描数据页 → 按提示词逐条交给 AI → 回写状态与结果）。"
        "返回 id/名称/是否启用/集合/状态字段/扫描间隔/单次上限/最近运行与错误。"
        "修改或触发任务前先用它拿到 task_id。需要 admin.ai_scan 权限。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_route(ctx, 'GET', '/ai-scan-tasks')
    items = data if isinstance(data, list) else []
    tasks = [{
        'id': t.get('id'),
        'name': t.get('name'),
        'enabled': bool(t.get('enabled')),
        'collection': t.get('collection'),
        'statusField': t.get('statusField'),
        'pendingValue': t.get('pendingValue'),
        'scheduleIntervalMinutes': t.get('scheduleIntervalMinutes'),
        'maxRecordsPerScan': t.get('maxRecordsPerScan'),
        'agent': t.get('agent'),
        'lastRunAt': t.get('lastRunAt'),
        'lastScanCount': t.get('lastScanCount'),
        'lastError': t.get('lastError'),
    } for t in items]
    return json.dumps({'total': len(tasks), 'tasks': tasks}, ensure_ascii=False)

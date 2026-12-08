"""Tool: operation_log_query — 查询操作审计日志（只读）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "operation_log_query"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "查询操作审计日志（谁在什么时候改了什么）：支持按动作(action)、对象类型"
        "(targetType，如 page_config/menu/export_script)、操作人(operatorName 模糊)、"
        "时间范围(startTime/endTime, ISO 字符串)、分支(branchId)过滤，分页返回。"
        "排查「这个页面/菜单/脚本是谁改的」时用它。需要 admin.operation_logs 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "page": {"type": "integer", "description": "页码（默认 1）"},
            "page_size": {"type": "integer", "description": "每页条数（默认 20，最大 100）"},
            "action": {"type": "string", "description": "动作（create/update/delete/...）"},
            "target_type": {"type": "string", "description": "对象类型"},
            "operator_name": {"type": "string", "description": "操作人（模糊匹配）"},
            "start_time": {"type": "string", "description": "起始时间（含）"},
            "end_time": {"type": "string", "description": "结束时间（含）"},
            "branch_id": {"type": "string", "description": "分支 id"},
        },
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    inp = input or {}
    q = {}
    if inp.get('page') is not None:
        q['page'] = int(inp['page'])
    if inp.get('page_size') is not None:
        q['pageSize'] = min(100, max(1, int(inp['page_size'])))
    for src, dst in (('action', 'action'), ('target_type', 'targetType'),
                     ('operator_name', 'operatorName'), ('start_time', 'startTime'),
                     ('end_time', 'endTime'), ('branch_id', 'branchId')):
        if inp.get(src):
            q[dst] = str(inp[src])
    data = forward_admin(ctx, 'GET', '/operationLogs', query_params=q)
    return json.dumps(data if isinstance(data, dict) else {}, ensure_ascii=False)

"""Tool: orchestration_publish — 发布编排定义（或对同 id 发新版本）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "orchestration_publish"

from tools.registry import register_meta
register_meta(NAME, group='orchestration', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "发布编排定义。不传 definition_id = 新建定义；传 definition_id = 同 id 递增新版本"
        "（已发布版本不可变）。nodes 非空数组：kind=agent 的节点必须有 prompt_template；"
        "kind=approval 的节点必须声明 approval.requested_roles 或 requested_users；"
        "kind=join 的节点必须有多条入边。edges 元素 {source,target,kind}，kind 默认 "
        "advance，可选 join/compensation；DAG 不允许环。"
        "可选策略：retry_policy/timeout_policy/budget_policy/approval_policy/"
        "compensation_policy。发布前用 question 工具向用户确认节点与边的设计。"
        "需要 admin.ai_orchestration_admin 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "定义名称（必填）"},
            "description": {"type": "string", "description": "说明"},
            "definition_id": {"type": "string", "description": "对已有定义发新版本（可空）"},
            "nodes": {"type": "array", "items": {"type": "object"}, "description": "节点数组"},
            "edges": {"type": "array", "items": {"type": "object"}, "description": "边数组"},
            "retry_policy": {"type": "object", "description": "重试策略（可空）"},
            "timeout_policy": {"type": "object", "description": "超时策略（可空）"},
            "budget_policy": {"type": "object", "description": "预算策略（可空）"},
            "approval_policy": {"type": "object", "description": "审批策略（可空）"},
            "compensation_policy": {"type": "object", "description": "补偿策略（可空）"},
        },
        "required": ["name", "nodes"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'orchestration_publish')
    inp = input or {}
    name = (inp.get('name') or '').strip()
    nodes = inp.get('nodes')
    if not name:
        raise ValueError('name 必填')
    if not isinstance(nodes, list) or not nodes:
        raise ValueError('nodes 必填且必须是非空数组')
    body = {'name': name, 'nodes': nodes, 'edges': inp.get('edges') or []}
    for k in ('description', 'retry_policy', 'timeout_policy', 'budget_policy',
              'approval_policy', 'compensation_policy', 'definition_id'):
        if inp.get(k) is not None:
            body[k] = inp[k]
    data = forward_admin(ctx, 'POST', '/ai/orchestrations/definitions', body)
    row = data if isinstance(data, dict) else {}
    return json.dumps({'action': 'published',
                       'id': row.get('id'), 'version': row.get('version')},
                      ensure_ascii=False)

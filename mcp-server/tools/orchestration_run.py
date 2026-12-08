"""Tool: orchestration_run — 启动一次编排 run。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "orchestration_run"

from tools.registry import register_meta
register_meta(NAME, group='orchestration', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "用已发布的编排定义启动一次 run（definitionId 必填，版本取最新；input 为 run 输入）。"
        "创建后引擎立即推进一次，agent 节点会创建真实 AI 子会话（消耗额度），"
        "approval 节点会等待人工审批。启动前用 question 工具向用户确认。"
        "进度用 orchestration_run_get 查看。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "definitionId": {"type": "string", "description": "编排定义 id"},
            "input": {"type": "object", "description": "run 输入（可空）"},
        },
        "required": ["definitionId"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'orchestration_run')
    inp = input or {}
    did = (inp.get('definitionId') or inp.get('definition_id') or '').strip()
    if not did:
        raise ValueError('definitionId 必填（先用 orchestration_def_list）')
    body = {'definitionId': did, 'input': inp.get('input') or {}}
    data = forward_admin(ctx, 'POST', '/ai/orchestrations/runs', body)
    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'runId': row.get('id'), 'status': row.get('status'),
        'definitionId': did,
        'next': '用 orchestration_run_get(run_id) 查看进度',
    }, ensure_ascii=False)

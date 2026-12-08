"""Tool: orchestration_def_get — 读取编排定义详情（节点/边/策略）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "orchestration_def_get"

from tools.registry import register_meta
register_meta(NAME, group='orchestration', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "读取一个编排定义的详情：nodes（id/kind/name/prompt_template/agent/model/"
        "output_contract/retry/approval/timeout_sec/join_policy/condition 等）与 "
        "edges（source/target/kind/condition）。改写定义前先取现状，再 publish 新版本。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "编排定义 id"},
            "version": {"type": "integer", "description": "指定版本（默认最新）"},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    inp = input or {}
    did = (inp.get('id') or '').strip()
    if not did:
        raise ValueError('id 必填（先用 orchestration_def_list）')
    q = {'version': inp['version']} if inp.get('version') is not None else None
    data = forward_admin(ctx, 'GET', f'/ai/orchestrations/definitions/{did}',
                         query_params=q)
    return json.dumps(data if isinstance(data, dict) else {}, ensure_ascii=False)

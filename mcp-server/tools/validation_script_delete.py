"""Tool: validation_script_delete — 删除校验脚本。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "validation_script_delete"

from tools.registry import register_meta
register_meta(NAME, group='config', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "删除一个校验脚本。**不可逆**：所有绑定该脚本的数据页会被自动解绑"
        "（validation_script 置空），后续新增/修改记录不再校验。"
        "调用前先用 validation_script_list 确认，并用 question 工具向用户确认。"
        "需要 admin.validation_scripts 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "脚本 id"},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'validation_script_delete')
    sid = ((input or {}).get('id') or '').strip()
    if not sid:
        raise ValueError('id 必填（先用 validation_script_list 查脚本）')
    forward_admin(ctx, 'DELETE', f'/validationScripts/{sid}')
    return json.dumps({'deleted': True, 'id': sid,
                       'note': '引用该脚本的数据页已自动解绑'}, ensure_ascii=False)

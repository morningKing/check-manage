"""Tool: validation_script_test — 用样例记录试跑校验脚本。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "validation_script_test"

from tools.registry import register_meta
register_meta(NAME, group='config', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "用样例记录试跑一个校验脚本（沙箱真实执行 60s 上限），返回 "
        "success/errors/warnings/pendingRelations。建议每次保存脚本后都跑一次："
        "record 传样例数据（{fieldName: 值}），action 传 create/update，"
        "update 时用 oldData 传修改前记录。需要 admin.validation_scripts 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "脚本 id"},
            "record": {"type": "object", "description": "样例记录 {fieldName: 值}"},
            "action": {"type": "string", "enum": ["create", "update"],
                       "description": "模拟的动作（默认 create）"},
            "oldData": {"type": "object", "description": "修改前记录（action=update 时）"},
            "fields": {"type": "array", "items": {"type": "object"},
                       "description": "字段配置（可空）"},
            "collection": {"type": "string", "description": "集合标识（可空）"},
        },
        "required": ["id", "record"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'validation_script_test')
    inp = input or {}
    sid = (inp.get('id') or '').strip()
    if not sid:
        raise ValueError('id 必填（先用 validation_script_list 查脚本）')
    record = inp.get('record')
    if not isinstance(record, dict):
        raise ValueError('record 必填且必须是对象')
    body = {'record': record,
            'action': (inp.get('action') or 'create').strip(),
            'collection': (inp.get('collection') or 'test').strip()}
    if inp.get('oldData') is not None:
        body['oldData'] = inp['oldData']
    if inp.get('fields') is not None:
        body['fields'] = inp['fields']
    data = forward_admin(ctx, 'POST', f'/validationScripts/{sid}/test', body)
    return json.dumps(data if isinstance(data, dict) else {}, ensure_ascii=False)

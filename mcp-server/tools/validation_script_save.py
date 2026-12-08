"""Tool: validation_script_save — 新建或更新校验脚本（Python）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "validation_script_save"

from tools.registry import register_meta
register_meta(NAME, group='config', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "新建或更新校验脚本。不传 id = 新建（必填 name 与 script）；传 id = 局部更新。"
        "脚本是**受限 Python 沙箱**：可用 data（当前记录）、action、old_data、fields、"
        "collection 等预注入变量，以及 add_error(消息)、add_warning(消息)、"
        "query/query_one/find_by/get_relations/set_relations 等助手；"
        "禁止 open/exec/eval/import 与文件/网络操作。"
        "保存后建议用 validation_script_test 传样例记录验证，再绑定到数据页"
        "（data_page_update 的 validationScript 传脚本 id）。需要 admin.validation_scripts 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "脚本 id（传了就是更新）"},
            "name": {"type": "string", "description": "脚本名称"},
            "description": {"type": "string", "description": "脚本说明"},
            "script": {"type": "string", "description": "Python 脚本源码"},
        },
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'validation_script_save')
    inp = input or {}
    body = {}
    for k in ('name', 'description', 'script'):
        if inp.get(k) is not None:
            body[k] = str(inp[k])
    sid = (inp.get('id') or '').strip()
    if sid:
        if not body:
            raise ValueError('没有可更新的字段')
        data = forward_admin(ctx, 'PUT', f'/validationScripts/{sid}', body)
        action = 'updated'
    else:
        if not (body.get('name') or '').strip() or not (body.get('script') or '').strip():
            raise ValueError('新建校验脚本必填 name 与 script')
        data = forward_admin(ctx, 'POST', '/validationScripts', body)
        action = 'created'
    row = data if isinstance(data, dict) else {}
    return json.dumps({'action': action,
                       'script': {'id': row.get('id') or sid, 'name': row.get('name')}},
                      ensure_ascii=False)

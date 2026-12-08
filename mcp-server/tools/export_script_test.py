"""Tool: export_script_test — 用真实/样例数据试跑导出脚本并预览产物。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "export_script_test"

from tools.registry import register_meta
register_meta(NAME, group='exec', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "试跑导出脚本并返回产物预览（前 5000 字符）、文件名/内容类型/大小/记录数。"
        "优先传 collection（用该数据页真实数据）；菜单级脚本传 menuId。"
        "两者都不传时用 data/fields 样例数据（pageName 可给样例页名）。"
        "脚本报错会以 success=false + error 返回，按错误修脚本即可。"
        "需要 admin.export_scripts 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "脚本 id"},
            "collection": {"type": "string", "description": "用真实数据页数据试跑"},
            "menuId": {"type": "string", "description": "菜单级脚本用它指定菜单"},
            "branchId": {"type": "string", "description": "分支（默认 main）"},
            "data": {"type": "array", "items": {"type": "object"},
                     "description": "样例数据（无 collection 时）"},
            "fields": {"type": "array", "items": {"type": "object"},
                       "description": "样例字段配置"},
            "pageName": {"type": "string", "description": "样例页名（默认 测试）"},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'export_script_test')
    inp = input or {}
    sid = (inp.get('id') or '').strip()
    if not sid:
        raise ValueError('id 必填（先用 list_export_scripts 查脚本）')
    body = {}
    for k in ('collection', 'menuId', 'branchId', 'pageName'):
        if inp.get(k) is not None:
            body[k] = str(inp[k]).strip()
    if inp.get('data') is not None:
        body['data'] = inp['data']
    if inp.get('fields') is not None:
        body['fields'] = inp['fields']
    data = forward_admin(ctx, 'POST', f'/exportScripts/{sid}/test', body)
    return json.dumps(data if isinstance(data, dict) else {}, ensure_ascii=False)

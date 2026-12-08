"""Tool: validation_script_list — 列出校验脚本。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "validation_script_list"

from tools.registry import register_meta
register_meta(NAME, group='config', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出全部校验脚本（Python 沙箱执行，返回 id/名称/描述/脚本源码/更新时间）。"
        "校验脚本通过 page_configs.validationScript 绑定到数据页，在新增/修改记录时执行。"
        "编写或修改前先用它看现有脚本（尤其是 add_error/add_warning 的用法约定）。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_admin(ctx, 'GET', '/validationScripts')
    items = data if isinstance(data, list) else []
    scripts = [{
        'id': s.get('id'),
        'name': s.get('name'),
        'description': s.get('description') or '',
        'script': s.get('script') or '',
        'updatedAt': s.get('updatedAt'),
    } for s in items]
    return json.dumps({'total': len(scripts), 'scripts': scripts}, ensure_ascii=False)

"""Tool: menu_delete — 删除菜单（系统菜单不可删）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "menu_delete"

from tools.registry import register_meta
register_meta(NAME, group='config', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "删除一个菜单。**不可逆**：只删当前节点，不会级联删除子菜单——"
        "删除工作空间/项目前必须先删其下所有子菜单，否则子菜单会失去父级。"
        "系统菜单不可删除（403）。调用前先用 menu_list 确认，并用 question 工具向用户确认。"
        "需要 admin.menus 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "菜单 id（来自 menu_list）"},
        },
        "required": ["id"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'menu_delete')
    mid = ((input or {}).get('id') or '').strip()
    if not mid:
        raise ValueError('id 必填（先用 menu_list 查菜单）')
    forward_admin(ctx, 'DELETE', f'/menus/{mid}')
    return json.dumps({'deleted': True, 'id': mid,
                       'note': '未级联删除子菜单；如删除的是父级，请确认子菜单已处理'},
                      ensure_ascii=False)

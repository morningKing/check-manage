"""Tool: menu_list — 列出全部菜单（含数据菜单与项目/工作空间层级）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "menu_list"

from tools.registry import register_meta
register_meta(NAME, group='config', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "列出全部菜单（扁平数组，按 order 排序）：id/名称/图标/pageId/parentId/order/"
        "path/roles/menuType/projectId/绑定的导出脚本名。menuType 层级："
        "workspace（工作空间，一级）→ project（项目，二级）→ data（数据菜单，三级，"
        "必须挂 pageId）。新建/移动菜单前先用它拿父级 id 与现有结构。"
    ),
    inputSchema={"type": "object", "properties": {}, "additionalProperties": False},
)


def handle(_input: dict, ctx: ToolContext) -> str:
    data = forward_admin(ctx, 'GET', '/menus')
    items = data if isinstance(data, list) else []
    menus = [{
        'id': m.get('id'),
        'name': m.get('name'),
        'icon': m.get('icon'),
        'pageId': m.get('pageId'),
        'parentId': m.get('parentId'),
        'order': m.get('order'),
        'path': m.get('path'),
        'roles': m.get('roles'),
        'menuType': m.get('menuType'),
        'projectId': m.get('projectId'),
        'exportScriptName': m.get('exportScriptName'),
    } for m in items]
    return json.dumps({'total': len(menus), 'menus': menus}, ensure_ascii=False)

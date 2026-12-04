"""Tool: menu_save — 新建或更新菜单（工作空间/项目/数据菜单）。"""

import json
import uuid

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "menu_save"

from tools.registry import register_meta
register_meta(NAME, group='config', access='write')

_MENU_TYPES = ('workspace', 'project', 'data')
_MERGE_KEYS = ('name', 'icon', 'pageId', 'parentId', 'order', 'path',
               'roles', 'exportScriptId')

TOOL = types.Tool(
    name=NAME,
    description=(
        "新建或更新菜单。不传 id = 新建（必填 name 与 menuType）；传 id = 更新（只传要改的键，"
        "其余沿用现值）。层级规则：workspace 是一级（parentId 空）；project 的父级必须是 "
        "workspace；data 的父级必须是 project 且必须给 pageId（数据页）。"
        "数据菜单名称全局唯一。移动菜单时会做环检测。需要 admin.menus 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "菜单 id（传了就是更新）"},
            "name": {"type": "string", "description": "菜单名称"},
            "menuType": {"type": "string", "enum": list(_MENU_TYPES),
                         "description": "workspace / project / data"},
            "parentId": {"type": "string", "description": "父级菜单 id"},
            "pageId": {"type": "string", "description": "数据菜单关联的页面 id（page-xxx）"},
            "icon": {"type": "string", "description": "Element Plus 图标名"},
            "order": {"type": "integer", "description": "排序号"},
            "path": {"type": "string", "description": "路由路径"},
            "roles": {
                "type": "array", "items": {"type": "string"},
                "description": "可见角色列表（默认 admin/developer/guest）",
            },
            "exportScriptId": {"type": "string", "description": "绑定的导出脚本 id（可空）"},
        },
        "additionalProperties": False,
    },
)


def _norm_roles(v):
    if v is None:
        return None
    if isinstance(v, list) and all(isinstance(x, str) for x in v):
        return v
    raise ValueError('roles 必须是字符串数组')


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'menu_save')
    inp = input or {}
    mid = (inp.get('id') or '').strip()
    roles = _norm_roles(inp.get('roles'))

    if mid:
        current = forward_admin(ctx, 'GET', f'/menus/{mid}')
        cur = current if isinstance(current, dict) else {}
        body = {k: cur.get(k) for k in _MERGE_KEYS}
        for k in _MERGE_KEYS:
            if k in inp and inp[k] is not None:
                body[k] = inp[k]
        if roles is not None:
            body['roles'] = roles
        elif isinstance(cur.get('roles'), list):
            body['roles'] = cur['roles']
        menu_type = (inp.get('menuType') or cur.get('menuType') or 'data').strip()
        body['menuType'] = menu_type
        data = forward_admin(ctx, 'PUT', f'/menus/{mid}', body)
        action = 'updated'
    else:
        name = (inp.get('name') or '').strip()
        menu_type = (inp.get('menuType') or '').strip()
        if not name or not menu_type:
            raise ValueError('新建菜单必填 name 与 menuType')
        if menu_type not in _MENU_TYPES:
            raise ValueError(f'menuType 只支持 {"/".join(_MENU_TYPES)}')
        if menu_type == 'data' and not inp.get('pageId'):
            raise ValueError('data 菜单必须提供 pageId')
        mid = f'menu-{uuid.uuid4().hex[:8]}'
        body = {
            'id': mid,
            'name': name,
            'menuType': menu_type,
            'parentId': inp.get('parentId'),
            'pageId': inp.get('pageId'),
            'icon': inp.get('icon'),
            'order': int(inp.get('order') or 0),
            'path': inp.get('path'),
            'roles': roles or ['admin', 'developer', 'guest'],
            'exportScriptId': inp.get('exportScriptId'),
        }
        data = forward_admin(ctx, 'POST', '/menus', body)
        action = 'created'

    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': action,
        'menu': {'id': row.get('id') or mid, 'name': row.get('name'),
                 'menuType': row.get('menuType'), 'parentId': row.get('parentId'),
                 'pageId': row.get('pageId'), 'order': row.get('order')},
    }, ensure_ascii=False)

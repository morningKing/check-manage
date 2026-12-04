"""Tool: export_script_save — 新建或更新导出脚本（Python 沙箱）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "export_script_save"

from tools.registry import register_meta
register_meta(NAME, group='exec', access='write')

_FORMATS = ('json', 'csv', 'xml', 'txt', 'html')

TOOL = types.Tool(
    name=NAME,
    description=(
        "新建或更新导出脚本。不传 id = 新建（必填 name 与 script）；传 id = 局部更新。"
        "脚本是受限 Python 沙箱（与校验脚本同一 runner），产物由 outputFormat 决定："
        "json/csv/xml/txt/html。scope=page 时绑定数据页（boundCollection 必填）；"
        "scope=menu 时绑定菜单（boundMenuId 必填）。"
        "保存后建议用 export_script_test 用真实数据预览，确认无误再交付用户。"
        "现有 list_export_scripts / run_export_script 负责查找与执行。"
        "需要 admin.export_scripts 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "脚本 id（传了就是更新）"},
            "name": {"type": "string", "description": "脚本名称（全局唯一）"},
            "description": {"type": "string", "description": "脚本说明"},
            "language": {"type": "string", "description": "语言（默认 python）"},
            "script": {"type": "string", "description": "Python 脚本源码"},
            "outputFormat": {"type": "string", "enum": list(_FORMATS),
                             "description": "输出格式（默认 json）"},
            "scope": {"type": "string", "enum": ["page", "menu"],
                      "description": "绑定维度（默认 page）"},
            "boundCollection": {"type": "string", "description": "绑定的数据页集合（scope=page 必填）"},
            "boundMenuId": {"type": "string", "description": "绑定的菜单 id（scope=menu 必填）"},
        },
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'export_script_save')
    inp = input or {}
    body = {}
    for k in ('name', 'description', 'language', 'script', 'outputFormat',
              'scope', 'boundCollection', 'boundMenuId'):
        if inp.get(k) is not None:
            body[k] = str(inp[k]).strip()
    sid = (inp.get('id') or '').strip()
    if sid:
        if not body:
            raise ValueError('没有可更新的字段')
        if body.get('outputFormat') and body['outputFormat'] not in _FORMATS:
            raise ValueError(f'outputFormat 只支持 {"/".join(_FORMATS)}')
        if 'scope' in body:
            if body['scope'] == 'page' and not body.get('boundCollection'):
                raise ValueError('scope=page 时必须提供 boundCollection')
            if body['scope'] == 'menu' and not body.get('boundMenuId'):
                raise ValueError('scope=menu 时必须提供 boundMenuId')
        data = forward_admin(ctx, 'PUT', f'/exportScripts/{sid}', body)
        action = 'updated'
    else:
        if not (body.get('name') or '').strip() or not (body.get('script') or '').strip():
            raise ValueError('新建导出脚本必填 name 与 script')
        scope = body.get('scope') or 'page'
        body['scope'] = scope
        if scope == 'page' and not body.get('boundCollection'):
            raise ValueError('scope=page 时必须提供 boundCollection')
        if scope == 'menu' and not body.get('boundMenuId'):
            raise ValueError('scope=menu 时必须提供 boundMenuId')
        if body.get('outputFormat') and body['outputFormat'] not in _FORMATS:
            raise ValueError(f'outputFormat 只支持 {"/".join(_FORMATS)}')
        data = forward_admin(ctx, 'POST', '/exportScripts', body)
        action = 'created'
    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': action,
        'script': {'id': row.get('id') or sid, 'name': row.get('name'),
                   'scope': row.get('scope'),
                   'boundCollection': row.get('boundCollection'),
                   'boundMenuId': row.get('boundMenuId'),
                   'outputFormat': row.get('outputFormat')},
    }, ensure_ascii=False)

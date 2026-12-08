"""Tool: data_page_update — 修改数据页配置（字段/视图/行操作/校验脚本绑定）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "data_page_update"

from tools.registry import register_meta
register_meta(NAME, group='config', access='write')

_TEXT = ('name', 'description', 'validationScript')
_JSON_OBJ = ('viewConfig',)
_JSON_ARR = ('fields', 'rowActions')

TOOL = types.Tool(
    name=NAME,
    description=(
        "修改数据页配置（只传要改的键；其余保持不变）。支持 name/description/fields/"
        "viewConfig/rowActions/validationScript（校验脚本 id）。"
        "**fields 是整体替换**：必须基于 data_page_get 的现有字段数组增改，不能只传新增字段，"
        "否则旧字段会被清空。页面已有数据时只能新增字段，改/删已有字段会返回 409 "
        "FIELDS_LOCKED。rowActions 的 actionType 只支持 webhook/aiTask。"
        "需要 admin.page_configs 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "page": {"type": "string", "description": "集合标识或页面 id"},
            "name": {"type": "string", "description": "页面显示名"},
            "description": {"type": "string", "description": "页面描述"},
            "fields": {
                "type": "array", "items": {"type": "object"},
                "description": "完整字段数组（整体替换；先 data_page_get 再改）",
            },
            "viewConfig": {"type": "object", "description": "视图配置对象"},
            "rowActions": {
                "type": "array", "items": {"type": "object"},
                "description": "行操作数组（整体替换；元素含 id/label/actionType 等）",
            },
            "validationScript": {
                "type": "string",
                "description": "绑定的校验脚本 id（来自 validation_script_list；空串=解绑）",
            },
        },
        "required": ["page"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'data_page_update')
    inp = input or {}
    page = (inp.get('page') or '').strip()
    if not page:
        raise ValueError('page 必填（集合标识或页面 id）')
    body = {}
    for k in _TEXT:
        if k in inp and inp[k] is not None:
            body[k] = str(inp[k])
    for k in _JSON_OBJ:
        if k in inp and inp[k] is not None:
            if not isinstance(inp[k], dict):
                raise ValueError(f'{k} 必须是对象')
            body[k] = inp[k]
    for k in _JSON_ARR:
        if k in inp and inp[k] is not None:
            if not isinstance(inp[k], list):
                raise ValueError(f'{k} 必须是数组')
            body[k] = inp[k]
    if not body:
        raise ValueError('没有可更新的字段')
    pid = page if page.startswith('page-') else f'page-{page}'
    data = forward_admin(ctx, 'PUT', f'/pageConfigs/{pid}', body)
    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': 'updated',
        'page': pid,
        'name': row.get('name'),
        'fields': len(row.get('fields') or []),
        'rowActions': len(row.get('rowActions') or []),
    }, ensure_ascii=False)

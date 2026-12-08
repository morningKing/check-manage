"""Tool: data_page_get — 读取数据页完整配置（字段/视图/行操作/校验脚本绑定）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "data_page_get"

from tools.registry import register_meta
register_meta(NAME, group='config', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "读取数据页的完整配置：名称/描述/字段定义(fields)/视图配置(viewConfig)/"
        "行操作(rowActions)/绑定的校验脚本 id(validationScript)。"
        "修改页面前先用它拿现状——PUT 是整体替换，缺字段会被清空。"
        "page 参数可传集合标识（如 inspection-case）或 page- 前缀的页面 id。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "page": {"type": "string", "description": "集合标识或页面 id（page-xxx）"},
        },
        "required": ["page"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    page = ((input or {}).get('page') or '').strip()
    if not page:
        raise ValueError('page 必填（集合标识或页面 id）')
    pid = page if page.startswith('page-') else f'page-{page}'
    data = forward_admin(ctx, 'GET', f'/pageConfigs/{pid}')
    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'id': row.get('id'),
        'name': row.get('name'),
        'description': row.get('description') or '',
        'apiEndpoint': row.get('apiEndpoint'),
        'fields': row.get('fields') or [],
        'viewConfig': row.get('viewConfig') or {},
        'rowActions': row.get('rowActions') or [],
        'validationScript': row.get('validationScript'),
        'apiPublic': bool(row.get('apiPublic')),
        'apiWritable': bool(row.get('apiWritable')),
        'updatedAt': row.get('updatedAt'),
    }, ensure_ascii=False)

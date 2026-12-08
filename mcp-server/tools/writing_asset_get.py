"""Tool: writing_asset_get — 读取智能写作全局资产（规则/检查清单/词表/片段）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin

NAME = "writing_asset_get"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='read')

_ASSETS = ('vocabularies', 'checklists', 'rules', 'snippets')

TOOL = types.Tool(
    name=NAME,
    description=(
        "读取智能写作的全局资产：rules=检查规则（{rules:[...]}，含 map/pattern/whitelist/"
        "presence/ai 五类）、checklists=检查要点（{content} 文本）、vocabularies=词表"
        "（{content} 文本）、snippets=文本片段模板（{snippets:[...]}）。"
        "修改前先读取现状（writing_asset_set 是整体替换）。需要 admin.suggest_editor 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "asset": {"type": "string", "enum": list(_ASSETS),
                      "description": "资产类型"},
        },
        "required": ["asset"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    asset = ((input or {}).get('asset') or '').strip()
    if asset not in _ASSETS:
        raise ValueError(f'asset 只支持 {"/".join(_ASSETS)}')
    data = forward_admin(ctx, 'GET', f'/suggest-editor/{asset}/global')
    return json.dumps(data if isinstance(data, dict) else {}, ensure_ascii=False)

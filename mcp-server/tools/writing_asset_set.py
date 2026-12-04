"""Tool: writing_asset_set — 整体替换智能写作全局资产。"""

import json

import mcp.types as types

from context import ToolContext
from tools._admin_api import forward_admin
from tools._data_api import ensure_writable

NAME = "writing_asset_set"

from tools.registry import register_meta
register_meta(NAME, group='ops', access='write')

_ASSETS = ('vocabularies', 'checklists', 'rules', 'snippets')

TOOL = types.Tool(
    name=NAME,
    description=(
        "整体替换智能写作的全局资产。**替换而非合并**：必须先用 writing_asset_get 取现状，"
        "在现有内容上增改后整体提交，否则会清空其它条目。"
        "vocabularies/checklists 传 content（文本）；rules 传 rules 数组（元素含 id/name/"
        "enabled/severity 与 maps/patterns/whitelists/presence/aiPrompt 之一）；"
        "snippets 传 snippets 数组（id/name/description/keywords/contentHtml）。"
        "提交前用 question 工具向用户确认。需要 admin.suggest_editor 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "asset": {"type": "string", "enum": list(_ASSETS),
                      "description": "资产类型"},
            "content": {"type": "string",
                        "description": "vocabularies/checklists 的完整文本"},
            "rules": {"type": "array", "items": {"type": "object"},
                      "description": "rules 的完整数组"},
            "snippets": {"type": "array", "items": {"type": "object"},
                         "description": "snippets 的完整数组"},
        },
        "required": ["asset"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'writing_asset_set')
    inp = input or {}
    asset = (inp.get('asset') or '').strip()
    if asset not in _ASSETS:
        raise ValueError(f'asset 只支持 {"/".join(_ASSETS)}')
    if asset in ('vocabularies', 'checklists'):
        content = inp.get('content')
        if not isinstance(content, str):
            raise ValueError('该资产需要 content（字符串）')
        body = {'content': content}
    elif asset == 'rules':
        rules = inp.get('rules')
        if not isinstance(rules, list):
            raise ValueError('rules 需要 rules 数组')
        body = {'rules': rules}
    else:
        snippets = inp.get('snippets')
        if not isinstance(snippets, list):
            raise ValueError('snippets 需要 snippets 数组')
        body = {'snippets': snippets}
    data = forward_admin(ctx, 'PUT', f'/suggest-editor/{asset}/global', body)
    row = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': 'replaced', 'asset': asset,
        'ok': row.get('ok', True),
        'count': row.get('count', row.get('total')),
    }, ensure_ascii=False)

"""Tool: batch_append — 向已有批任务追加文件（追加子会话）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route, stage_files
from tools._data_api import ensure_writable

NAME = "batch_append"

from tools.registry import register_meta
register_meta(NAME, group='batch', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "向已有批任务追加文件（每个文件新增一个子会话，沿用批任务的 prompt）。"
        "files 是本次会话工作区里的相对路径（uploads/ 或 outputs/ 下），"
        "工具会自动暂存到批任务区。批任务已达子会话上限时路由会返回错误。"
        "仅非只读身份可用。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "batch_id": {"type": "string", "description": "批任务 id"},
            "files": {
                "type": "array", "items": {"type": "string"},
                "description": "会话工作区相对路径列表（uploads/…、outputs/…）",
            },
        },
        "required": ["batch_id", "files"],
        "additionalProperties": False,
    },
)


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'batch_append')
    inp = input or {}
    bid = (inp.get('batch_id') or '').strip()
    if not bid:
        raise ValueError('batch_id 必填')
    raw = inp.get('files')
    if not isinstance(raw, list) or not raw:
        raise ValueError('files 必填：至少一个会话工作区相对路径')
    paths = []
    for item in raw:
        if isinstance(item, str) and item.strip():
            paths.append(item.strip())
        elif isinstance(item, dict) and item.get('path'):
            paths.append(str(item['path']).strip())
        else:
            raise ValueError('files 的每一项必须是路径字符串')
    staged = stage_files(ctx, paths)
    data = forward_route(ctx, 'POST', f'/ai/chat/batches/{bid}/append',
                         {'files': staged})
    return json.dumps({
        'action': 'appended',
        'batchId': bid,
        'appended': len(staged),
        'files': [f.get('name') for f in staged],
        'result': data if isinstance(data, dict) else {},
    }, ensure_ascii=False)

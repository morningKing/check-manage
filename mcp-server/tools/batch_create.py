"""Tool: batch_create — 把会话里的文件批量交给 AI 处理（批任务）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route, stage_files
from tools._data_api import ensure_writable

NAME = "batch_create"

from tools.registry import register_meta
register_meta(NAME, group='batch', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "创建批任务：每个文件开一个子会话，用同一段 prompt 并行处理（AI 批处理）。"
        "files 是**本次会话工作区**里的相对路径（uploads/xxx、outputs/xxx；先用 "
        "read_upload 不带参数列出用户上传的文件）。工具会自动把它们暂存到批任务区。"
        "prompt 是每个子会话统一执行的指令，务必写清楚要产出什么、格式要求。"
        "创建前用 question 工具向用户确认文件数量与 prompt；创建后用 batch_get 看进度。"
        "可选 model（如 provider/model）、agent、template_id（批量复用提示词模板）、"
        "max_concurrency（并发上限）、models（多模型轮询分配，≥2 生效）。"
        "这是一个会产生真实 AI 执行成本的长任务，仅非只读身份可用。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "name": {"type": "string", "description": "批任务名称"},
            "prompt": {"type": "string", "description": "每个子会话统一执行的提示词"},
            "files": {
                "type": "array",
                "items": {"type": "string"},
                "description": "会话工作区相对路径列表，如 ['uploads/a.pdf','outputs/b.md']",
            },
            "agent": {"type": "string", "description": "指定 OpenCode agent（可空）"},
            "model": {"type": "string", "description": "模型（provider/model，可空=默认）"},
            "models": {
                "type": "array", "items": {"type": "string"},
                "description": "多模型列表：≥2 时子会话按序轮询分配（与 model 二选一）",
            },
            "template_id": {"type": "string", "description": "提示词模板 id（可空）"},
            "max_concurrency": {"type": "integer", "description": "本批并发上限（可空=不限）"},
            "action_checks": {
                "type": "array", "items": {"type": "object"},
                "description": "动作门禁期望（可空；通常由模板携带）",
            },
            "gate_policy_id": {"type": "string", "description": "门禁策略 id（可空）"},
            "gate_retry": {"type": "boolean", "description": "门禁失败时是否自动重试"},
        },
        "required": ["name", "prompt", "files"],
        "additionalProperties": False,
    },
)


def _norm_files(inp: dict) -> list:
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
    return paths


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, 'batch_create')
    inp = input or {}
    name = (inp.get('name') or '').strip()
    prompt = (inp.get('prompt') or '').strip()
    if not name or not prompt:
        raise ValueError('name 与 prompt 必填')
    staged = stage_files(ctx, _norm_files(inp))

    body = {'name': name, 'prompt': prompt, 'files': staged,
            'action_checks': inp.get('action_checks') or None}
    for key in ('agent', 'model', 'template_id', 'gate_policy_id'):
        if inp.get(key):
            body[key] = str(inp[key]).strip()
    if inp.get('max_concurrency') is not None:
        try:
            body['max_concurrency'] = int(inp['max_concurrency'])
        except (TypeError, ValueError):
            raise ValueError('max_concurrency 必须是整数')
    if inp.get('gate_retry') is not None:
        body['gate_retry'] = bool(inp['gate_retry'])
    if inp.get('models'):
        if not isinstance(inp['models'], list):
            raise ValueError('models 必须是数组')
        body['models'] = [str(m).strip() for m in inp['models'] if str(m).strip()]

    data = forward_route(ctx, 'POST', '/ai/chat/batches', body)
    batch = (data or {}).get('batch') or {}
    return json.dumps({
        'action': 'created',
        'batchId': batch.get('id') or (data or {}).get('batchId'),
        'status': batch.get('status'),
        'total': batch.get('total') if batch else len(staged),
        'stagedFiles': [f.get('name') for f in staged],
        'next': '用 batch_get(batch_id) 查看子任务进度',
    }, ensure_ascii=False)

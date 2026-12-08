"""Tool: scan_task_save — 新建或更新 AI 定时任务（需 admin.ai_scan）。"""

import json

import mcp.types as types

from context import ToolContext
from tools._automation_api import forward_route

NAME = "scan_task_save"

from tools.registry import register_meta
register_meta(NAME, group='automation', access='write')

_CREATE_REQUIRED = ('name', 'collection', 'statusField', 'promptTemplate')
_TEXT_FIELDS = ('name', 'collection', 'statusField', 'promptTemplate', 'branchId',
                'pendingValue', 'runningValue', 'doneValue', 'failedValue', 'agent',
                'outputFileField')
_JSON_FIELDS = ('extraFilter', 'contextFields')

TOOL = types.Tool(
    name=NAME,
    description=(
        "新建或更新 AI 定时任务。定时任务会按 scheduleIntervalMinutes 周期扫描指定"
        "数据页：取状态字段等于 pendingValue 的记录 → 把记录内容与 promptTemplate "
        "交给 AI 逐条处理 → 按 fieldMapping 回写结果 → 状态改为 doneValue/failedValue。"
        "不传 id = 新建（必填 name/collection/statusField/promptTemplate）；传 id = 局部更新。"
        "collection 用 list_collections 查（集合标识）；statusField 必须是该集合已有字段，"
        "pendingValue 是触发扫描的字段值。scheduleIntervalMinutes 默认 15，"
        "maxRecordsPerScan 默认 20。需要 admin.ai_scan 权限。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "id": {"type": "string", "description": "任务 id（传了就是更新）"},
            "name": {"type": "string", "description": "任务名称"},
            "collection": {"type": "string", "description": "数据页集合标识"},
            "statusField": {"type": "string", "description": "状态字段（fieldName）"},
            "pendingValue": {"type": "string", "description": "待处理状态值（扫描触发条件，默认空）"},
            "runningValue": {"type": "string", "description": "处理中状态值（默认 处理中）"},
            "doneValue": {"type": "string", "description": "完成状态值（默认 已处理）"},
            "failedValue": {"type": "string", "description": "失败状态值（默认 处理失败）"},
            "promptTemplate": {"type": "string", "description": "给 AI 的提示词模板（必填，新建时）"},
            "branchId": {"type": "string", "description": "分支（默认 main）"},
            "scheduleIntervalMinutes": {"type": "integer", "description": "扫描间隔分钟（默认 15）"},
            "maxRecordsPerScan": {"type": "integer", "description": "单次最多处理记录数（默认 20）"},
            "agent": {"type": "string", "description": "指定 OpenCode agent（可空）"},
            "outputFileField": {"type": "string", "description": "AI 产出文件回写的文件字段（可空）"},
            "fieldMapping": {
                "type": "array",
                "description": "结果回写映射 [{jsonKey, column}]：AI 输出 JSON 的键 → 数据页字段",
                "items": {"type": "object"},
            },
            "extraFilter": {"type": "object", "description": "额外的记录过滤条件（可空）"},
            "contextFields": {"type": "object", "description": "随记录注入上下文的字段（可空）"},
        },
        "additionalProperties": False,
    },
)


def _build_body(inp: dict) -> dict:
    body = {}
    for k in _TEXT_FIELDS:
        if inp.get(k) is not None:
            body[k] = str(inp[k]).strip()
    if inp.get('enabled') is not None:
        body['enabled'] = bool(inp['enabled'])
    for k in ('scheduleIntervalMinutes', 'maxRecordsPerScan'):
        if inp.get(k) is not None:
            try:
                body[k] = int(inp[k])
            except (TypeError, ValueError):
                raise ValueError(f'{k} 必须是整数')
    for k in _JSON_FIELDS:
        if inp.get(k) is not None:
            if not isinstance(inp[k], dict):
                raise ValueError(f'{k} 必须是对象')
            body[k] = inp[k]
    if inp.get('fieldMapping') is not None:
        if not isinstance(inp['fieldMapping'], list):
            raise ValueError('fieldMapping 必须是数组')
        body['fieldMapping'] = inp['fieldMapping']
    return body


def handle(input: dict, ctx: ToolContext) -> str:
    inp = input or {}
    tid = (inp.get('id') or '').strip()
    body = _build_body(inp)
    if tid:
        if not body:
            raise ValueError('没有可更新的字段')
        data = forward_route(ctx, 'PUT', f'/ai-scan-tasks/{tid}', body)
        action = 'updated'
    else:
        missing = [k for k in _CREATE_REQUIRED
                   if not (body.get(k) or '').strip()]
        if missing:
            raise ValueError(f'新建定时任务缺少必填项: {", ".join(missing)}')
        data = forward_route(ctx, 'POST', '/ai-scan-tasks', body)
        action = 'created'
    task = data if isinstance(data, dict) else {}
    return json.dumps({
        'action': action,
        'task': {k: task.get(k) for k in
                 ('id', 'name', 'enabled', 'collection', 'statusField',
                  'scheduleIntervalMinutes', 'maxRecordsPerScan')},
    }, ensure_ascii=False)

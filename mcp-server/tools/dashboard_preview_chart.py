"""Tool: dashboard_preview_chart — 按拟定的图表配置跑一次聚合预览。"""

import json

import mcp.types as types

from context import ToolContext
from tools._dashboard_api import (
    GROUP_TYPES, METRIC_TYPES, DashboardApiError, execute,
)

NAME = "dashboard_preview_chart"

from tools.registry import register_meta
register_meta(NAME, group='dashboard', access='read')

TOOL = types.Tool(
    name=NAME,
    description=(
        "按拟定的图表配置执行一次聚合（只读，不创建图表），返回真实数据用于"
        "确认图表是否合理。保存图表前必须先调用它预览。"
        "参数：collection（集合标识，来自 list_collections）；metrics（必填，"
        "[{type,field?,name?}]，type 见下）；groupBy（可选 {field,type,interval?,ranges?}）；"
        "breakdownBy（可选，3D 柱状图需要）；filter（可选）；sort（value_desc 等）；limit。"
        "metrics type: count/sum/avg/min/max/uniqueCount/arrayLength*/relationCount*；"
        "groupBy type: terms/dateHistogram/histogram/range/exists。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "collection": {"type": "string", "description": "集合标识（不含 page- 前缀）"},
            "metrics": {
                "type": "array",
                "items": {"type": "object"},
                "description": "[{type:'count'} 或 {type:'avg',field:'amount',name:'平均金额'}]",
            },
            "groupBy": {"type": "object", "description": "{field,type,interval?,ranges?}"},
            "breakdownBy": {"type": "object", "description": "交叉维度（仅 bar3D 必需）"},
            "filter": {"type": "object", "description": "等值过滤 {field: value}"},
            "sort": {"type": "string", "description": "value_desc/value_asc/key_desc/key_asc"},
            "limit": {"type": "integer", "description": "分组上限，默认 20，最大 200"},
        },
        "required": ["collection", "metrics"],
        "additionalProperties": False,
    },
)


def _validate_metrics(metrics) -> list:
    if not isinstance(metrics, list) or not metrics:
        raise DashboardApiError(400, 'metrics 不能为空，至少一个指标')
    out = []
    for m in metrics:
        if not isinstance(m, dict):
            raise DashboardApiError(400, 'metrics 每一项必须是对象')
        mtype = (m.get('type') or '').strip()
        if mtype not in METRIC_TYPES:
            raise DashboardApiError(400, f'不支持的指标类型: {mtype}')
        if mtype != 'count' and not (m.get('field') or '').strip():
            raise DashboardApiError(400, f'指标 {mtype} 需要 field')
        item = {'type': mtype}
        if m.get('field'):
            item['field'] = str(m['field'])
        if m.get('name'):
            item['name'] = str(m['name'])
        out.append(item)
    return out


def _validate_group(group, label: str) -> dict | None:
    if group is None:
        return None
    if not isinstance(group, dict) or not (group.get('field') or '').strip():
        raise DashboardApiError(400, f'{label} 需要 field')
    gtype = (group.get('type') or 'terms').strip()
    if gtype not in GROUP_TYPES:
        raise DashboardApiError(400, f'{label} 不支持的分组类型: {gtype}')
    out = {'field': str(group['field']), 'type': gtype}
    if gtype == 'dateHistogram':
        interval = (group.get('interval') or 'day')
        if interval not in ('day', 'week', 'month', 'year'):
            raise DashboardApiError(400, f'{label}.interval 仅支持 day/week/month/year')
        out['interval'] = interval
    if gtype == 'histogram':
        try:
            interval = float(group.get('interval') or 0)
        except (TypeError, ValueError):
            interval = 0
        if interval <= 0:
            raise DashboardApiError(400, f'{label}.interval 必须是正数')
        out['interval'] = interval
    if gtype == 'range':
        ranges = group.get('ranges')
        if not isinstance(ranges, list) or not ranges:
            raise DashboardApiError(400, f'{label}.ranges 不能为空')
        out['ranges'] = ranges
    return out


def handle(input: dict, ctx: ToolContext) -> str:
    inp = input or {}
    collection = (inp.get('collection') or '').strip()
    if not collection:
        raise DashboardApiError(400, 'collection 必填')
    body = {
        'collection': collection,
        'metrics': _validate_metrics(inp.get('metrics')),
        'groupBy': _validate_group(inp.get('groupBy'), 'groupBy'),
        'breakdownBy': _validate_group(inp.get('breakdownBy'), 'breakdownBy'),
        'filter': inp.get('filter') if isinstance(inp.get('filter'), dict) else None,
        'sort': inp.get('sort') or 'value_desc',
        'limit': max(1, min(int(inp.get('limit') or 20), 200)),
    }
    body = {k: v for k, v in body.items() if v is not None}
    result = execute(ctx, 'POST', '/dashboards/aggregate', body)
    return json.dumps({'collection': collection, 'result': result},
                      ensure_ascii=False, default=str)

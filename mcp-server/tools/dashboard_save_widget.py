"""Tool: dashboard_save_widget — 向仪表盘追加一个图表（必要时新建仪表盘）。"""

import json
import re
import uuid

import mcp.types as types

from context import ToolContext
from tools._dashboard_api import DASHBOARD_WIDGET_TYPES, DashboardApiError, execute
from tools._data_api import ensure_writable
from tools.dashboard_preview_chart import _validate_group, _validate_metrics

NAME = "dashboard_save_widget"

from tools.registry import register_meta
register_meta(NAME, group='dashboard', access='write')

TOOL = types.Tool(
    name=NAME,
    description=(
        "把图表保存到仪表盘（写入前端「仪表盘」页面）。必须先 dashboard_preview_chart "
        "预览、并用 question 工具向用户确认后再调用。"
        "参数二选一：dashboard_id（追加到现有仪表盘）或 dashboard_name（新建仪表盘）；"
        "widget={type,title,w?,h?,config:{collection,metrics,groupBy?,breakdownBy?,filter?,"
        "sort?,limit?,gaugeTarget?,funnelShowRate?}}。"
        "type: metric/bar/line/pie/area/dataTable/ring/gauge/radar/funnel/bar3D；"
        "pie/ring/funnel 与 bar/line/area 需要 groupBy，bar3D 需要 groupBy+breakdownBy。"
    ),
    inputSchema={
        "type": "object",
        "properties": {
            "dashboard_id": {"type": "string", "description": "追加到现有仪表盘（来自 dashboard_list）"},
            "dashboard_name": {"type": "string", "description": "新建仪表盘名称（无 dashboard_id 时必填）"},
            "description": {"type": "string", "description": "新建仪表盘的描述"},
            "is_global": {"type": "boolean", "description": "新建仪表盘是否全局可见"},
            "widget": {
                "type": "object",
                "description": "{type,title,w,h,config}",
            },
        },
        "required": ["widget"],
        "additionalProperties": False,
    },
)

_WIDGET_ID_RE = re.compile(r'^w-[A-Za-z0-9_-]{2,60}$')
_SORT_VALUES = ('value_desc', 'value_asc', 'key_desc', 'key_asc')
_GROUP_REQUIRED = {'pie', 'ring', 'funnel', 'bar', 'line', 'area'}


def _clamp_int(v, default, lo, hi):
    try:
        n = int(v)
    except (TypeError, ValueError):
        n = default
    return max(lo, min(n, hi))


def _normalize_widget(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise DashboardApiError(400, 'widget 必须是对象')
    wtype = (raw.get('type') or '').strip()
    if wtype not in DASHBOARD_WIDGET_TYPES:
        raise DashboardApiError(
            400, f'不支持的图表类型: {wtype}；可选 {"/".join(DASHBOARD_WIDGET_TYPES)}')

    config = raw.get('config')
    if not isinstance(config, dict):
        raise DashboardApiError(400, 'widget.config 必须是对象')
    collection = (config.get('collection') or '').strip()
    if not collection:
        raise DashboardApiError(400, 'widget.config.collection 必填')

    metrics = _validate_metrics(config.get('metrics'))
    group_by = _validate_group(config.get('groupBy'), 'config.groupBy')
    breakdown = _validate_group(config.get('breakdownBy'), 'config.breakdownBy')

    if wtype in _GROUP_REQUIRED and not group_by:
        raise DashboardApiError(400, f'{wtype} 图表必须配置 groupBy')
    if wtype == 'bar3D' and not (group_by and breakdown):
        raise DashboardApiError(400, 'bar3D 图表必须同时配置 groupBy 与 breakdownBy')
    if wtype == 'gauge' and len(metrics) != 1:
        raise DashboardApiError(400, 'gauge 图表只支持一个指标')

    norm_config = {
        'collection': collection,
        'metrics': metrics,
        'sort': config.get('sort') if config.get('sort') in _SORT_VALUES else 'value_desc',
        'limit': _clamp_int(config.get('limit'), 20, 1, 200),
    }
    if group_by:
        norm_config['groupBy'] = group_by
    if breakdown:
        norm_config['breakdownBy'] = breakdown
    if isinstance(config.get('filter'), dict) and config['filter']:
        norm_config['filter'] = config['filter']
    if wtype == 'gauge' and config.get('gaugeTarget') is not None:
        norm_config['gaugeTarget'] = config['gaugeTarget']
    if wtype == 'funnel':
        norm_config['funnelShowRate'] = bool(config.get('funnelShowRate', True))

    title = (raw.get('title') or '').strip() or f'{collection} · {wtype}'
    widget_id = (raw.get('id') or '').strip()
    if not _WIDGET_ID_RE.match(widget_id):
        widget_id = 'w-' + uuid.uuid4().hex[:8]

    return {
        'id': widget_id,
        'type': wtype,
        'title': title[:100],
        'x': 0,
        'y': 0,
        'w': _clamp_int(raw.get('w'), 6, 2, 12),
        'h': _clamp_int(raw.get('h'), 2, 1, 6),
        'config': norm_config,
    }


def handle(input: dict, ctx: ToolContext) -> str:
    ensure_writable(ctx, NAME)
    inp = input or {}
    widget = _normalize_widget(inp.get('widget') or {})
    dashboard_id = (inp.get('dashboard_id') or '').strip()
    dashboard_name = (inp.get('dashboard_name') or '').strip()

    if dashboard_id:
        dash = execute(ctx, 'GET', f'/dashboards/{dashboard_id}')
        layout = list((dash or {}).get('layout') or [])
        replaced = False
        for i, item in enumerate(layout):
            if item.get('id') == widget['id']:
                layout[i] = widget
                replaced = True
                break
        if not replaced:
            layout.append(widget)
        execute(ctx, 'PUT', f'/dashboards/{dashboard_id}', {'layout': layout})
        return json.dumps({
            'action': 'updated' if replaced else 'created',
            'dashboardId': dashboard_id,
            'dashboardName': (dash or {}).get('name') or '',
            'widgetId': widget['id'],
            'widgetTitle': widget['title'],
            'widgetCount': len(layout),
            'message': f'图表「{widget["title"]}」已保存到仪表盘「{(dash or {}).get("name") or dashboard_id}」，刷新仪表盘页面即可看到。',
        }, ensure_ascii=False)

    if dashboard_name:
        created = execute(ctx, 'POST', '/dashboards', {
            'name': dashboard_name,
            'description': (inp.get('description') or '').strip(),
            'isGlobal': bool(inp.get('is_global')),
            'layout': [widget],
        })
        return json.dumps({
            'action': 'dashboard_created',
            'dashboardId': (created or {}).get('id'),
            'dashboardName': dashboard_name,
            'widgetId': widget['id'],
            'widgetTitle': widget['title'],
            'widgetCount': 1,
            'message': f'已新建仪表盘「{dashboard_name}」并添加图表「{widget["title"]}」。',
        }, ensure_ascii=False)

    raise DashboardApiError(400, 'dashboard_id 与 dashboard_name 至少提供一个')

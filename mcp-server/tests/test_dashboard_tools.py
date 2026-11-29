"""dashboard_* MCP 工具：参数装配 / 校验 / 权限 / 保存流程（mock 转发）。"""
import json
from unittest.mock import patch

import pytest

from context import ToolContext

ADMIN = ToolContext(session_id='s1', user_id='u1', role='admin')
GUEST = ToolContext(session_id='s1', user_id='u1', role='guest')


def test_dashboard_list_summarizes():
    from tools.dashboard_list import handle
    payload = [
        {'id': 'd1', 'name': '巡检盘', 'description': 'desc',
         'isGlobal': True, 'layout': [{}, {}], 'updatedAt': '2026-11-01'},
    ]
    with patch('tools.dashboard_list.execute', return_value=payload) as ex:
        out = json.loads(handle({}, ADMIN))
    ex.assert_called_once_with(ADMIN, 'GET', '/dashboards')
    assert out['total'] == 1
    assert out['dashboards'][0]['widgetCount'] == 2


def test_dashboard_get_builds_path_and_rejects_empty():
    from tools.dashboard_get import handle
    from tools._dashboard_api import DashboardApiError
    with patch('tools.dashboard_get.execute', return_value={'id': 'd1', 'layout': []}) as ex:
        json.loads(handle({'dashboard_id': 'd1'}, ADMIN))
    ex.assert_called_once_with(ADMIN, 'GET', '/dashboards/d1')
    with pytest.raises(DashboardApiError):
        handle({'dashboard_id': ''}, ADMIN)


def test_preview_normalizes_and_validates():
    from tools.dashboard_preview_chart import handle
    from tools._dashboard_api import DashboardApiError
    with patch('tools.dashboard_preview_chart.execute',
               return_value={'type': 'single', 'value': 3}) as ex:
        out = json.loads(handle({
            'collection': 'inspection-case',
            'metrics': [{'type': 'count', 'name': '总数'}],
            'groupBy': {'field': 'status', 'type': 'terms'},
            'limit': 999,
        }, ADMIN))
    body = ex.call_args.args[3]
    assert body['limit'] == 200
    assert body['metrics'][0]['type'] == 'count'
    assert out['result']['value'] == 3

    with pytest.raises(DashboardApiError):
        handle({'collection': 'x', 'metrics': [{'type': 'bogus'}]}, ADMIN)
    with pytest.raises(DashboardApiError):
        handle({'collection': 'x', 'metrics': [{'type': 'avg'}]}, ADMIN)  # 缺 field
    with pytest.raises(DashboardApiError):
        handle({'collection': 'x', 'metrics': [{'type': 'count'}],
                'groupBy': {'field': 'd', 'type': 'dateHistogram', 'interval': 'hour'}},
               ADMIN)


def _widget(**over):
    w = {
        'type': 'bar',
        'title': '按状态统计',
        'w': 6, 'h': 2,
        'config': {
            'collection': 'inspection-case',
            'metrics': [{'type': 'count'}],
            'groupBy': {'field': 'status', 'type': 'terms'},
            'limit': 20,
        },
    }
    w.update(over)
    return w


def test_save_to_existing_dashboard_appends():
    from tools.dashboard_save_widget import handle
    dash = {'id': 'd1', 'name': '巡检盘', 'layout': [{'id': 'w-old'}]}
    with patch('tools.dashboard_save_widget.execute',
               side_effect=[dash, {'ok': True}]) as ex:
        out = json.loads(handle({'dashboard_id': 'd1', 'widget': _widget()}, ADMIN))
    assert ex.call_args_list[0].args[:3] == (ADMIN, 'GET', '/dashboards/d1')
    put = ex.call_args_list[1].args
    assert put[1] == 'PUT' and put[2] == '/dashboards/d1'
    assert [w['id'] for w in put[3]['layout']][0] == 'w-old'
    assert len(put[3]['layout']) == 2
    assert out['action'] == 'created' and out['dashboardName'] == '巡检盘'
    assert out['widgetId'].startswith('w-')


def test_save_new_dashboard():
    from tools.dashboard_save_widget import handle
    with patch('tools.dashboard_save_widget.execute',
               return_value={'id': 'd-new', 'name': '新盘'}) as ex:
        out = json.loads(handle({
            'dashboard_name': '新盘', 'description': 'd', 'is_global': True,
            'widget': _widget(),
        }, ADMIN))
    assert ex.call_args.args[1] == 'POST'
    assert ex.call_args.args[2] == '/dashboards'
    body = ex.call_args.args[3]
    assert body['name'] == '新盘' and body['isGlobal'] is True
    assert len(body['layout']) == 1
    assert out['action'] == 'dashboard_created' and out['dashboardId'] == 'd-new'


def test_save_validation_and_permission():
    from tools.dashboard_save_widget import handle
    from tools._dashboard_api import DashboardApiError
    with pytest.raises(PermissionError):
        handle({'dashboard_name': 'x', 'widget': _widget()}, GUEST)
    with pytest.raises(DashboardApiError):
        handle({'dashboard_id': 'd1', 'widget': _widget(type:='bogus')}, ADMIN) \
            if False else handle({'dashboard_id': 'd1', 'widget': _widget(type='bogus')}, ADMIN)
    # bar 必须有 groupBy
    bad = _widget()
    bad['config'].pop('groupBy')
    with pytest.raises(DashboardApiError):
        handle({'dashboard_id': 'd1', 'widget': bad}, ADMIN)
    # bar3D 必须有 breakdownBy
    with pytest.raises(DashboardApiError):
        handle({'dashboard_id': 'd1', 'widget': _widget(type='bar3D')}, ADMIN)
    # 缺目标
    with pytest.raises(DashboardApiError):
        handle({'widget': _widget()}, ADMIN)

"""AI 任务指标聚合（仪表盘内置区）测试。

两层：build_payload/_clamp_days 等纯函数直接测；HTTP 端点用 fake cursor
按 SQL 关键字路由结果（不碰真库），验证权限、窗口钳制、空数据与响应契约。
"""

import os
import sys
from contextlib import contextmanager
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from routes.ai_task_metrics import (  # noqa: E402
    DEFAULT_DAYS, STATUS_LABELS, _clamp_days, _failure_label, _success_rate,
    build_payload,
)


# ---------------------------------------------------------------------------
# 纯函数
# ---------------------------------------------------------------------------

class TestPureHelpers:
    def test_clamp_days(self):
        assert _clamp_days(None) == DEFAULT_DAYS
        assert _clamp_days('') == DEFAULT_DAYS
        assert _clamp_days('abc') == DEFAULT_DAYS
        assert _clamp_days(999) == DEFAULT_DAYS
        assert _clamp_days(0) == DEFAULT_DAYS
        for d in (7, 30, 90):
            assert _clamp_days(d) == d

    def test_success_rate(self):
        assert _success_rate(3, 1) == 0.75
        assert _success_rate(0, 0) == 0.0
        assert _success_rate(1, 0) == 1.0

    def test_failure_label(self):
        assert _failure_label('CHILD_FAILED') == '子任务失败'
        assert _failure_label('ORPHANED') == '执行丢失'
        assert _failure_label('SOME_NEW_CODE') == 'SOME_NEW_CODE'
        assert _failure_label(None) == '未知'
        assert _failure_label('') == '未知'

    def test_build_payload_shapes_and_buckets(self):
        kpi = (10, 2, 6, 1, 1, 1, 1, 0, 0)
        trend = [('11-01', 3, 2, 1), ('11-02', 1, 0, 0)]
        overall = (1000, 800, 1500)
        daily = [('11-01', 1000, 800, 1500)]
        tokens = [('11-01', 100, 50, 0.01), ('11-02', 20, 5, 0.005)]
        models = [('prov/modelA', 3, 2), ('other/modelA', 1, 0),
                  ('prov/modelB', 2, 1)]
        tools = [('bash', 5, 1), ('read', 3, 0)]
        failures = [('CHILD_FAILED', 3), ('WEIRD', 1)]

        p = build_payload(30, [kpi], trend, overall, daily, tokens, models,
                          tools, failures)

        assert p['days'] == 30
        assert p['kpis']['total'] == 10
        assert p['kpis']['today'] == 2
        # 失败 = failed + cancelled + needs_review = 3；成功率 = 6 / 9
        assert p['kpis']['failed'] == 3
        assert p['kpis']['successRate'] == round(6 / 9, 4)
        assert p['kpis']['avgDurationMs'] == 1000
        assert p['kpis']['p95DurationMs'] == 1500
        assert p['kpis']['tokensInput'] == 120
        assert p['kpis']['tokensOutput'] == 55
        assert p['kpis']['cost'] == 0.015

        charts = p['charts']
        assert len(charts['taskTrend']['data']) == 2
        assert charts['taskTrend']['data'][0]['metrics'] == {
            '新增': 3, '完成': 2, '失败': 1}
        # 状态分布：只有计数 >0 的状态，且用固定文案
        status_keys = [r['key'] for r in charts['statusDist']['data']]
        assert '完成' in status_keys and '失败' in status_keys
        assert '运行中' in status_keys
        assert set(status_keys).issubset(set(STATUS_LABELS.values()))
        # 耗时图单位 = 秒
        assert charts['durationTrend']['data'][0]['metrics']['平均'] == 1.0
        assert charts['durationTrend']['data'][0]['metrics']['P95'] == 1.5
        # 模型：同名合并（不同 provider 的 modelA 折叠），按任务数排序
        assert charts['modelDist']['data'][0]['key'] == 'modelA'
        assert charts['modelDist']['data'][0]['metrics'] == {'任务数': 4, '完成': 2}
        # 工具/失败
        assert charts['toolTop']['data'][0]['metrics'] == {'调用': 5, '出错': 1}
        assert charts['failureTop']['data'][0]['key'] == '子任务失败'
        assert charts['failureTop']['data'][1]['key'] == 'WEIRD'

    def test_build_payload_empty(self):
        p = build_payload(7, [], [], None, [], [], [], [], [])
        assert p['kpis']['total'] == 0
        assert p['kpis']['successRate'] == 0.0
        assert all(not c['data'] for c in p['charts'].values())


# ---------------------------------------------------------------------------
# HTTP 端点（fake cursor 按 SQL 关键字路由）
# ---------------------------------------------------------------------------

KPI_ROW = (10, 2, 6, 1, 1, 1, 1, 0, 0)
TREND_ROWS = [(f'11-{i:02d}', i, max(0, i - 1), 1 if i % 5 == 0 else 0)
              for i in range(1, 8)]


class _FakeCursor:
    def __init__(self, router):
        self._router = router
        self._rows = []
        self.last_sql = ''
        self.last_params = None

    def execute(self, sql, params=None):
        self.last_sql = sql
        self.last_params = params
        self._rows = self._router(sql, params)

    def fetchall(self):
        return self._rows


class _FakeConn:
    def __init__(self, router):
        self._router = router
        self.cursor_obj = None

    def cursor(self):
        self.cursor_obj = _FakeCursor(self._router)
        return self.cursor_obj

    def __enter__(self):
        return self

    def __exit__(self, *args):
        return None


def _router(sql, params):
    if 'count(*) FILTER (WHERE created_at >= CURRENT_DATE)' in sql:
        return [KPI_ROW]
    if 'generate_series' in sql:
        return TREND_ROWS
    if 'percentile_cont' in sql and 'GROUP BY att.finished_at::date' in sql:
        return [('11-01', 2000, 1500, 3000)]
    if 'percentile_cont' in sql:
        return [(2000, 1500, 3000)]
    if 'ai_chat_messages m' in sql:
        return [('11-01', 100, 50, 0.01)]
    if 'ai_chat_batches b' in sql:
        return [('prov/modelA', 3, 2)]
    if 'agent_tool_calls t' in sql:
        return [('bash', 5, 1)]
    if 'error_code' in sql:
        return [('CHILD_FAILED', 3)]
    return []


@contextmanager
def _fake_db(conn):
    yield conn


@pytest.fixture
def metrics_client(client):
    """client + metrics 路由的 get_db 换成 fake（conftest 已预热权限缓存）。"""
    conn = _FakeConn(_router)
    with patch('routes.ai_task_metrics.get_db', lambda: _fake_db(conn)):
        yield client, conn


class TestMetricsEndpoint:
    def test_admin_gets_payload(self, metrics_client, admin_headers):
        client, _ = metrics_client
        resp = client.get('/ai/chat/admin/metrics/overview?days=7',
                          headers=admin_headers)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['days'] == 7
        assert data['kpis']['total'] == 10
        assert len(data['charts']['taskTrend']['data']) == 7
        assert data['charts']['statusDist']['data']
        assert data['meta']['tokenNote']

    def test_days_clamped_to_default(self, metrics_client, admin_headers):
        client, _ = metrics_client
        resp = client.get('/ai/chat/admin/metrics/overview?days=999',
                          headers=admin_headers)
        assert resp.status_code == 200
        assert resp.get_json()['days'] == DEFAULT_DAYS

    def test_developer_forbidden(self, metrics_client, dev_headers):
        client, _ = metrics_client
        resp = client.get('/ai/chat/admin/metrics/overview',
                          headers=dev_headers)
        assert resp.status_code == 403

    def test_anonymous_unauthorized(self, metrics_client):
        client, _ = metrics_client
        resp = client.get('/ai/chat/admin/metrics/overview')
        assert resp.status_code == 401

    def test_empty_db_returns_zeros(self, client, admin_headers):
        conn = _FakeConn(lambda sql, params: [])
        with patch('routes.ai_task_metrics.get_db', lambda: _fake_db(conn)):
            resp = client.get('/ai/chat/admin/metrics/overview',
                              headers=admin_headers)
        assert resp.status_code == 200
        data = resp.get_json()
        assert data['kpis']['total'] == 0
        assert data['charts']['taskTrend']['data'] == []

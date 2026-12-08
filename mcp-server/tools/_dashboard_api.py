"""Shared transport for dashboard MCP tools.

Requests are forwarded to Flask's internal endpoint
(`/ai/dashboard-internal/execute`, X-Internal-Token) which replays them through
the real dashboard routes as the session user — permission checks
(`admin.dashboards`), aggregate normalization and response shapes match the UI.
"""

import os

import requests

from context import ToolContext

DASHBOARD_WIDGET_TYPES = (
    'metric', 'bar', 'line', 'pie', 'area', 'dataTable',
    'ring', 'gauge', 'radar', 'funnel', 'bar3D',
)

METRIC_TYPES = (
    'count', 'sum', 'avg', 'min', 'max', 'uniqueCount',
    'arrayLengthSum', 'arrayLengthAvg', 'arrayLengthMax', 'arrayLengthMin',
    'relationCountSum', 'relationCountAvg', 'relationCountMax', 'relationCountMin',
)

GROUP_TYPES = ('terms', 'dateHistogram', 'histogram', 'range', 'exists')


class DashboardApiError(Exception):
    """Non-2xx response from the real dashboard route (message is model-facing)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _backend_base() -> str:
    return os.getenv('FLASK_INTERNAL_URL', 'http://127.0.0.1:3002')


def _internal_token() -> str:
    return (os.getenv('MCP_INTERNAL_TOKEN', '') or '').strip()


def execute(ctx: ToolContext, method: str, path: str, body=None):
    """Forward one dashboard request; return the route's JSON body.

    Raises DashboardApiError for transport failures and route 4xx/5xx so the
    model receives the route's friendly error message (permission/参数/聚合).
    """
    resp = requests.post(
        _backend_base() + '/ai/dashboard-internal/execute',
        json={'userId': ctx.user_id, 'sessionId': getattr(ctx, 'session_id', None),
              'method': method, 'path': path, 'body': body},
        headers={'X-Internal-Token': _internal_token(),
                 'Content-Type': 'application/json'},
        timeout=120,
    )
    if resp.status_code != 200:
        try:
            detail = resp.json().get('error', '')
        except ValueError:
            detail = ''
        raise DashboardApiError(resp.status_code,
                                detail or f'内部转发失败({resp.status_code})')
    out = resp.json() or {}
    status = out.get('status', 500)
    payload = out.get('body')
    if status >= 400:
        message = ''
        if isinstance(payload, dict):
            err = payload.get('error')
            message = err if isinstance(err, str) else (err or {}).get('message', '')
        raise DashboardApiError(status, message or f'仪表盘路由返回 {status}')
    return payload

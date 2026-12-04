"""Shared transport for the platform automation MCP tools.

Requests are forwarded to Flask's internal endpoint
(`/ai/automation-internal/execute`, X-Internal-Token) which replays them through
the real routes as the session user — permissions (`admin.ai_scan`, batch
ownership), state machines, budgets and operation logs match the UI exactly.

Batch tools also use the stage endpoint: batch children only accept files under
`batch-staging/<user>/<session>/`, while chat files live in the session
workspace (`uploads/`, `outputs/`). stage_files copies them over and returns the
paths the batch routes accept.
"""

import os

import requests

from context import ToolContext


class AutomationApiError(Exception):
    """Non-2xx response from the forwarded route (message is model-facing)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _backend_base() -> str:
    return os.getenv('FLASK_INTERNAL_URL', 'http://127.0.0.1:3002')


def _internal_token() -> str:
    return (os.getenv('MCP_INTERNAL_TOKEN', '') or '').strip()


def _post(path: str, payload: dict, timeout: int) -> requests.Response:
    return requests.post(
        _backend_base() + path,
        json=payload,
        headers={'X-Internal-Token': _internal_token(),
                 'Content-Type': 'application/json'},
        timeout=timeout,
    )


def forward_route(ctx: ToolContext, method: str, route_path: str, body=None,
                  query_params=None):
    """Forward one automation request; return the route's JSON body.

    Raises AutomationApiError for transport failures and route 4xx/5xx so the
    model receives the route's friendly error message.
    """
    payload = {'userId': ctx.user_id,
               'sessionId': getattr(ctx, 'session_id', None),
               'method': method, 'path': route_path}
    if body is not None:
        payload['body'] = body
    if query_params:
        payload['query'] = query_params
    resp = _post('/ai/automation-internal/execute', payload, timeout=180)
    if resp.status_code != 200:
        try:
            detail = resp.json().get('error', '')
        except ValueError:
            detail = ''
        raise AutomationApiError(resp.status_code,
                                 detail or f'内部转发失败({resp.status_code})')
    out = resp.json() or {}
    status = out.get('status', 500)
    payload_out = out.get('body')
    if status >= 400:
        message = ''
        if isinstance(payload_out, dict):
            err = payload_out.get('error')
            message = err if isinstance(err, str) else (err or {}).get('message', '')
        raise AutomationApiError(status, message or f'路由返回 {status}')
    return payload_out if payload_out is not None else {}


def stage_files(ctx: ToolContext, paths: list) -> list:
    """Copy session-workspace files (`uploads/…` / `outputs/…`) into this
    session's batch staging dir. Returns [{name, path}] for batch create/append."""
    resp = _post('/ai/automation-internal/stage-workspace-files',
                 {'userId': ctx.user_id, 'sessionId': ctx.session_id,
                  'paths': paths}, timeout=180)
    if resp.status_code != 200:
        try:
            detail = resp.json().get('error', '')
        except ValueError:
            detail = ''
        raise AutomationApiError(resp.status_code,
                                 detail or f'文件暂存失败({resp.status_code})')
    out = resp.json() or {}
    files = out.get('files')
    if not isinstance(files, list) or not files:
        raise AutomationApiError(500, '文件暂存未返回文件列表')
    return files

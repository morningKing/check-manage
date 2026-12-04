"""Shared transport for the platform admin-capability MCP tools (P1/P2).

Requests are forwarded to Flask's internal endpoint
(`/ai/admin-internal/execute`, X-Internal-Token) which replays them through the
real routes as the session user — permissions, validation, state machines and
operation logs match the UI exactly.
"""

import os

import requests

from context import ToolContext


class AdminApiError(Exception):
    """Non-2xx response from the forwarded route (message is model-facing)."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


def _backend_base() -> str:
    return os.getenv('FLASK_INTERNAL_URL', 'http://127.0.0.1:3002')


def _internal_token() -> str:
    return (os.getenv('MCP_INTERNAL_TOKEN', '') or '').strip()


def forward_admin(ctx: ToolContext, method: str, route_path: str, body=None,
                  query_params=None, timeout: int = 180):
    """Forward one admin request; return the route's JSON body.

    Raises AdminApiError for transport failures and route 4xx/5xx so the model
    receives the route's friendly error message.
    """
    payload = {'userId': ctx.user_id,
               'sessionId': getattr(ctx, 'session_id', None),
               'method': method, 'path': route_path}
    if body is not None:
        payload['body'] = body
    if query_params:
        payload['query'] = query_params
    resp = requests.post(
        _backend_base() + '/ai/admin-internal/execute',
        json=payload,
        headers={'X-Internal-Token': _internal_token(),
                 'Content-Type': 'application/json'},
        timeout=timeout,
    )
    if resp.status_code != 200:
        try:
            detail = resp.json().get('error', '')
        except ValueError:
            detail = ''
        raise AdminApiError(resp.status_code,
                            detail or f'内部转发失败({resp.status_code})')
    out = resp.json() or {}
    status = out.get('status', 500)
    payload_out = out.get('body')
    if status >= 400:
        message = ''
        if isinstance(payload_out, dict):
            err = payload_out.get('error')
            message = err if isinstance(err, str) else (err or {}).get('message', '')
        raise AdminApiError(status, message or f'路由返回 {status}')
    return payload_out if payload_out is not None else {}

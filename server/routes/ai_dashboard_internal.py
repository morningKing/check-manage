"""Internal dashboard forwarding for the MCP server (NOT for browsers).

AI 会话里的「建图表」能力需要读写 dashboards / 调 aggregate。MCP 不直连
dashboards 表，而是把请求转发回真实应用层路由（routes/dashboards.py），
由 Flask 以会话用户身份完整执行权限校验（admin.dashboards）、聚合口径与
响应形状——与 UI 操作完全同路。

与 ai_data_internal 的差异：
- 允许 GET（列仪表盘 / 取单个仪表盘），只读不写副作用账本；
- 不允许 DELETE（本期内置 skill 只创建，不删除已有图表）；
- GET/PUT 单个仪表盘额外做可见性校验（global 或 owner），堵住
  routes/dashboards.py 中 GET by id 无归属检查的口子。

Guarded by the shared MCP_INTERNAL_TOKEN。
"""
import re

from flask import Blueprint, current_app, jsonify, request

from auth import create_token
from config import MCP_INTERNAL_TOKEN
from db import get_db

ai_dashboard_internal_bp = Blueprint(
    'ai_dashboard_internal', __name__, url_prefix='/ai/dashboard-internal')

_SEG = r'[A-Za-z0-9][A-Za-z0-9_-]*'
# (method, pattern)
_ALLOWED = (
    ('GET', re.compile(r'^/dashboards$')),
    ('GET', re.compile(rf'^/dashboards/{_SEG}$')),
    ('POST', re.compile(r'^/dashboards$')),
    ('PUT', re.compile(rf'^/dashboards/{_SEG}$')),
    ('POST', re.compile(r'^/dashboards/aggregate$')),
)


def _authorized() -> bool:
    token = request.headers.get('X-Internal-Token', '')
    return bool(MCP_INTERNAL_TOKEN) and token == MCP_INTERNAL_TOKEN


def _forward_allowed(method: str, path: str):
    return any(m == method and pat.match(path) for m, pat in _ALLOWED)


def _dashboard_visible(cur, dash_id: str, user_id: str) -> bool:
    cur.execute("SELECT owner_id, is_global FROM dashboards WHERE id = %s", (dash_id,))
    row = cur.fetchone()
    if not row:
        return False
    owner_id, is_global = row
    return bool(is_global) or (owner_id or '') == user_id


@ai_dashboard_internal_bp.route('/execute', methods=['POST'])
def internal_execute():
    """{userId, method, path, body} → 以该用户身份转发到真实应用层路由。

    返回 {'status': <http code>, 'body': <json 或文本>}；4xx/5xx 原样透传，
    让 MCP 工具拿到路由的友好错误（权限不足 / 参数非法 / 聚合错误）。
    """
    if not _authorized():
        return jsonify({'error': 'forbidden'}), 403
    payload = request.get_json(silent=True) or {}
    user_id = (payload.get('userId') or '').strip()
    method = (payload.get('method') or '').upper().strip()
    path = (payload.get('path') or '').strip()
    body = payload.get('body')

    if not user_id or not path:
        return jsonify({'error': 'userId 与 path 必填'}), 400
    if method not in ('GET', 'POST', 'PUT'):
        return jsonify({'error': f'不允许的方法 {method}'}), 403
    if not path.startswith('/') or '?' in path or '..' in path:
        return jsonify({'error': 'path 非法'}), 400
    if not _forward_allowed(method, path):
        return jsonify({'error': f'转发白名单不允许 {method} {path}'}), 403

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, username, role FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'error': f'用户不存在: {user_id}'}), 403
            # 单个仪表盘的读/改：非 global 且非本人所属的私有仪表盘一律拒绝
            m = re.match(rf'^/dashboards/({_SEG})$', path)
            if m and method in ('GET', 'PUT'):
                if not _dashboard_visible(cur, m.group(1), user_id):
                    return jsonify({'error': '仪表盘不存在或无权访问'}), 403

    token = create_token({'id': row[0], 'username': row[1], 'role': row[2]})
    resp = current_app._get_current_object().test_client().open(
        path, method=method,
        json=body if (body is not None and method != 'GET') else None,
        headers={'Authorization': f'Bearer {token}'},
    )
    parsed = resp.get_json(silent=True)
    return jsonify({'status': resp.status_code,
                    'body': parsed if parsed is not None
                    else resp.get_data(as_text=True)[:2000]})

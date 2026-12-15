"""Internal admin-capability forwarding for the MCP server (NOT for browsers).

P1/P2「AI 化管理」的转发通道：页面配置 / 菜单 / 校验脚本 / 导出脚本 / 编排 /
运行日志 / 操作日志 / 备份 / 外部 MCP / 智能写作全局资产。MCP 不直连这些表，
而是把请求转发回**真实应用层路由**，由 Flask 以该会话用户身份完整执行权限、
校验、状态机与操作日志——与 UI 操作完全同路。

与 ai_automation_internal 的分工：那个管「执行类」（定时任务/批/模板），
本端点管「配置与运维类」。白名单按 (method, path) 收紧，其它一律 403。

Guarded by the shared MCP_INTERNAL_TOKEN.
"""
import re
from urllib.parse import urlencode

from flask import Blueprint, current_app, jsonify, request

from auth import create_token
from config import MCP_INTERNAL_TOKEN
from db import get_db

ai_admin_internal_bp = Blueprint(
    'ai_admin_internal', __name__, url_prefix='/ai/admin-internal')

_SEG = r'[A-Za-z0-9][A-Za-z0-9_-]*'
_ASSET = r'(vocabularies|checklists|rules|snippets)'

# (method, pattern) —— 按域分组；顺序即审计阅读顺序
_ALLOWED = (
    # P1 页面配置
    ('GET', re.compile(rf'^/pageConfigs/{_SEG}$')),
    ('PUT', re.compile(rf'^/pageConfigs/{_SEG}$')),
    # P1 菜单
    ('GET', re.compile(r'^/menus$')),
    ('GET', re.compile(rf'^/menus/{_SEG}$')),
    ('POST', re.compile(r'^/menus$')),
    ('PUT', re.compile(rf'^/menus/{_SEG}$')),
    ('DELETE', re.compile(rf'^/menus/{_SEG}$')),
    # P1 校验脚本
    ('GET', re.compile(r'^/validationScripts$')),
    ('POST', re.compile(r'^/validationScripts$')),
    ('PUT', re.compile(rf'^/validationScripts/{_SEG}$')),
    ('DELETE', re.compile(rf'^/validationScripts/{_SEG}$')),
    ('POST', re.compile(rf'^/validationScripts/{_SEG}/test$')),
    # P1 导出脚本
    ('GET', re.compile(r'^/exportScripts$')),
    ('POST', re.compile(r'^/exportScripts$')),
    ('PUT', re.compile(rf'^/exportScripts/{_SEG}$')),
    ('DELETE', re.compile(rf'^/exportScripts/{_SEG}$')),
    ('POST', re.compile(rf'^/exportScripts/{_SEG}/test$')),
    # P1 编排定义与 run
    ('GET', re.compile(r'^/ai/orchestrations/definitions$')),
    ('GET', re.compile(rf'^/ai/orchestrations/definitions/{_SEG}$')),
    ('POST', re.compile(r'^/ai/orchestrations/definitions$')),
    ('GET', re.compile(r'^/ai/orchestrations/runs$')),
    ('GET', re.compile(rf'^/ai/orchestrations/runs/{_SEG}$')),
    ('POST', re.compile(r'^/ai/orchestrations/runs$')),
    # P2 日志
    ('GET', re.compile(r'^/ai/logs/tail$')),
    ('GET', re.compile(r'^/operationLogs$')),
    # P2 备份（只读列表 + 手动创建；恢复/出厂重置不在白名单）
    ('GET', re.compile(r'^/backups$')),
    ('POST', re.compile(r'^/backups$')),
    # P2 外部 MCP Server（内置 check-manage 不走这些端点）
    ('GET', re.compile(r'^/ai/mcp-servers$')),
    ('POST', re.compile(r'^/ai/mcp-servers$')),
    ('PUT', re.compile(rf'^/ai/mcp-servers/{_SEG}$')),
    ('DELETE', re.compile(rf'^/ai/mcp-servers/{_SEG}$')),
    # 外部 MCP 请求头凭据刷新（模型在会话里看到 Unauthorized 时触发）
    ('POST', re.compile(rf'^/ai/mcp-servers/{_SEG}/credential/refresh$')),
    # P2 智能写作全局资产（规则/检查清单/词表/片段）
    ('GET', re.compile(rf'^/suggest-editor/{_ASSET}/global$')),
    ('PUT', re.compile(rf'^/suggest-editor/{_ASSET}/global$')),
)


def _authorized() -> bool:
    token = request.headers.get('X-Internal-Token', '')
    return bool(MCP_INTERNAL_TOKEN) and token == MCP_INTERNAL_TOKEN


def _forward_allowed(method: str, path: str) -> bool:
    # 内置 check-manage 的管理端点（/ai/mcp-servers/internal…）与外部服务 id 同形，
    # 必须显式拒绝：内置服务由平台托管，不开放给 AI 改写。
    if path == '/ai/mcp-servers/internal' or path.startswith('/ai/mcp-servers/internal/'):
        return False
    return any(m == method and pat.match(path) for m, pat in _ALLOWED)


def _query_string(query) -> str:
    """把 {'page': 1} 之类简单标量拼成查询串；非法值视为参数错误。"""
    if not query:
        return ''
    if not isinstance(query, dict):
        raise ValueError('query 必须是对象')
    pairs = []
    for k, v in query.items():
        if not isinstance(k, str) or not k:
            raise ValueError('query key 非法')
        if isinstance(v, bool):
            v = 'true' if v else 'false'
        elif isinstance(v, (int, float)):
            v = str(v)
        elif not isinstance(v, str):
            raise ValueError(f'query 值非法: {k}')
        pairs.append((k, v))
    return '?' + urlencode(pairs)


@ai_admin_internal_bp.route('/execute', methods=['POST'])
def internal_execute():
    """{userId, method, path, body, query} → 以该用户身份转发到真实路由。

    返回 {'status': <http code>, 'body': <json 或文本>}；4xx/5xx 原样透传，
    让 MCP 工具拿到路由本身的友好错误（权限不足 / 校验失败 / 锁定 / 冲突）。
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
    if method not in ('GET', 'POST', 'PUT', 'DELETE'):
        return jsonify({'error': f'不允许的方法 {method}'}), 403
    if not path.startswith('/') or '?' in path or '..' in path:
        return jsonify({'error': 'path 非法'}), 400
    try:
        qs = _query_string(payload.get('query'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not _forward_allowed(method, path):
        return jsonify({'error': f'转发白名单不允许 {method} {path}'}), 403

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, username, role FROM users WHERE id = %s", (user_id,))
            row = cur.fetchone()
    if not row:
        return jsonify({'error': f'用户不存在: {user_id}'}), 403
    token = create_token({'id': row[0], 'username': row[1], 'role': row[2]})

    resp = current_app._get_current_object().test_client().open(
        path + qs, method=method,
        json=body if (body is not None and method != 'GET') else None,
        headers={'Authorization': f'Bearer {token}'},
    )
    parsed = resp.get_json(silent=True)
    return jsonify({'status': resp.status_code,
                    'body': parsed if parsed is not None
                    else resp.get_data(as_text=True)[:2000]})

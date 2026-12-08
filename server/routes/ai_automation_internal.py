"""Internal automation forwarding for the MCP server (NOT for browsers).

AI 会话里的「自动化执行」能力（AI 定时任务 / 批任务生命周期 / 提示词模板）
需要以会话用户身份走真实应用层路由：权限（admin.ai_scan 等）、状态机、
并发预算、操作日志与 UI 操作完全同路。MCP 不直连这些表，而是把请求转发
回来（与 ai_data_internal / ai_dashboard_internal 同一模式）。

另有一个 **文件暂存** 端点：批任务只接受 batch-staging/<user>/<session>/ 下
的相对路径（见 utils.workspace.validate_staged_files）。AI 会话里的文件在
会话工作区（uploads/ 与 outputs/），本端点把它们复制进该用户的批任务暂存
目录并返回可直接用于创建/追加批任务的 {name, path}。

Guarded by the shared MCP_INTERNAL_TOKEN. Both endpoints are strictly
whitelisted — everything else is 403.
"""
import os
import re
from pathlib import PurePosixPath
from urllib.parse import urlencode

from flask import Blueprint, current_app, jsonify, request

from auth import create_token
from config import MCP_INTERNAL_TOKEN
from db import get_db
from common.filename import safe_filename

ai_automation_internal_bp = Blueprint(
    'ai_automation_internal', __name__, url_prefix='/ai/automation-internal')

_SEG = r'[A-Za-z0-9][A-Za-z0-9_-]*'
# (method, pattern) — 三个域的白名单：AI 定时任务 / 批任务生命周期 / 提示词模板
_ALLOWED = (
    ('GET', re.compile(r'^/ai-scan-tasks$')),
    ('POST', re.compile(r'^/ai-scan-tasks$')),
    ('GET', re.compile(rf'^/ai-scan-tasks/{_SEG}$')),
    ('PUT', re.compile(rf'^/ai-scan-tasks/{_SEG}$')),
    ('DELETE', re.compile(rf'^/ai-scan-tasks/{_SEG}$')),
    ('POST', re.compile(rf'^/ai-scan-tasks/{_SEG}/run-now$')),
    ('GET', re.compile(r'^/ai/chat/batches$')),
    ('POST', re.compile(r'^/ai/chat/batches$')),
    ('GET', re.compile(rf'^/ai/chat/batches/{_SEG}$')),
    ('POST', re.compile(
        rf'^/ai/chat/batches/{_SEG}/(pause|resume|cancel|retry-failed|append)$')),
    ('GET', re.compile(r'^/ai/chat/prompt-templates$')),
    ('POST', re.compile(r'^/ai/chat/prompt-templates$')),
    ('PUT', re.compile(rf'^/ai/chat/prompt-templates/{_SEG}$')),
    ('DELETE', re.compile(rf'^/ai/chat/prompt-templates/{_SEG}$')),
)

# 只允许从会话工作区的这两个目录取文件进批任务暂存区：uploads/ 是用户上传，
# outputs/ 是 AI 产出。工作区根目录里的其它内容（opencode.json、.opencode、
# .git 等）一律不复制——批任务子会话会拿到工作区副本，不能让平台配置外泄。
_STAGE_PREFIXES = ('uploads', 'outputs')
_MAX_STAGE_FILES = 200


def _authorized() -> bool:
    token = request.headers.get('X-Internal-Token', '')
    return bool(MCP_INTERNAL_TOKEN) and token == MCP_INTERNAL_TOKEN


def _forward_allowed(method: str, path: str) -> bool:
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


def _stage_root() -> str:
    from projects.workspace import batch_workspace_root
    return current_app.config.get('AI_CHAT_WORKSPACE_ROOT') or batch_workspace_root()


def _resolve_workspace_file(workspace: str, rel: str):
    """(abs_path, error)。只接受 uploads/ 或 outputs/ 下的相对路径，且真实
    路径必须落在会话工作区内。"""
    rel = str(rel or '').replace('\\', '/').strip()
    if not rel or rel.startswith('/') or os.path.isabs(rel):
        return None, '文件路径无效'
    parts = PurePosixPath(rel).parts
    if any(p == '..' for p in parts) or not parts or parts[0] not in _STAGE_PREFIXES:
        return None, '只允许 uploads/ 或 outputs/ 下的文件'
    ws_real = os.path.realpath(workspace)
    src = os.path.realpath(os.path.join(workspace, rel))
    try:
        inside = os.path.commonpath([src, ws_real]) == ws_real
    except ValueError:  # Windows 跨盘符
        inside = False
    if not inside or not os.path.isfile(src):
        return None, f'文件不存在: {rel}'
    return src, None


@ai_automation_internal_bp.route('/stage-workspace-files', methods=['POST'])
def stage_workspace_files():
    """{userId, sessionId, paths:[...]} → 复制进该会话的批任务暂存目录。

    返回 {'files': [{name, path}]}；path 是 batch-staging/<user>/<session>/
    下的相对路径，可直接用于 POST /ai/chat/batches 的 files 字段。
    幂等：同名文件覆盖；同名不同源时退化为 <top>__<name> 避免互相覆盖。
    """
    if not _authorized():
        return jsonify({'error': 'forbidden'}), 403
    payload = request.get_json(silent=True) or {}
    user_id = (payload.get('userId') or '').strip()
    session_id = (payload.get('sessionId') or '').strip()
    paths = payload.get('paths')
    if not user_id or not session_id:
        return jsonify({'error': 'userId 与 sessionId 必填'}), 400
    if not isinstance(paths, list) or not paths:
        return jsonify({'error': 'paths 必填：至少一个会话工作区相对路径'}), 400
    if len(paths) > _MAX_STAGE_FILES:
        return jsonify({'error': f'单次最多暂存 {_MAX_STAGE_FILES} 个文件'}), 400

    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT workspace_path FROM ai_chat_sessions "
                "WHERE id = %s AND user_id = %s AND status = 'active'",
                (session_id, user_id))
            row = cur.fetchone()
    if not row or not row[0]:
        return jsonify({'error': '会话不存在或工作区不可用'}), 404
    workspace = row[0]

    from projects.workspace import batch_staging_dir
    try:
        staging = batch_staging_dir(_stage_root(), user_id, session_id)
    except Exception as e:  # WorkspacePathError
        return jsonify({'error': f'暂存目录不可用: {e}'}), 400

    import shutil
    root = _stage_root()
    used = {}          # staged name -> source abs path（判同名不同源）
    out = []
    for raw in paths:
        src, err = _resolve_workspace_file(workspace, raw)
        if err:
            return jsonify({'error': err}), 400
        name = safe_filename(os.path.basename(src))
        if not name:
            return jsonify({'error': f'文件名无效: {raw}'}), 400
        if name in used and os.path.realpath(used[name]) != src:
            top = PurePosixPath(str(raw).replace('\\', '/')).parts[0]
            name = safe_filename(f'{top}__{name}')
        used[name] = src
        dest = staging / name
        try:
            shutil.copy2(src, dest)
        except OSError as e:
            return jsonify({'error': f'复制失败 {raw}: {e}'}), 500
        out.append({'name': name,
                    'path': dest.relative_to(root).as_posix()})
    return jsonify({'files': out})


@ai_automation_internal_bp.route('/execute', methods=['POST'])
def internal_execute():
    """{userId, method, path, body, query} → 以该用户身份转发到真实路由。

    返回 {'status': <http code>, 'body': <json 或文本>}；4xx/5xx 原样透传，
    让 MCP 工具拿到路由本身的友好错误（权限不足 / 参数非法 / 状态冲突）。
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

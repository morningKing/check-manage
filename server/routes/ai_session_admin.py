"""Admin session management API — unified cross-type session view.

Endpoints (all require admin.ai_chat_admin):
  GET  /ai/chat/admin/sessions/v2          — paginated list with filters
  GET  /ai/chat/admin/sessions/v2/<sid>    — session detail
  GET  /ai/chat/admin/sessions/v2/<sid>/messages — conversation history
  GET  /ai/chat/admin/sessions/v2/<sid>/files    — workspace file list
  GET  /ai/chat/admin/sessions/v2/<sid>/files/download — download file
  POST /ai/chat/admin/sessions/v2/<sid>/analyze  — trigger trace analysis
"""
import os
import secrets
import hashlib
from datetime import datetime
import logging

from flask import Blueprint, g as flask_g, jsonify, request
from db import get_db
from auth import require_permission, require_permission_sse
from common.operation_log import log_operation
from ai.sessions.session_admin_repo import (
    admin_get_session_detail,
    admin_get_session_messages,
    admin_list_sessions_v2,
    VALID_STATUSES,
    VALID_SOURCE_TYPES,
)

ai_session_admin_bp = Blueprint(
    'ai_session_admin', __name__,
    url_prefix='/ai/chat/admin/sessions/v2')


def _row_to_session(r: dict) -> dict:
    """Convert a DB row (snake_case) to the API contract (camelCase)."""
    return {
        'id': r['id'],
        'kind': r.get('kind') or 'chat',
        'userId': r.get('user_id'),
        'username': r.get('username'),
        'title': r.get('title'),
        'status': r.get('status'),
        'sourceType': r.get('source_type'),
        'batchId': r.get('batch_id'),
        'batchName': r.get('batch_name'),
        'batchSeq': r.get('batch_seq'),
        'inputFile': r.get('batch_input_file'),
        'scanTaskId': r.get('scan_task_id'),
        'lastMessagePreview': r.get('last_message_preview'),
        'errorMessage': r.get('error_message'),
        'createdAt': r['created_at'].isoformat() if r.get('created_at') else None,
        'lastActiveAt': r['last_active_at'].isoformat() if r.get('last_active_at') else None,
        'opencodeSessionId': r.get('opencode_session_id'),
    }


def _row_to_detail(r: dict) -> dict:
    """Convert a detail DB row to the API contract."""
    d = _row_to_session(r)
    d['workspacePath'] = r.get('workspace_path')
    d['batchApiKeyId'] = r.get('batch_api_key_id')
    return d


@ai_session_admin_bp.get('')
@require_permission('admin.ai_chat_admin')
def list_sessions():
    """Unified paginated session list with optional filters."""
    try:
        page = max(1, int(request.args.get('page', 1)))
        page_size = min(max(1, int(request.args.get('pageSize', 20))), 100)
    except (TypeError, ValueError):
        return jsonify({'error': 'page 与 pageSize 必须是整数'}), 400

    status = request.args.get('status', '').strip() or None
    source_type = request.args.get('sourceType', '').strip() or None
    owner = request.args.get('owner', '').strip() or None
    keyword = request.args.get('keyword', '').strip() or None
    batch_id = request.args.get('batchId', '').strip() or None

    if status and status not in VALID_STATUSES:
        return jsonify({'error': f'无效状态: {status}'}), 400
    if source_type and source_type not in VALID_SOURCE_TYPES:
        return jsonify({'error': f'无效来源类型: {source_type}'}), 400

    result = admin_list_sessions_v2(
        page=page, page_size=page_size,
        status=status, source_type=source_type,
        owner=owner, keyword=keyword, batch_id=batch_id,
        kind=(request.args.get('kind') or None))
    result['items'] = [_row_to_session(r) for r in result['items']]
    return jsonify(result)


@ai_session_admin_bp.get('/<session_id>')
@require_permission('admin.ai_chat_admin')
def session_detail(session_id):
    """Single session detail with all columns."""
    detail = admin_get_session_detail(session_id)
    if not detail:
        return jsonify({'error': '会话不存在'}), 404
    return jsonify(_row_to_detail(detail))


@ai_session_admin_bp.get('/<session_id>/messages')
@require_permission('admin.ai_chat_admin')
def session_messages(session_id):
    """Conversation history for any session (admin context, no ownership check)."""
    detail = admin_get_session_detail(session_id)
    if not detail:
        return jsonify({'error': '会话不存在'}), 404
    result = admin_get_session_messages(session_id)
    return jsonify(result)


@ai_session_admin_bp.get('/<session_id>/files')
@require_permission_sse('admin.ai_chat_admin')
def session_files(session_id):
    """Workspace file list for any session."""
    from projects.workspace_outputs import list_session_files, augment_with_data_file_id
    detail = admin_get_session_detail(session_id)
    if not detail:
        return jsonify({'error': '会话不存在'}), 404
    ws = detail.get('workspace_path')
    if not ws:
        return jsonify({'files': [], 'truncated': False})
    files, truncated = list_session_files(ws)
    augment_with_data_file_id(session_id, files)
    return jsonify({'files': files, 'truncated': truncated})


@ai_session_admin_bp.get('/<session_id>/files/download')
@require_permission_sse('admin.ai_chat_admin')
def session_file_download(session_id):
    """Download a single file from session workspace."""
    from flask import send_file
    detail = admin_get_session_detail(session_id)
    if not detail:
        return jsonify({'error': '会话不存在'}), 404
    ws = detail.get('workspace_path')
    if not ws:
        return jsonify({'error': '该会话没有工作区'}), 400
    rel_path = request.args.get('path', '').strip()
    if not rel_path:
        return jsonify({'error': 'path 参数必填'}), 400
    normalized = os.path.normpath(rel_path)
    if '..' in normalized.split(os.sep):
        return jsonify({'error': '路径非法'}), 400
    abs_path = os.path.join(ws, normalized)
    if not os.path.commonpath([ws, abs_path]).startswith(ws):
        return jsonify({'error': '路径非法'}), 400
    if not os.path.isfile(abs_path):
        return jsonify({'error': '文件不存在'}), 404
    return send_file(abs_path, as_attachment=True)


@ai_session_admin_bp.post('/<session_id>/analyze')
@require_permission('admin.ai_chat_admin')
def analyze_session(session_id):
    """Trigger trace analysis for a session.

    Creates a new analysis session with the trace-analyzer skill injected,
    sends an analysis prompt, and returns the new session ID.
    """
    log_operation('run', 'ai_trace_analysis', session_id, session_id,
                  '管理员触发 AI 会话执行轨迹分析（产生 LLM 调用成本）')
    from config import AI_WORKSPACE_ROOT, OPENCODE_BASE_URL, MCP_SERVER_URL, get_default_chat_model
    from ai.opencode.opencode_client import OpenCodeClient
    from projects.workspace import create_session_workspace, write_opencode_config
    from ai.sessions.session_token import generate_token
    from data.mcp_servers import enabled_mcp_config, internal_mcp_enabled, \
        INTERNAL_MCP_NAME as MCP_NAME

    logger = logging.getLogger('ai_session_admin')

    # 0. Pre-flight: the analysis agent's core capability is the check-manage
    #    MCP toolset (analyze_trace / query_sessions). If the MCP server is
    #    down the turn would still "run" but silently degrade to wandering the
    #    workspace filesystem (observed live: the agent loads the skill, finds
    #    the tools missing, and starts bash/glob-ing around). Fail fast with an
    #    actionable error instead.
    import urllib.request
    try:
        with urllib.request.urlopen(f'{MCP_SERVER_URL}/health', timeout=3) as resp:
            if resp.status != 200:
                raise OSError(f'HTTP {resp.status}')
    except Exception as e:
        logger.warning('analyze: MCP server unreachable at %s: %s', MCP_SERVER_URL, e)
        return jsonify({
            'error': (f'MCP 服务不可用（{MCP_SERVER_URL}）：轨迹分析依赖 '
                      f'analyze_trace / query_sessions MCP 工具。'
                      f'请先启动 MCP 服务器（npm run mcp 或 npm run dev:all）后重试。'),
        }), 502
    if not internal_mcp_enabled():
        # The analysis agent is built on the internal MCP tools
        # (analyze_trace / query_sessions) — without the internal entry in its
        # opencode.json the session would run blind, so refuse up front (before
        # creating any session row / workspace) rather than degrade silently.
        return jsonify({
            'error': ('平台内置 MCP 已被禁用：轨迹分析依赖 analyze_trace / query_sessions '
                      '内部工具。请在 AI 设置中重新启用内置 MCP 后重试。'),
        }), 409

    # 1. Verify target session exists
    detail = admin_get_session_detail(session_id)
    if not detail:
        return jsonify({'error': '会话不存在'}), 404

    user = flask_g.current_user
    user_id = user['userId']

    # ── Execution audit (Spec §7.1): the analysis is a first-class job row
    # (analysis_id → target_session_id) and an execution attempt with its own
    # model / skill manifest — the old route had none of these and silently
    # blanket-injected every enabled skill.
    import json as _json
    from projects.workspace import cleanup_session_workspace, create_session_workspace
    from config import AI_WORKSPACE_ROOT
    from ai.opencode.opencode_client import OpenCodeClient as _OC  # noqa: F401 (alias below)
    from ai.batch import execution_audit as execution_audit
    from ai.opencode.opencode_client import OpenCodeClient

    analysis_model = get_default_chat_model()
    analysis_skill = 'trace-analyzer'

    user = flask_g.current_user
    user_id = user['userId']

    # Locate the platform trace-analyzer skill BEFORE creating anything —
    # a missing analyzer must fail the request (fail-closed), not spawn a
    # blind session that wanders the filesystem.
    from ai.skills.global_skills import inject_single_skill

    analysis_sid = 'sess_' + secrets.token_hex(6)
    analysis_id = 'ana_' + secrets.token_hex(6)
    workspace_path = create_session_workspace(AI_WORKSPACE_ROOT, user_id, analysis_sid)

    def _fail(status_code: int, message: str, code: str | None = None):
        """Converge a failed trigger: no orphan session row / workspace /
        listener / diagnosis row (Spec §22 P0-8)."""
        try:
            from ai.sessions.chat_persist import stop_listener
            stop_listener(analysis_sid)
        except Exception:
            pass
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("DELETE FROM ai_chat_messages WHERE session_id = %s",
                                (analysis_sid,))
                    cur.execute("DELETE FROM ai_chat_sessions WHERE id = %s",
                                (analysis_sid,))
                    cur.execute(
                        "UPDATE ai_execution_diagnoses SET status='failed', "
                        " error_message=%s, completed_at=NOW() WHERE id=%s",
                        (message[:1000], analysis_id))
        except Exception:
            pass
        try:
            cleanup_session_workspace(AI_WORKSPACE_ROOT, user_id, analysis_sid)
        except Exception:
            pass
        return jsonify({'error': message, 'code': code}), status_code

    # 2. Insert session + diagnosis rows
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ai_chat_sessions "
            "(id, user_id, title, workspace_path, session_token, "
            " token_expires_at, status, kind) "
            "VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '1 hour', 'active', "
            " 'trace_analysis')",
            (analysis_sid, user_id, f'轨迹分析: {session_id}', workspace_path,
             '_pending_'),
        )
        cur.execute(
            "INSERT INTO ai_execution_diagnoses "
            "(id, target_session_id, analysis_session_id, status, "
            " requested_model, requested_by) "
            "VALUES (%s, %s, %s, 'pending', %s, %s)",
            (analysis_id, session_id, analysis_sid,
             analysis_model or None, user_id),
        )

    # 3. Token + opencode.json
    token = generate_token(analysis_sid, 24)
    mcp_url = f"{MCP_SERVER_URL}/mcp?token={token}"
    extra_mcp = enabled_mcp_config(reserved_names=[MCP_NAME])
    write_opencode_config(
        workspace_path, mcp_name=MCP_NAME, mcp_url=mcp_url,
        model=analysis_model, extra_mcp=extra_mcp,
        include_internal=internal_mcp_enabled(),
    )

    # 4. Inject ONLY the analyzer skill — fail-closed (Spec §7.1).
    try:
        skill_src = inject_single_skill(workspace_path, analysis_skill,
                                        AI_WORKSPACE_ROOT)
    except FileNotFoundError as e:
        return _fail(409, f'{e}；轨迹分析依赖该技能，已取消本次分析',
                     code='TRACE_SKILL_MISSING')
    except OSError as e:
        return _fail(502, f'技能 {analysis_skill} 注入失败: {e}',
                     code='TRACE_SKILL_INJECT_FAILED')
    skill_hash = execution_audit.sha256_file(
        os.path.join(skill_src, 'SKILL.md'))

    # 5. Create OpenCode session
    client = OpenCodeClient(OPENCODE_BASE_URL)
    try:
        oc_sid = client.create_session(
            directory=workspace_path,
            title=f'轨迹分析: {session_id}',
        )
    except Exception as e:
        logger.warning('analyze: OpenCode create_session failed: %s', e)
        return _fail(502, f'OpenCode 会话创建失败: {e}')

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE ai_chat_sessions SET opencode_session_id = %s WHERE id = %s",
            (oc_sid, analysis_sid),
        )

    # 6. Analysis prompt
    source_info = ''
    if detail.get('scan_task_id'):
        source_info = f'扫描任务 {detail.get("scan_task_name") or detail["scan_task_id"]}'
    elif detail.get('batch_id'):
        source_info = f'批任务 {detail.get("batch_name") or detail["batch_id"]}'
    else:
        source_info = '交互会话'

    analysis_prompt = (
        f'使用 `trace-analyzer` 技能: '
        f'分析会话 {session_id} 的执行轨迹。\n\n'
        f'## 会话概况\n'
        f'- 来源: {source_info}\n'
        f'- 状态: {detail.get("status", "未知")}\n'
        f'- Agent: {detail.get("agent") or detail.get("batch_agent") or "默认"}\n'
    )
    if detail.get('error_message'):
        analysis_prompt += f'- 错误信息: {detail["error_message"]}\n'
    # 子代理分析不能靠模型自行判断：调用 analyze_trace 必须显式带上
    # include_subtask_details=true，否则只能看到子代理元数据（状态/prompt/
    # 耗时），看不到其内部工具调用序列，失败链会停在「子代理失败」而无法
    # 指出是哪一步工具出的问题。
    analysis_prompt += (
        '\n## 强制要求\n'
        '- 调用 `analyze_trace` 时必须显式传 `include_subtasks=true` 且 '
        '`include_subtask_details=true`，逐一分析子代理内部的工具调用序列；'
        '失败的子代理必须定位到具体工具调用，并在 failure_chain 中写明'
        '「哪一层子代理 → 哪个工具 → 什么错误」。\n'
    )

    # 7. Persist the analysis user message
    msg_id = 'msg_' + secrets.token_hex(6)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ai_chat_messages (id, session_id, role, content) "
            "VALUES (%s, %s, 'user', %s)",
            (msg_id, analysis_sid,
             _json.dumps([{"type": "text", "text": analysis_prompt}])),
        )

    # 8. Execution attempt + manifests for the analysis itself
    audit_attempt_id = execution_audit.create_attempt(
        session_id=analysis_sid, source_type='trace_analysis',
        source_id=analysis_id, operation='analysis',
        effective_model=analysis_model or None,
        model_resolution='session_default' if analysis_model else 'runtime_default',
        raw_user_content=analysis_prompt,
        effective_prompt=analysis_prompt,
        prompt_version='trace-analysis-v2',
        augmentations={'skill': analysis_skill, 'skill_hash': skill_hash},
        context_snapshot={'analysis_id': analysis_id,
                          'target_session_id': session_id},
        workspace_path=workspace_path,
    )
    if audit_attempt_id:
        execution_audit.collect_and_save_workspace_manifests(
            audit_attempt_id, workspace_path)
        execution_audit.save_manifests(audit_attempt_id, [
            {'kind': 'skill', 'name': analysis_skill,
             'source': 'platform_global', 'path': os.path.join(skill_src, 'SKILL.md'),
             'content_hash': skill_hash, 'injected': True,
             'injection_status': 'success', 'selected': 'requested'},
        ])

    # 9. Listener BEFORE dispatch (same ordering rationale as before).
    from ai.sessions.chat_persist import ensure_listener
    ensure_listener(analysis_sid, oc_sid, workspace_path)

    # 10. Send — explicitly pass the analysis model (OpenCode does NOT pick up
    # opencode.json's model for prompt_async; the old route silently analyzed
    # with OpenCode's own default).
    try:
        client.send_prompt_async(oc_sid, analysis_prompt, directory=workspace_path,
                                 model=analysis_model or None)
    except Exception as e:
        logger.warning('analyze: send_prompt_async failed: %s', e)
        execution_audit.finish_latest_running(
            analysis_sid, 'failed', error_code='ANALYSIS_DISPATCH_FAILED',
            error_message=str(e)[:500])
        return _fail(502, f'发送分析请求失败: {e}')

    if audit_attempt_id:
        execution_audit.record_event(
            audit_attempt_id, 'dispatch.ok', session_id=analysis_sid,
            parent_session_id=oc_sid,
            payload={'model': analysis_model, 'analysis_id': analysis_id,
                     'target_session_id': session_id})

    logger.info('analyze: triggered for %s -> analysis session %s (oc=%s, '
                'analysis_id=%s)', session_id, analysis_sid, oc_sid, analysis_id)

    return jsonify({
        'analysisId': analysis_id,
        'analysisSessionId': analysis_sid,
        'message': f'已触发轨迹分析，分析会话: {analysis_sid}',
    })


# ═══════════════════════════════════════════════════════════════════════════

@ai_session_admin_bp.get('/<sid>/analyses')
@require_permission('admin.ai_chat_admin')
def list_session_analyses(sid):
    """该会话的轨迹分析历史（execution-audit：分析与原会话关联入口）。
    每行含 analysis_session_id，可直开分析会话。"""
    from ai.sessions.session_admin_repo import admin_get_session_detail
    if not admin_get_session_detail(sid):
        return jsonify({'error': '会话不存在'}), 404
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT id, analysis_session_id, status, data_completeness,
                       error_message, created_at, completed_at
                FROM ai_execution_diagnoses
                WHERE target_session_id = %s
                ORDER BY created_at DESC
                LIMIT 20
                """, (sid,))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        for k in ('created_at', 'completed_at'):
            r[k] = r[k].isoformat() if r[k] else None
    return jsonify({'analyses': rows})


# Execution audit APIs (execution-audit Spec §15/§16).
# Separate blueprint so the paths match the Spec (/ai/chat/admin/...) while
# keeping the session v2 routes untouched.

from flask import Blueprint as _Blueprint

ai_execution_admin_bp = _Blueprint(
    'ai_execution_admin', __name__, url_prefix='/ai/chat/admin')


def _attempt_camel(a: dict) -> dict:
    from datetime import datetime as _dt
    out = {
        'id': a.get('id'), 'sessionId': a.get('session_id'),
        'sourceType': a.get('source_type'), 'sourceId': a.get('source_id'),
        'parentAttemptId': a.get('parent_attempt_id'),
        'attemptNo': a.get('attempt_no'), 'operation': a.get('operation'),
        'requestedAgent': a.get('requested_agent'),
        'effectiveAgent': a.get('effective_agent'),
        'agentResolution': a.get('agent_resolution'),
        'requestedModel': a.get('requested_model'),
        'effectiveModel': a.get('effective_model'),
        'modelResolution': a.get('model_resolution'),
        'rawPromptHash': a.get('raw_prompt_hash'),
        'effectivePromptHash': a.get('effective_prompt_hash'),
        'effectivePromptLen': a.get('effective_prompt_len'),
        'status': a.get('status'), 'errorCode': a.get('error_code'),
        'errorMessage': a.get('error_message'),
        'startedAt': a.get('started_at').isoformat()
        if isinstance(a.get('started_at'), _dt) else a.get('started_at'),
        'finishedAt': a.get('finished_at').isoformat()
        if isinstance(a.get('finished_at'), _dt) else a.get('finished_at'),
    }
    return out


def _manifest_camel(m: dict) -> dict:
    return {
        'kind': m.get('kind'), 'name': m.get('name'), 'source': m.get('source'),
        'path': m.get('path'), 'contentHash': m.get('content_hash'),
        'injected': m.get('injected'), 'injectionStatus': m.get('injection_status'),
        'runtimeLoaded': m.get('runtime_loaded'), 'selected': m.get('selected'),
        'invoked': m.get('invoked'),
    }


def _attempt_block(sid: str, attempt_id: str | None = None) -> dict:
    from ai.batch import execution_audit as execution_audit
    from ai.batch import trace_auditor as trace_auditor
    attempts = execution_audit.get_attempts(sid, limit=20)
    if attempt_id:
        target = next((a for a in attempts if a['id'] == attempt_id), None)
    else:
        target = attempts[0] if attempts else None
    manifests = execution_audit.get_manifests(target['id']) if target else []
    events = execution_audit.get_events(target['id'], limit=500) if target else []
    events_camel = [
        {'eventSeq': e.get('event_seq'), 'eventType': e.get('event_type'),
         'occurredAt': e.get('occurred_at').isoformat()
         if hasattr(e.get('occurred_at'), 'isoformat') else e.get('occurred_at'),
         'status': e.get('status'), 'toolCallId': e.get('tool_call_id'),
         'messageId': e.get('message_id'), 'partId': e.get('part_id')}
        for e in events
    ]
    report = None
    if target and target.get('status') in ('completed', 'failed', 'stopped'):
        try:
            report = trace_auditor.ensure_diagnosis_for_session(sid)
        except Exception as e:
            logger.warning('execution report build failed sid=%s: %s', sid, e)
            report = {'status': 'failed', 'error': str(e)[:300]}
    attempts_camel = [_attempt_camel(a) for a in attempts]
    target_camel = next((a for a in attempts_camel
                         if target and a['id'] == target['id']), None)
    return {
        'attempts': attempts_camel,
        'currentAttempt': target_camel,
        'manifests': [_manifest_camel(m) for m in manifests],
        'events': events_camel,
        'report': report,
    }


@ai_execution_admin_bp.get('/sessions/<sid>/execution-audit')
@require_permission('admin.ai_chat_admin')
def execution_audit_overview(sid):
    """One-stop payload for the admin audit drawer: attempts + manifests +
    events + the deterministic diagnosis report (built on demand)."""
    from ai.sessions.session_admin_repo import admin_get_session_detail
    if not admin_get_session_detail(sid):
        return jsonify({'error': '会话不存在'}), 404
    return jsonify(_attempt_block(sid))


@ai_execution_admin_bp.get('/sessions/<sid>/execution-events')
@require_permission('admin.ai_chat_admin')
def execution_audit_events(sid):
    from ai.batch import execution_audit as execution_audit
    from ai.sessions.session_admin_repo import admin_get_session_detail
    if not admin_get_session_detail(sid):
        return jsonify({'error': '会话不存在'}), 404
    attempt_id = (request.args.get('attemptId') or '').strip() or None
    attempts = execution_audit.get_attempts(sid, limit=20)
    target = (next((a for a in attempts if a['id'] == attempt_id), None)
              if attempt_id else (attempts[0] if attempts else None))
    events = execution_audit.get_events(target['id'], limit=1000) if target else []
    return jsonify({'attempt': target, 'events': events})


@ai_execution_admin_bp.get('/sessions/<sid>/execution-prompt')
@require_permission('admin.ai_execution_prompt_read')
def execution_audit_prompt(sid):
    """Effective-prompt snapshot. Hashes/augmentations always; plaintext only
    when EXECUTION_AUDIT_PROMPT_PLAINTEXT is on (redaction_status='plaintext')."""
    from ai.batch import execution_audit as execution_audit
    from ai.sessions.session_admin_repo import admin_get_session_detail
    if not admin_get_session_detail(sid):
        return jsonify({'error': '会话不存在'}), 404
    attempt_id = (request.args.get('attemptId') or '').strip()
    attempts = execution_audit.get_attempts(sid, limit=20)
    target = (next((a for a in attempts if a['id'] == attempt_id), None)
              if attempt_id else (attempts[0] if attempts else None))
    if not target:
        return jsonify({'error': '该会话没有执行尝试记录'}), 404
    from db import get_db as _gdb
    with _gdb() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT raw_user_content, effective_prompt, raw_user_content_hash,"
                " effective_prompt_hash, effective_prompt_len, augmentations,"
                " context_snapshot, redaction_status"
                " FROM ai_execution_prompt_snapshots WHERE attempt_id = %s"
                " ORDER BY created_at DESC LIMIT 1", (target['id'],))
            row = cur.fetchone()
    if not row:
        return jsonify({'error': '没有 Prompt 快照'}), 404
    plaintext = row[7] == 'plaintext'
    from common.operation_log import log_operation
    log_operation('read', 'ai_execution_prompt', target['id'], sid,
                  '查看执行 Prompt 快照')
    return jsonify({
        'attemptId': target['id'],
        'rawUserContent': row[0] if plaintext else None,
        'effectivePrompt': row[1] if plaintext else None,
        'rawHash': row[2],
        'effectiveHash': row[3],
        'effectiveLen': row[4],
        'augmentations': row[5],
        'context': row[6],
        'plaintextAvailable': plaintext,
    })


@ai_execution_admin_bp.get('/analyses/<analysis_id>')
@require_permission('admin.ai_chat_admin')
def analysis_status(analysis_id):
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, target_session_id, analysis_session_id, status,"
                " data_completeness, error_message, created_at, completed_at"
                " FROM ai_execution_diagnoses WHERE id = %s", (analysis_id,))
            row = cur.fetchone()
    if not row:
        return jsonify({'error': '分析任务不存在'}), 404
    cols = ['analysisId', 'targetSessionId', 'analysisSessionId', 'status',
            'dataCompleteness', 'error', 'createdAt', 'completedAt']
    out = dict(zip(cols, row))
    for k in ('createdAt', 'completedAt'):
        out[k] = out[k].isoformat() if out[k] else None
    return jsonify(out)


@ai_execution_admin_bp.get('/analyses/<analysis_id>/report')
@require_permission('admin.ai_chat_admin')
def analysis_report(analysis_id):
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, target_session_id, status, report,"
                " data_completeness FROM ai_execution_diagnoses WHERE id = %s",
                (analysis_id,))
            row = cur.fetchone()
    if not row:
        return jsonify({'error': '分析任务不存在'}), 404
    report = row[3] if isinstance(row[3], dict) else {}
    # live-compile the deterministic audit for the target attempt on demand
    try:
        from ai.batch import trace_auditor as trace_auditor
        fresh = trace_auditor.ensure_diagnosis_for_session(row[1])
        if isinstance(fresh, dict) and fresh.get('execution'):
            report = fresh
    except Exception as e:
        logger.warning('analysis report compile failed %s: %s', analysis_id, e)
    return jsonify({'analysisId': row[0], 'targetSessionId': row[1],
                    'status': row[2], 'dataCompleteness': row[4],
                    'report': report})


@ai_execution_admin_bp.get('/suggestion-feedbacks')
@require_permission('admin.ai_chat_admin')
def list_suggestion_feedbacks():
    """全部建议反馈（SkillOpt 效果追踪列表）。"""
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, diagnosis_id, suggestion_id, action, applied_value, "
                "       applied_by, applied_at, created_at "
                "FROM ai_suggestion_feedback ORDER BY created_at DESC LIMIT 100")
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        for k in ('applied_at', 'created_at'):
            r[k] = r[k].isoformat() if r[k] else None
    return jsonify({'feedbacks': rows})


@ai_execution_admin_bp.get('/skill-analytics/versions')
@require_permission('admin.ai_chat_admin')
def skill_analytics_versions():
    """SkillOpt 版本 delta：同一 skill 不同 content_hash 的指标对比（P2）。"""
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT skill_name AS name, skill_hash,
                       count(DISTINCT attempt_id)                                  AS invocations,
                       count(*) FILTER (WHERE outcome = 'completed')               AS completed,
                       count(*) FILTER (WHERE outcome = 'failed')                  AS failed,
                       count(*) FILTER (WHERE source = 'runtime')                  AS runtime_confirmed,
                       count(*) FILTER (WHERE source = 'heuristic')                AS heuristic
                FROM ai_skill_invocations
                GROUP BY skill_name, skill_hash
                ORDER BY skill_name, invocations DESC
                """)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    # 组装同 skill 的版本序列并计算相邻 delta
    by_skill = {}
    for r in rows:
        r['completion_rate'] = round(r['completed'] / r['invocations'], 2) if r['invocations'] else None
        by_skill.setdefault(r['name'], []).append(r)
    versions = []
    for name, vs in by_skill.items():
        vs.sort(key=lambda x: x['invocations'], reverse=True)
        prev = None
        for v in vs:
            delta = None
            if prev is not None and prev['completion_rate'] is not None                     and v['completion_rate'] is not None:
                delta = round(v['completion_rate'] - prev['completion_rate'], 2)
            v['completion_rate_delta'] = delta
            prev = v
        versions.append({'skill': name, 'versions': vs})
    return jsonify({'versions': versions})


@ai_execution_admin_bp.post('/analyses/<diagnosis_id>/suggestions/<suggestion_id>/feedback')
@require_permission('admin.ai_chat_admin')
def suggestion_feedback(diagnosis_id, suggestion_id):
    """建议反馈/应用（SkillOpt P2 效果追踪）：accepted/rejected/applied/rolled_back。
    applied 分支写 applied_at=NOW()，并把 appliedValue 解析出的 skillName
    固化进 before_metrics——GET /skill-suggestions/<id>/effect 以
    (applied_at, before_metrics.skillName) 为门闩计算前后 7 天窗口，
    两列缺一则追踪恒为 not_applied。"""
    body = request.get_json(silent=True) or {}
    action = body.get('action')
    if action not in ('accepted', 'rejected', 'modified', 'applied', 'rolled_back'):
        return jsonify({'error': '无效 action'}), 400
    log_operation('update', 'ai_suggestion_feedback', suggestion_id, None,
                  f'SkillOpt 建议反馈 {action}（诊断 {diagnosis_id}）')
    import json as _json
    from db import get_db
    import secrets as _sec
    # appliedValue 契约：JSON 串 {"skillName": ...}（调用方 stringify 后入
    # TEXT 列），兼容纯文本技能名；解析不出 skillName 时 before_metrics 记
    # null，effect 端 coalesce 回退为全技能统计（不阻断反馈落库）。
    skill_name = None
    if action == 'applied':
        raw = body.get('appliedValue')
        if isinstance(raw, str) and raw.strip():
            try:
                parsed = _json.loads(raw)
            except ValueError:
                parsed = None
            if isinstance(parsed, dict):
                skill_name = parsed.get('skillName') or None
            elif isinstance(parsed, str) and parsed.strip():
                skill_name = parsed.strip()
            else:
                skill_name = raw.strip()
        elif isinstance(raw, dict):
            skill_name = raw.get('skillName') or None
    candidate_id = None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM ai_execution_diagnoses WHERE id = %s",
                        (diagnosis_id,))
            if not cur.fetchone():
                return jsonify({'error': '诊断不存在'}), 404
            if action == 'applied':
                cur.execute(
                    "INSERT INTO ai_suggestion_feedback "
                    "(id, diagnosis_id, suggestion_id, action, applied_value, "
                    " applied_by, applied_at, before_metrics) "
                    "VALUES (%s,%s,%s,%s,%s,%s,NOW(),%s::jsonb)",
                    ('sfb_' + _sec.token_hex(6), diagnosis_id, suggestion_id,
                     action, body.get('appliedValue'),
                     flask_g.current_user['userId'],
                     _json.dumps({'skillName': skill_name})))
                # O2 联动：applied 请求可携带候选草稿（edits/fallbackText），
                # 同事务建 pending 候选；创建失败异常上抛 → 整笔回滚（T9-4）
                if isinstance(body.get('candidate'), dict):
                    cand = _create_candidate_from_fit(
                        cur, body['candidate'].get('fitResultId') or '',
                        body['candidate'])
                    candidate_id = cand['id']
            else:
                cur.execute(
                    "INSERT INTO ai_suggestion_feedback "
                    "(id, diagnosis_id, suggestion_id, action, applied_value, applied_by) "
                    "VALUES (%s,%s,%s,%s,%s,%s)",
                    ('sfb_' + _sec.token_hex(6), diagnosis_id, suggestion_id, action,
                     body.get('appliedValue'), flask_g.current_user['userId']))
        conn.commit()
    if candidate_id:
        log_operation('create', 'ai_skill_candidates', candidate_id, None,
                      'feedback applied 联动建候选（O2）')
    return jsonify({'ok': True,
                    **({'candidateId': candidate_id} if candidate_id else {})})


@ai_execution_admin_bp.get('/skill-suggestions/<suggestion_id>/effect')
@require_permission('admin.ai_chat_admin')
def suggestion_effect(suggestion_id):
    """应用后的效果追踪：applied_at 前后 7 天窗口的调用成功率对比。"""
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT applied_at, before_metrics FROM ai_suggestion_feedback "
                "WHERE suggestion_id = %s AND action = 'applied' "
                "ORDER BY created_at DESC LIMIT 1", (suggestion_id,))
            row = cur.fetchone()
    if not row or not row[0]:
        return jsonify({'suggestionId': suggestion_id, 'status': 'not_applied'})
    applied_at, before = row[0], (row[1] if isinstance(row[1], dict) else {})
    with get_db() as conn:
        with conn.cursor() as cur:
            for tag, op, span in (('before', '<', 7), ('after', '>=', 7)):
                pass
            cur.execute(
                """
                SELECT count(*) AS inv,
                       count(*) FILTER (WHERE outcome='completed') AS completed
                FROM ai_skill_invocations
                WHERE skill_name = coalesce(%s, skill_name)
                  AND invoked_at >= %s - interval '7 days'
                  AND invoked_at < %s
                """, (before.get('skillName'), applied_at, applied_at))
            b = cur.fetchone()
            cur.execute(
                """
                SELECT count(*) AS inv,
                       count(*) FILTER (WHERE outcome='completed') AS completed
                FROM ai_skill_invocations
                WHERE skill_name = coalesce(%s, skill_name)
                  AND invoked_at >= %s
                  AND invoked_at < %s + interval '7 days'
                """, (before.get('skillName'), applied_at, applied_at))
            a = cur.fetchone()
    def rate(x):
        return round(x[1] / x[0], 2) if x[0] else None
    return jsonify({'suggestionId': suggestion_id, 'status': 'tracked',
                    'before': {'invocations': b[0], 'completionRate': rate(b)},
                    'after': {'invocations': a[0], 'completionRate': rate(a)}})


@ai_execution_admin_bp.get('/skill-analytics')
@require_permission('admin.ai_chat_admin')
def skill_analytics():
    """SkillOpt aggregation v2 — sourced from ai_skill_invocations (P2):
    runtime plugin rows are confirmed evidence; heuristic rows are flagged so
    the UI never presents inferred usage as proven."""
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT name, hash,
                       count(*)                                                              AS invocations,
                       count(*) FILTER (WHERE outcome = 'completed')                         AS completed,
                       count(*) FILTER (WHERE outcome = 'failed')                            AS failed,
                       count(*) FILTER (WHERE source = 'runtime')                            AS runtime_confirmed,
                       count(*) FILTER (WHERE source = 'heuristic')                          AS heuristic,
                       round(avg(duration_ms))::bigint                                       AS avg_duration_ms
                FROM (
                  -- P2 精确采集（runtime/heuristic）
                  SELECT i.skill_name AS name, i.skill_hash AS hash, i.attempt_id,
                         i.outcome AS outcome, i.source AS source,
                         EXTRACT(EPOCH FROM (i.completed_at - i.invoked_at)) * 1000 AS duration_ms
                  FROM ai_skill_invocations i
                  UNION ALL
                  -- 存量兜底：清单 × Attempt（无 invocations 记录的历史数据）
                  SELECT m.name, m.content_hash AS hash, a.id AS attempt_id,
                         CASE a.status WHEN 'completed' THEN 'completed'
                                       WHEN 'failed' THEN 'failed' ELSE NULL END AS outcome,
                         'heuristic' AS source,
                         EXTRACT(EPOCH FROM (a.finished_at - a.started_at)) * 1000 AS duration_ms
                  FROM ai_execution_manifests m
                  JOIN ai_execution_attempts a ON a.id = m.attempt_id
                  WHERE m.kind = 'skill' AND m.content_hash IS NOT NULL
                    AND NOT EXISTS (
                      SELECT 1 FROM ai_skill_invocations i2
                      WHERE i2.attempt_id = a.id AND i2.skill_name = m.name)
                ) t
                GROUP BY name, hash
                ORDER BY invocations DESC
                LIMIT 50
                """)
            cols = [d[0] for d in cur.description]
            items = [dict(zip(cols, r)) for r in cur.fetchall()]
            for it in items:
                inv = it['invocations'] or 0
                it['completion_rate'] = round(it['completed'] / inv, 2) if inv else None
                it['failure_rate'] = round(it['failed'] / inv, 2) if inv else None
                it['sample_size'] = inv
            cur.execute(
                """
                SELECT step_id,
                       count(*)                                                 AS total,
                       count(*) FILTER (WHERE status = 'completed_confirmed')   AS confirmed,
                       count(*) FILTER (WHERE status = 'missing')               AS missing,
                       count(*) FILTER (WHERE status = 'failed')                AS failed
                FROM ai_execution_step_results
                GROUP BY step_id
                ORDER BY total DESC
                LIMIT 20
                """)
            scols = [d[0] for d in cur.description]
            step_stats = [dict(zip(scols, r)) for r in cur.fetchall()]
    return jsonify({'skills': items, 'stepStats': step_stats})


# ── SkillOpt 任务拟合（task-fit）：结果列表/明细/重算 + 定义版本时间线 ─────

def _fit_camel(r: dict, with_steps: bool = False) -> dict:
    """ai_skill_fit_results 行 → API 契约（camelCase）。明细额外带
    perStep/diagnosis；列表不带（负载考虑，步骤详情点开明细再看）。
    id 是结果行主键，偏差诊断端点按它定位。"""
    out = {
        'id': r.get('id'),
        'attemptId': r.get('attempt_id'),
        'sessionId': r.get('session_id'),
        'agent': r.get('effective_agent'),
        'defKind': r.get('def_kind'),
        'defName': r.get('def_name'),
        'defHash': r.get('def_hash'),
        'stepsTotal': r.get('steps_total'),
        'stepsHit': r.get('steps_hit'),
        'score': r.get('score'),
        'status': r.get('status'),
        'computedAt': r['computed_at'].isoformat()
        if r.get('computed_at') else None,
    }
    if with_steps:
        out['perStep'] = r.get('per_step') or []
        out['diagnosis'] = r.get('diagnosis')
    return out


@ai_execution_admin_bp.get('/skill-fit')
@require_permission('admin.ai_chat_admin')
def list_skill_fits():
    """任务拟合结果列表（computed_at 倒序；?sessionId/?defKind/?defName 过滤，limit 默认 50）。"""
    from db import get_db
    try:
        limit = min(max(int(request.args.get('limit') or 50), 1), 200)
    except (TypeError, ValueError):
        limit = 50
    session_id = (request.args.get('sessionId') or '').strip() or None
    def_kind = (request.args.get('defKind') or '').strip() or None
    def_name = (request.args.get('defName') or '').strip() or None
    sql = ("SELECT r.id, r.attempt_id, r.session_id, r.def_kind, r.def_name, r.def_hash, "
           "       r.steps_total, r.steps_hit, r.score, r.status, r.computed_at, "
           "       a.effective_agent "
           "FROM ai_skill_fit_results r "
           "LEFT JOIN ai_execution_attempts a ON a.id = r.attempt_id")
    conds: list = []
    params: list = []
    if session_id:
        conds.append("r.session_id = %s")
        params.append(session_id)
    if def_kind:
        conds.append("r.def_kind = %s")
        params.append(def_kind)
    if def_name:
        conds.append("r.def_name = %s")
        params.append(def_name)
    if conds:
        sql += " WHERE " + " AND ".join(conds)
    sql += " ORDER BY r.computed_at DESC LIMIT %s"
    params.append(limit)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, params)
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    return jsonify({'fits': [_fit_camel(r) for r in rows]})


@ai_execution_admin_bp.get('/skill-fit/definition-summary')
@require_permission('admin.ai_chat_admin')
def skill_fit_definition_summary():
    """左栏定义清单 + 概览指标（页面重设计 spec §9.3）。

    清单 = ai_skill_def_versions ∪ ai_skill_fit_results 的 (def_kind,
    def_name) 并集——从未跑过任务的新定义也出现在左栏，否则「生成步骤」
    入口不可达（旧版本对比区可达，不能回归）。指标与 /skill-def-versions
    同口径：fitRate = fit 状态行占比（分母只计有拟合结果的任务）。"""
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT d.def_kind, d.def_name,
                       COALESCE(t.tasks, 0)          AS tasks,
                       COALESCE(t.fit_tasks, 0)      AS fit_tasks,
                       COALESCE(t.partial_tasks, 0)  AS partial_tasks,
                       COALESCE(t.diverged_tasks, 0) AS diverged_tasks,
                       COALESCE(t.no_steps_tasks, 0) AS no_steps_tasks,
                       COALESCE(t.score_sum, 0)      AS score_sum,
                       d.versions                    AS versions,
                       lv.version_label              AS latest_label,
                       lv.content_hash               AS latest_hash,
                       t.last_activity               AS last_activity,
                       ls.latest_status              AS latest_status
                FROM (
                  SELECT u.def_kind, u.def_name, max(u.versions) AS versions
                  FROM (
                    SELECT def_kind, def_name,
                           count(DISTINCT content_hash) AS versions
                    FROM ai_skill_def_versions
                    GROUP BY def_kind, def_name
                    UNION ALL
                    SELECT def_kind, def_name, 0 AS versions
                    FROM ai_skill_fit_results
                    GROUP BY def_kind, def_name
                  ) u GROUP BY u.def_kind, u.def_name
                ) d
                LEFT JOIN (
                  SELECT def_kind, def_name,
                         count(*)                                     AS tasks,
                         count(*) FILTER (WHERE status = 'fit')       AS fit_tasks,
                         count(*) FILTER (WHERE status = 'partial')   AS partial_tasks,
                         count(*) FILTER (WHERE status = 'diverged')  AS diverged_tasks,
                         count(*) FILTER (WHERE status = 'no_steps')  AS no_steps_tasks,
                         sum(score)                                   AS score_sum,
                         max(computed_at)                             AS last_activity
                  FROM ai_skill_fit_results
                  GROUP BY def_kind, def_name
                ) t ON t.def_kind = d.def_kind AND t.def_name = d.def_name
                 LEFT JOIN LATERAL (
                   SELECT v.version_label, v.content_hash
                   FROM ai_skill_def_versions v
                   WHERE v.def_kind = d.def_kind AND v.def_name = d.def_name
                   ORDER BY v.first_seen_at DESC LIMIT 1
                 ) lv ON true
                 LEFT JOIN LATERAL (
                   SELECT r.status AS latest_status
                   FROM ai_skill_fit_results r
                   WHERE r.def_kind = d.def_kind AND r.def_name = d.def_name
                   ORDER BY r.computed_at DESC LIMIT 1
                 ) ls ON true
                 """)
            cols = [c[0] for c in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    defs = []
    for r in rows:
        tasks = r['tasks'] or 0
        defs.append({
            'defKind': r['def_kind'], 'defName': r['def_name'],
            'tasks': tasks,
            'fitRate': round(r['fit_tasks'] / tasks, 4) if tasks else None,
            'avgScore': round(r['score_sum'] / tasks, 1) if tasks else None,
            'partialCount': r['partial_tasks'],
            'divergedCount': r['diverged_tasks'],
            'noStepsCount': r['no_steps_tasks'],
            'latestStatus': r['latest_status'],
            'versions': r['versions'] or 0,
            'latestLabel': r['latest_label'],
            'latestHash': r['latest_hash'],
            'lastActivity': r['last_activity'].isoformat() if r['last_activity'] else None,
        })
    # 最近活动倒序；无活动的（'' 排最后）按名称补充排序
    defs.sort(key=lambda x: (x['lastActivity'] or '', x['defName']), reverse=True)
    return jsonify({'definitions': defs})


@ai_execution_admin_bp.get('/skill-fit/<attempt_id>')
@require_permission('admin.ai_chat_admin')
def skill_fit_detail(attempt_id):
    """单 attempt 的拟合明细（含 perStep/diagnosis）；无任何结果行 → 404。

    附带子代理层拟合子条目（spec §10 非目标④转正，2026-10-01）：该会话
    名下 source_type='subagent' 的 attempt 若也有拟合结果，按层附在
    `subagentFits`——父层不合并子层数据（各层独立判定），只是同视图呈现。"""
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT r.id, r.attempt_id, r.session_id, r.def_kind, r.def_name, "
                "       r.def_hash, r.steps_total, r.steps_hit, r.score, r.status, "
                "       r.per_step, r.diagnosis, r.computed_at, a.effective_agent "
                "FROM ai_skill_fit_results r "
                "LEFT JOIN ai_execution_attempts a ON a.id = r.attempt_id "
                "WHERE r.attempt_id = %s "
                "ORDER BY r.def_kind, r.def_name", (attempt_id,))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
            if rows:
                # 子代理层：该会话（或其批子会话）名下 subagent attempt 的拟合。
                # session 锚定：取本组任一行的 session_id（同 attempt 同会话）。
                anchor_session = rows[0]['session_id']
                cur.execute(
                    """
                    SELECT r.id, r.attempt_id, r.session_id, r.def_kind, r.def_name,
                           r.def_hash, r.steps_total, r.steps_hit, r.score, r.status,
                           r.per_step, r.computed_at, a.effective_agent,
                           st.agent AS subtask_agent
                    FROM ai_skill_fit_results r
                    JOIN ai_execution_attempts a ON a.id = r.attempt_id
                    LEFT JOIN ai_chat_subtasks st
                      ON st.root_session_id = r.session_id
                     AND st.id = a.source_id
                    WHERE a.source_type = 'subagent'
                      AND a.parent_attempt_id = %s
                    ORDER BY r.def_name
                    """, (attempt_id,))
                scols = [d[0] for d in cur.description]
                sub_rows = [dict(zip(scols, r)) for r in cur.fetchall()]
            else:
                sub_rows = []
    if not rows:
        return jsonify({'error': '该 attempt 无拟合结果'}), 404
    resp = {'fits': [_fit_camel(r, with_steps=True) for r in rows]}
    if sub_rows:
        resp['subagentFits'] = [
            {**_fit_camel(r, with_steps=True),
             'subtaskAgent': r.get('subtask_agent')}
            for r in sub_rows]
    return jsonify(resp)


@ai_execution_admin_bp.post('/skill-fit/<attempt_id>/recompute')
@require_permission('admin.ai_chat_admin')
def skill_fit_recompute(attempt_id):
    """幂等重算：委托 ai.skills.skill_fit.compute_attempt_fit，结果行按
    (attempt_id, def_name) upsert（唯一索引 uq_skill_fit_attempt_def），
    重复调用行数不膨胀，结果以最后一次为准。"""
    from db import get_db
    from ai.skills import skill_fit as skill_fit
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT 1 FROM ai_execution_attempts WHERE id = %s",
                        (attempt_id,))
            if not cur.fetchone():
                return jsonify({'error': 'attempt 不存在'}), 404
    results = skill_fit.compute_attempt_fit(attempt_id)
    return jsonify({'fits': [_fit_camel(r, with_steps=True) for r in results]})


@ai_execution_admin_bp.get('/skill-def-versions')
@require_permission('admin.ai_chat_admin')
def list_skill_def_versions():
    """定义版本时间线：按 (def_kind, def_name, content_hash) 聚合拟合指标。

    版本行 LEFT JOIN 拟合聚合——无拟合结果的版本也出现在时间线
    （tasks=0，avgScore/fitRate 为 null，COALESCE 兜底）；fitRate = 状态为
    fit 的任务占比（分母只计有拟合结果的任务）；partialCount/divergedCount
    为该版本的偏离分布（spec §7 binding）。"""
    from db import get_db
    def_kind = (request.args.get('defKind') or '').strip() or None
    def_name = (request.args.get('defName') or '').strip() or None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT v.id, v.def_kind, v.def_name, v.content_hash,
                       v.version_label, v.note, v.first_seen_at,
                       v.content IS NOT NULL                AS archived,
                       v.content_captured_at,
                       COALESCE(t.tasks, 0)          AS tasks,
                       COALESCE(t.fit_tasks, 0)      AS fit_tasks,
                       COALESCE(t.partial_tasks, 0)  AS partial_tasks,
                       COALESCE(t.diverged_tasks, 0) AS diverged_tasks,
                       COALESCE(t.score_sum, 0)      AS score_sum
                FROM ai_skill_def_versions v
                LEFT JOIN (
                  SELECT def_kind, def_name, def_hash AS content_hash,
                         count(*)                                  AS tasks,
                         count(*) FILTER (WHERE status = 'fit')     AS fit_tasks,
                         count(*) FILTER (WHERE status = 'partial') AS partial_tasks,
                         count(*) FILTER (WHERE status = 'diverged') AS diverged_tasks,
                         sum(score)                                 AS score_sum
                  FROM ai_skill_fit_results
                  GROUP BY def_kind, def_name, def_hash
                ) t
                  ON t.def_kind = v.def_kind
                 AND t.def_name = v.def_name
                 AND t.content_hash = v.content_hash
                WHERE (%s IS NULL OR v.def_kind = %s)
                  AND (%s IS NULL OR v.def_name = %s)
                ORDER BY v.def_name, v.first_seen_at
                """, (def_kind, def_kind, def_name, def_name))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    versions = []
    for r in rows:
        tasks = r['tasks'] or 0
        versions.append({
            'id': r['id'],
            'defKind': r['def_kind'],
            'defName': r['def_name'],
            'contentHash': r['content_hash'],
            'versionLabel': r['version_label'],
            'note': r['note'],
            'firstSeenAt': r['first_seen_at'].isoformat()
            if r.get('first_seen_at') else None,
            'tasks': tasks,
            'avgScore': round(r['score_sum'] / tasks, 1) if tasks else None,
            'fitRate': round(r['fit_tasks'] / tasks, 4) if tasks else None,
            'partialCount': r['partial_tasks'],
            'divergedCount': r['diverged_tasks'],
            'archived': r.get('archived') or False,
            'contentCapturedAt': r['content_captured_at'].isoformat()
            if r.get('content_captured_at') else None,
        })
    return jsonify({'versions': versions})


@ai_execution_admin_bp.get('/skill-def-versions/compare')
@require_permission('admin.ai_chat_admin')
def compare_skill_def_versions():
    """两版本 unified diff（spec §5）：fromId/toId 须属同一定义且均已归档。
    服务端 difflib 生成（标准库），前端按行着色渲染，不引 diff 依赖。"""
    import difflib
    from_id = (request.args.get('fromId') or '').strip()
    to_id = (request.args.get('toId') or '').strip()
    if not from_id or not to_id:
        return jsonify({'error': 'fromId/toId 必填'}), 400
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, def_kind, def_name, content_hash, version_label, "
                "       content, content_captured_at "
                "FROM ai_skill_def_versions WHERE id IN (%s, %s)",
                (from_id, to_id))
            cols = [d[0] for d in cur.description]
            rows = {r['id']: r
                    for r in (dict(zip(cols, x)) for x in cur.fetchall())}
    src, dst = rows.get(from_id), rows.get(to_id)
    if not src or not dst:
        return jsonify({'error': '版本不存在'}), 404
    if (src['def_kind'], src['def_name']) != (dst['def_kind'], dst['def_name']):
        return jsonify({'error': '两个版本不属于同一定义'}), 400
    if src['content'] is None or dst['content'] is None:
        return jsonify({'error': '版本未归档'}), 400
    diff = '\n'.join(difflib.unified_diff(
        src['content'].splitlines(), dst['content'].splitlines(),
        fromfile=f"{src['def_name']}@{(src['content_hash'] or '')[:12]}",
        tofile=f"{dst['def_name']}@{(dst['content_hash'] or '')[:12]}",
        lineterm=''))

    def _meta(r):
        return {'id': r['id'], 'defName': r['def_name'],
                'contentHash': r['content_hash'],
                'versionLabel': r['version_label'],
                'contentCapturedAt': r['content_captured_at'].isoformat()
                if r['content_captured_at'] else None}

    return jsonify({'from': _meta(src), 'to': _meta(dst), 'diff': diff})


@ai_execution_admin_bp.get('/skill-def-versions/<version_id>/content')
@require_permission('admin.ai_chat_admin')
def get_skill_def_version_content(version_id):
    """版本正文预览（spec §5）。不存在 404；未归档（content 为 NULL）400。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, def_kind, def_name, content_hash, version_label, "
                "       content, content_captured_at "
                "FROM ai_skill_def_versions WHERE id = %s", (version_id,))
            row = cur.fetchone()
    if not row:
        return jsonify({'error': '版本不存在'}), 404
    cols = ['id', 'def_kind', 'def_name', 'content_hash', 'version_label',
            'content', 'content_captured_at']
    r = dict(zip(cols, row))
    if r['content'] is None:
        return jsonify({'error': '版本未归档'}), 400
    return jsonify({
        'id': r['id'], 'defKind': r['def_kind'], 'defName': r['def_name'],
        'contentHash': r['content_hash'], 'versionLabel': r['version_label'],
        'contentCapturedAt': r['content_captured_at'].isoformat()
        if r['content_captured_at'] else None,
        'content': r['content'],
    })


@ai_execution_admin_bp.patch('/skill-def-versions/<version_id>')
@require_permission('admin.ai_chat_admin')
def patch_skill_def_version(version_id):
    """版本可读化标注（versionLabel/note）。显式传 null 可清空对应字段，
    未提供的字段保持不变。"""
    from db import get_db
    body = request.get_json(silent=True) or {}
    sets, params = [], []
    if 'versionLabel' in body:
        sets.append("version_label = %s")
        params.append(body.get('versionLabel'))
    if 'note' in body:
        sets.append("note = %s")
        params.append(body.get('note'))
    if not sets:
        return jsonify({'error': 'versionLabel/note 至少提供一项'}), 400
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_skill_def_versions SET " + ', '.join(sets) +
                " WHERE id = %s", (*params, version_id))
            updated = cur.rowcount
        conn.commit()
    if not updated:
        return jsonify({'error': '版本不存在'}), 404
    log_operation('update', 'ai_skill_def_versions', version_id, None,
                  'SkillOpt 定义版本标注')
    return jsonify({'ok': True})


@ai_execution_admin_bp.post('/skill-def-versions/<version_id>/rollback')
@require_permission('admin.ai_chat_admin')
def rollback_skill_def_version(version_id):
    """回滚到归档版本（spec §4.4/§5）：归档正文按 bytes 原样写回该定义
    最新 manifest 记录的文件路径。写回内容 sha256 == content_hash，下次
    扫描注册时 UNIQUE 命中同一版本行——时间线不产生虚假回滚版本，回滚
    动作本身经 log_operation 留痕。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT def_kind, def_name, content_hash, content "
                "FROM ai_skill_def_versions WHERE id = %s", (version_id,))
            row = cur.fetchone()
            if not row:
                return jsonify({'error': '版本不存在'}), 404
            def_kind, def_name, content_hash, content = row
            if content is None or not content_hash:
                return jsonify({'error': '版本未归档'}), 400
            cur.execute(
                "SELECT path FROM ai_execution_manifests "
                "WHERE kind = %s AND name = %s "
                "  AND path IS NOT NULL AND path <> '' "
                "ORDER BY created_at DESC LIMIT 1", (def_kind, def_name))
            mrow = cur.fetchone()
        conn.commit()
    if not mrow or not mrow[0]:
        return jsonify({'error': '无法定位定义文件'}), 404
    path = mrow[0]
    if not _path_in_allowed_roots(path):
        return jsonify({'error': 'path escapes allowed roots'}), 400
    try:
        with open(path, 'wb') as f:
            f.write(content.encode('utf-8'))
    except OSError as e:
        return jsonify({'error': f'定义文件写入失败: {e}'}), 500
    log_operation('update', 'ai_skill_def_versions', version_id, def_name,
                  'SkillOpt 定义版本回滚')
    # 终审必修④：回滚后基线语义——基于「被回滚掉的内容」的未决候选全部
    # 过期（base hash ≠ 回滚目标 hash）；以回滚目标为基的候选保留
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_skill_candidates SET status='expired', decided_at=NOW() "
                "WHERE def_kind=%s AND def_name=%s AND status IN ('pending','validated') "
                "  AND base_content_hash <> %s",
                (def_kind, def_name, content_hash))
        conn.commit()
    return jsonify({'ok': True, 'path': path, 'contentHash': content_hash})


@ai_execution_admin_bp.get('/skill-def-patterns')
@require_permission('admin.ai_chat_admin')
def skill_def_patterns():
    """跨版本偏离原因深度聚合（spec §10 非目标①转正）：按 (def_kind,
    def_name, per_step->>id) 聚合全部历史拟合的步骤级 miss/out_of_order——
    「同一处定义缺陷在多少任务、哪些版本反复出现」的优先级排序。
    versionHashes 为该步骤 id 出现过的版本短 hash 列表（去重，展示用截断）。"""
    from db import get_db
    def_kind = (request.args.get('defKind') or '').strip() or None
    def_name = (request.args.get('defName') or '').strip() or None
    limit = min(max(int(request.args.get('limit', 50) or 50), 1), 200)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                SELECT f.def_kind, f.def_name,
                       p->>'id'                                  AS step_id,
                       count(*)                                  AS miss_tasks,
                       count(DISTINCT f.def_hash)                AS versions_affected,
                       round(avg(f.score))                       AS avg_score,
                       array_agg(DISTINCT COALESCE(f.def_hash, '')) FILTER (
                         WHERE f.def_hash IS NOT NULL AND f.def_hash <> ''
                       )                                        AS hashes,
                       max(f.computed_at)                        AS last_seen
                FROM ai_skill_fit_results f
                CROSS JOIN LATERAL jsonb_array_elements(f.per_step) p
                WHERE f.status IN ('partial', 'diverged')
                  AND p->>'status' IN ('miss', 'out_of_order')
                  AND (%s IS NULL OR f.def_kind = %s)
                  AND (%s IS NULL OR f.def_name = %s)
                GROUP BY f.def_kind, f.def_name, p->>'id'
                ORDER BY miss_tasks DESC, versions_affected DESC, last_seen DESC
                LIMIT %s
                """, (def_kind, def_kind, def_name, def_name, limit))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    patterns = []
    for r in rows:
        hashes = r.get('hashes') or []
        patterns.append({
            'defKind': r['def_kind'],
            'defName': r['def_name'],
            'stepId': r['step_id'],
            'missTasks': r['miss_tasks'],
            'versionsAffected': r['versions_affected'],
            'versionHashes': [h[:12] for h in hashes][:5],
            'avgScore': r['avg_score'],
            'lastSeenAt': r['last_seen'].isoformat() if r['last_seen'] else None,
        })
    return jsonify({'patterns': patterns})


# ── SkillOpt 任务拟合 AI 能力层：步骤生成 / 回写 / 偏差诊断（§5/§5b） ─────

def _path_in_allowed_roots(path: str) -> bool:
    """SkillOpt 定义文件路径 confinement（终审 Fix 3）：path realpath 归一后
    必须落在允许根内（AI 工作区根 / 平台全局技能根——后者是前者子目录，
    显式并列以容忍二者将来分体部署 / OpenCode 受管技能根，系统技能的
    SKILL.md 就在那里，2026-10-11 起纳入）。参照 ai/skills/global_skills.py
    read_skill_file 的 normpath+commonpath 模式——commonpath 相等比较
    （优于 startswith 前缀碰撞），跨盘符等无法比较的情形一律视为逃逸。"""
    from config import AI_WORKSPACE_ROOT
    from ai.skills.global_skills import global_skills_root
    from ai.opencode.opencode_global import skill_roots
    roots = {os.path.realpath(AI_WORKSPACE_ROOT),
             os.path.realpath(global_skills_root(AI_WORKSPACE_ROOT))}
    roots.update(os.path.realpath(r) for r in skill_roots())
    real = os.path.realpath(path)
    for root in roots:
        try:
            if os.path.commonpath([root, real]) == root:
                return True
        except ValueError:            # Windows 跨盘符等：无法共根 → 逃逸
            continue
    return False


@ai_execution_admin_bp.post('/skill-def-steps/resolve')
@require_permission('admin.ai_chat_admin')
def skill_def_steps_resolve():
    """按 (kind, name[, contentHash]) 自动定位定义文件路径（生成器预填用）：
    最新注入记录优先、hash 一致者优先、文件须仍存在（ai.skills.skill_fit
    .resolve_definition_path）。无可用记录 404——前端回落为手动填路径。
    路径 confinement 由 generate/apply 在读取/写盘前执行，与手输一致。"""
    from ai.skills.skill_fit import resolve_definition_path
    body = request.get_json(silent=True) or {}
    kind = (body.get('kind') or '').strip()
    name = (body.get('name') or '').strip()
    if not kind or not name:
        return jsonify({'error': 'kind 和 name 必填'}), 400
    resolved = resolve_definition_path(kind, name,
                                       (body.get('contentHash') or '').strip() or None)
    if not resolved:
        return jsonify({'error': f'未找到「{name}」仍存在的历史注入记录'}), 404
    return jsonify(resolved)


@ai_execution_admin_bp.post('/skill-def-steps/generate')
@require_permission('admin.ai_chat_admin')
def skill_def_steps_generate():
    """AI 生成 fit.steps 草案：body {kind, path} 或 {kind, name,
    contentHash?}——后者由最新 manifest 注入记录自动定位路径（hash 一致
    优先），免去用户手输绝对路径。path 逃出允许根 400；定位/读文件失败
    404；AI 失败 502。响应附 path/source（定位来源），前端可回填输入框。"""
    from ai.skills import skill_fit_ai as skill_fit_ai
    from ai.skills.skill_fit import resolve_definition_path
    body = request.get_json(silent=True) or {}
    kind = (body.get('kind') or '').strip()
    path = (body.get('path') or '').strip()
    resolved = None
    if not path:
        name = (body.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'path 或 name 至少提供一项'}), 400
        resolved = resolve_definition_path(
            kind, name, (body.get('contentHash') or '').strip() or None)
        if not resolved:
            return jsonify({'error': f'未找到「{name}」仍存在的历史注入记录，'
                                     '请手动填写定义路径'}), 404
        path = resolved['path']
    if not _path_in_allowed_roots(path):
        return jsonify({'error': 'path escapes allowed roots'}), 400
    try:
        with open(path, encoding='utf-8', errors='replace') as f:
            text = f.read()
    except (OSError, ValueError) as e:
        return jsonify({'error': f'定义文件读取失败: {e}'}), 404
    try:
        steps = skill_fit_ai.generate_steps(text)
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 502
    log_operation('create', 'ai_skill_def_steps', path, kind or body.get('kind'),
                  'SkillOpt AI 生成 fit.steps 草案（产生 LLM 调用成本）')
    return jsonify({'steps': steps, 'path': path,
                    'source': (resolved or {}).get('source')})


@ai_execution_admin_bp.post('/skill-def-steps/apply')
@require_permission('admin.ai_chat_admin')
def skill_def_steps_apply():
    """回写 fit.steps 到定义文件：body {path, steps, versionLabel?} 或
    {name, steps, contentHash?, versionLabel?}（name 走 manifest 自动定位）。
    path 逃出允许根 400；apply 前对每个 args_pattern 跑 validate_pg_regex，
    非法 400 且不写文件；文件不存在/定位失败 404。写盘成功后按落盘内容
    登记定义版本并归档正文（spec §4.2）：bytes 回读保证 hash 与正文自洽，
    默认 label「AI步骤优化 <YYYY-MM-DD>」，body.versionLabel 可覆盖。"""
    from ai.skills import skill_fit_ai as skill_fit_ai
    from ai.skills.skill_fit import register_def_version, resolve_definition_path
    body = request.get_json(silent=True) or {}
    kind = (body.get('kind') or '').strip()
    path = (body.get('path') or '').strip()
    if not path:
        name = (body.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'path 或 name 至少提供一项'}), 400
        resolved = resolve_definition_path(
            kind, name, (body.get('contentHash') or '').strip() or None)
        if not resolved:
            return jsonify({'error': f'未找到「{name}」仍存在的历史注入记录，'
                                     '请手动填写定义路径'}), 404
        path = resolved['path']
    steps = body.get('steps')
    if not path or not isinstance(steps, list):
        return jsonify({'error': 'path 必填，steps 必须是数组'}), 400
    if not _path_in_allowed_roots(path):
        return jsonify({'error': 'path escapes allowed roots'}), 400
    if not os.path.isfile(path):
        return jsonify({'error': '定义文件不存在'}), 404
    try:
        out_path = skill_fit_ai.apply_steps(path, steps)
    except FileNotFoundError as e:
        return jsonify({'error': f'定义文件不存在: {e}'}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    # 版本登记（spec §4.2）：bytes 回读一次，sha256 与刚落盘内容自洽
    with open(out_path, 'rb') as f:
        raw = f.read()
    chash = hashlib.sha256(raw).hexdigest()
    if os.path.basename(out_path) == 'SKILL.md':
        def_kind, def_name = 'skill', os.path.basename(os.path.dirname(out_path))
    else:
        def_kind = 'agent'
        def_name = os.path.splitext(os.path.basename(out_path))[0]
    label = (body.get('versionLabel') or '').strip() or \
        f'AI步骤优化 {datetime.now():%Y-%m-%d}'
    with get_db() as conn:
        with conn.cursor() as cur:
            register_def_version(cur, def_kind, def_name, chash,
                                 content=raw.decode('utf-8'))
            cur.execute("UPDATE ai_skill_def_versions SET version_label = %s "
                        "WHERE def_kind = %s AND def_name = %s "
                        "AND content_hash = %s",
                        (label, def_kind, def_name, chash))
            expire_candidates_for_def(cur, def_kind, def_name)
        conn.commit()
    log_operation('update', 'ai_skill_def_steps', out_path, None,
                  'SkillOpt 回写 fit.steps 到定义文件')
    return jsonify({'path': out_path})


@ai_execution_admin_bp.post('/skill-def-steps/preview')
@require_permission('admin.ai_chat_admin')
def skill_def_steps_preview():
    """步骤试算预览（spec §5）：建议 steps 对历史 attempt 的实际轨迹做
    贪心匹配，返回 per_step/steps_total/steps_hit/score/status——纯试算
    不落库。steps 非法（缺 id/expect 非数组）400；attempt 不存在 404。"""
    from ai.skills import skill_fit_ai as skill_fit_ai
    body = request.get_json(silent=True) or {}
    attempt_id = (body.get('attemptId') or '').strip()
    steps = body.get('steps')
    if not attempt_id or not isinstance(steps, list):
        return jsonify({'error': 'attemptId 必填，steps 必须是数组'}), 400
    try:
        preview = skill_fit_ai.preview_steps(steps, attempt_id)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except LookupError as e:
        return jsonify({'error': str(e)}), 404
    return jsonify({'preview': preview})


@ai_execution_admin_bp.post('/skill-fit/<result_id>/diagnose')
@require_permission('admin.ai_chat_admin')
def skill_fit_diagnose(result_id):
    """偏差诊断（手动触发，§5b）：partial/diverged 结果行 → 结构化诊断
    {cause, suggestions[], revised_steps} 写入 diagnosis 列；
    (result_id, def_hash, 轨迹签名) 进程内缓存，同签名重复点击不再打 LLM。
    结果行不存在 404；非 partial/diverged 400；AI 失败 502。"""
    from ai.skills import skill_fit_ai as skill_fit_ai
    try:
        diagnosis = skill_fit_ai.diagnose_result(result_id)
    except LookupError as e:
        return jsonify({'error': str(e)}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 502
    log_operation('create', 'ai_skill_fit_diagnosis', result_id, None,
                  'SkillOpt 偏差诊断（产生 LLM 调用成本）')
    return jsonify({'diagnosis': diagnosis})


# ── 任务性能分析（spec 2026-10-09 §4）────────────────────────────

@ai_execution_admin_bp.get('/perf/overview')
@require_permission('admin.ai_chat_admin')
def perf_overview():
    from db import get_db
    from ai.batch.perf import definition_overview
    return jsonify({'defs': definition_overview(get_db)})


@ai_execution_admin_bp.get('/perf/defs/<kind>/<name>/tasks')
@require_permission('admin.ai_chat_admin')
def perf_def_tasks(kind, name):
    from db import get_db
    from ai.batch.perf import list_definition_tasks
    try:
        limit = min(max(int(request.args.get('limit') or 50), 1), 200)
    except (TypeError, ValueError):
        limit = 50
    return jsonify({'tasks': list_definition_tasks(get_db, kind, name, limit)})


@ai_execution_admin_bp.get('/perf/defs/<kind>/<name>/cause-distribution')
@require_permission('admin.ai_chat_admin')
def perf_def_cause_distribution(kind, name):
    """定义级慢因分布：四段覆盖加总 + 主导慢因计数 + 逐任务归属（点击筛选）。"""
    from db import get_db
    from ai.batch.perf import definition_cause_distribution
    try:
        limit = min(max(int(request.args.get('limit') or 200), 1), 200)
    except (TypeError, ValueError):
        limit = 200
    return jsonify(definition_cause_distribution(get_db, kind, name, limit))


@ai_execution_admin_bp.get('/perf/attempts/<aid>')
@require_permission('admin.ai_chat_admin')
def perf_attempt(aid):
    from db import get_db
    from ai.batch.perf import attempt_payload
    # 装配抽到 perf_analysis.attempt_payload（2026-10-15）：批任务子会话
    # 性能报告入口共用同一响应形状，两处不再分叉。
    payload = attempt_payload(get_db, aid)
    if payload is None:
        return jsonify({'error': 'attempt not found'}), 404
    return jsonify(payload)


@ai_execution_admin_bp.post('/perf/attempts/<aid>/reconcile-task-durations')
@require_permission('admin.ai_chat_admin')
def perf_reconcile_task_durations(aid):
    """存量 task 行时长对账（2026-10-12）：时长采集上线前落账的「开子代理」
    行 started_at/duration_ms 恒 NULL（会话终态后无新轮询、upsert 永不刷新）
    ——性能分解等待段画不出来。从 OC REST 重取消息走同一条 upsert 补齐。
    会话已删/OC 不可达返回 skipped，不报错。"""
    from db import get_db
    from ai.batch.ledger import reconcile_task_durations
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT session_id FROM ai_execution_attempts WHERE id = %s",
                        (aid,))
            row = cur.fetchone()
    if not row:
        return jsonify({'error': 'attempt not found'}), 404
    result = reconcile_task_durations(row[0])
    if result.get('status') == 'ok':
        log_operation('update', 'agent_tool_calls', aid, None,
                      '性能分析对账：补齐 task 行时长')
    return jsonify(result)


@ai_execution_admin_bp.get('/perf/attempts/<aid>/diagnosis')
@require_permission('admin.ai_chat_admin')
def perf_attempt_diagnosis(aid):
    from db import get_db
    from ai.batch.perf import (load_attempt_metrics, diagnose,
                                         definition_p50, _def_of_attempt)
    m = load_attempt_metrics(get_db, aid)
    if not m:
        return jsonify({'error': 'attempt not found'}), 404
    # 同定义 P50 做对照：定向单查询取该定义 P50（manifests 里该 attempt 的
    # 第一个 skill/agent），不再触发全量概览重算（D×200×2-3 查询）
    peer_p50 = None
    dk, dn = _def_of_attempt(get_db, aid)
    if dk and dn:
        peer_p50 = definition_p50(get_db, dk, dn)
    return jsonify({'diagnoses': diagnose(m, peer_p50)})


@ai_execution_admin_bp.get('/perf/slow-tasks')
@require_permission('admin.ai_chat_admin')
def perf_slow_tasks():
    from db import get_db
    from ai.batch.perf import list_slow_tasks
    try:
        limit = min(max(int(request.args.get('limit') or 10), 1), 50)
    except (TypeError, ValueError):
        limit = 10
    return jsonify({'tasks': list_slow_tasks(get_db, limit)})


# ── O1 统一运行诊断（spec 2026-10-26-agent-self-evolution-design §3.3）──

@ai_execution_admin_bp.post('/attempts/<attempt_id>/run-diagnosis')
@require_permission('admin.ai_chat_admin')
def run_diagnosis_generate(attempt_id):
    from ai.batch.run_diagnosis import build_run_diagnosis
    d = build_run_diagnosis(attempt_id)
    if d is None:
        return jsonify({'error': 'attempt 不存在'}), 404
    log_operation('create', 'ai_run_diagnoses', attempt_id, None,
                  '运行诊断生成（O1 确定性聚合）')
    return jsonify(d), 201


@ai_execution_admin_bp.get('/attempts/<attempt_id>/run-diagnosis')
@require_permission('admin.ai_chat_admin')
def run_diagnosis_get(attempt_id):
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, attempt_id, root_session_id, overall, dimensions, "
                "       generator_version, created_at "
                "FROM ai_run_diagnoses WHERE attempt_id = %s "
                "ORDER BY generator_version DESC, created_at DESC LIMIT 1",
                (attempt_id,))
            row = cur.fetchone()
    if not row:
        return jsonify({'error': '尚未生成诊断'}), 404
    return jsonify({'id': row[0], 'attemptId': row[1],
                    'rootSessionId': row[2], 'overall': row[3],
                    'dimensions': row[4], 'generatorVersion': row[5],
                    'createdAt': row[6].isoformat() if row[6] else None})


@ai_execution_admin_bp.get('/run-diagnoses')
@require_permission('admin.ai_chat_admin')
def run_diagnoses_list():
    from db import get_db
    root = (request.args.get('rootSessionId') or '').strip()
    if not root:
        return jsonify({'error': 'rootSessionId 必填'}), 400
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, attempt_id, overall, created_at "
                "FROM ai_run_diagnoses WHERE root_session_id = %s "
                "ORDER BY created_at DESC LIMIT 100", (root,))
            items = [{'id': r[0], 'attemptId': r[1], 'overall': r[2],
                      'createdAt': r[3].isoformat() if r[3] else None}
                     for r in cur.fetchall()]
    return jsonify({'items': items})


# ── O2 技能进化候选区（spec 2026-10-26-agent-self-evolution-design §4）──

def _create_candidate_from_fit(cur, fit_result_id: str, body: dict) -> dict:
    """从拟合结果行 + 诊断 JSONB 建 pending 候选。edits/fallbackText 二选一：
    优先诊断里的 edits，body 可显式给 fallbackText 整块降级。R2 去重：
    同 (def, 基线, diff) 的未决候选唯一；R3：expect 收窄须 expectedRepair。"""
    import json as _json
    from ai.skills.skill_candidate_eval import apply_edits, structural_guard
    cur.execute(
        "SELECT def_kind, def_name, def_hash, diagnosis "
        "FROM ai_skill_fit_results WHERE id = %s", (fit_result_id,))
    row = cur.fetchone()
    if not row:
        raise LookupError('拟合结果行不存在')
    kind, name, def_hash, diag = row
    diag = diag if isinstance(diag, dict) else {}
    edits = body.get('edits')
    if edits is None:
        edits = diag.get('edits') or []
    fallback = (body.get('fallbackText') or '').strip() or None
    if not edits and not fallback:
        raise ValueError('诊断无 edits 且未提供 fallbackText——请先重新诊断'
                         '（最小 diff），或人工提供整块内容')
    if edits and fallback:
        raise ValueError('edits 与 fallbackText 二选一')
    edits_hash = None
    if edits:
        import hashlib as _hl
        cur.execute("SELECT content FROM ai_skill_def_versions "
                    "WHERE def_kind=%s AND def_name=%s AND content_hash=%s",
                    (kind, name, def_hash))
        base_row = cur.fetchone()
        if not base_row or not base_row[0]:
            raise ValueError('基线版本未归档正文，无法校验 diff'
                             '（先经 apply 路径归档一次）')
        new_text, err = apply_edits(base_row[0], edits)
        if err:
            raise ValueError(f'diff 校验失败: {err}')
        gerr = structural_guard(
            base_row[0], new_text,
            body.get('expectedRepair') or diag.get('expected_repair'))
        if gerr:
            raise ValueError(gerr)
        # R2 去重：同一 (def, 基线, diff) 的未决候选只允许存在一个
        edits_hash = _hl.sha256(_json.dumps(
            edits, sort_keys=True, ensure_ascii=False).encode()).hexdigest()
        cur.execute(
            "SELECT id FROM ai_skill_candidates "
            "WHERE def_kind=%s AND def_name=%s AND base_content_hash=%s "
            "  AND edits_hash=%s AND status IN ('pending','validated')",
            (kind, name, def_hash, edits_hash))
        dup = cur.fetchone()
        if dup:
            raise ValueError(f'重复候选: {dup[0]}')
    source = {
        'fitResultId': fit_result_id,
        'diagnosisCause': diag.get('cause'),
        'expectedRepair': body.get('expectedRepair')
                          or diag.get('expected_repair') or '',
        'possiblyHarmed': body.get('possiblyHarmed')
                          or diag.get('possibly_harmed') or [],
    }
    cid = 'cand_' + secrets.token_hex(6)
    cur.execute(
        """
        INSERT INTO ai_skill_candidates
            (id, def_kind, def_name, base_content_hash, edits, edits_hash,
             fallback_content, source, created_by)
        VALUES (%s, %s, %s, %s, %s::jsonb, %s, %s, %s::jsonb, 'fit-diagnose')
        """,
        (cid, kind, name, def_hash, _json.dumps(edits, ensure_ascii=False),
         edits_hash, fallback, _json.dumps(source, ensure_ascii=False)))
    return {'id': cid, 'defKind': kind, 'defName': name,
            'baseContentHash': def_hash, 'edits': edits,
            'fallbackContent': fallback, 'source': source, 'status': 'pending'}


def expire_candidates_for_def(cur, def_kind: str, def_name: str) -> None:
    """定义被其他路径推进（apply/rollback/promote）后，未决候选全部过期——
    base hash 不再是最新，继续放行会在 publish 时撞 409。"""
    cur.execute(
        "UPDATE ai_skill_candidates SET status='expired', decided_at=NOW() "
        "WHERE def_kind=%s AND def_name=%s AND status IN ('pending','validated')",
        (def_kind, def_name))


@ai_execution_admin_bp.post('/skill-candidates')
@require_permission('admin.ai_chat_admin')
def skill_candidate_create():
    body = request.get_json(silent=True) or {}
    fit_result_id = (body.get('fitResultId') or '').strip()
    if not fit_result_id:
        return jsonify({'error': 'fitResultId 必填'}), 400
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cand = _create_candidate_from_fit(cur, fit_result_id, body)
            conn.commit()
    except LookupError as e:
        return jsonify({'error': str(e)}), 404
    except ValueError as e:
        msg = str(e)
        if msg.startswith('重复候选: '):
            return jsonify({'error': msg,
                            'existingId': msg.split(': ', 1)[1]}), 409
        return jsonify({'error': msg}), 400
    log_operation('create', 'ai_skill_candidates', cand['id'],
                  f"{cand['defKind']}/{cand['defName']}", '技能候选创建（O2）')
    return jsonify({'candidate': cand}), 201


@ai_execution_admin_bp.get('/skill-candidates')
@require_permission('admin.ai_chat_admin')
def skill_candidate_list():
    conds, params = [], []
    for col, key in (('status', 'status'), ('def_kind', 'defKind'),
                     ('def_name', 'defName')):
        v = (request.args.get(key) or '').strip()
        if v:
            conds.append(f'{col} = %s')
            params.append(v)
    where = ('WHERE ' + ' AND '.join(conds)) if conds else ''
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, def_kind, def_name, base_content_hash, edits, "
                "       fallback_content, source, validation, status, created_at, "
                "       promoted_version_id "
                f"FROM ai_skill_candidates {where} "
                "ORDER BY created_at DESC LIMIT 100", params)
            items = [{
                'id': r[0], 'defKind': r[1], 'defName': r[2],
                'baseContentHash': r[3], 'edits': r[4],
                'fallbackContent': r[5], 'source': r[6], 'validation': r[7],
                'status': r[8],
                'createdAt': r[9].isoformat() if r[9] else None,
                'promotedVersionId': r[10],
            } for r in cur.fetchall()]
    return jsonify({'items': items})


@ai_execution_admin_bp.post('/skill-candidates/<cid>/validate')
@require_permission('admin.ai_chat_admin')
def skill_candidate_validate(cid):
    from ai.skills.skill_candidate_eval import run_validation
    try:
        v = run_validation(cid)
    except LookupError as e:
        return jsonify({'error': str(e)}), 404
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    log_operation('update', 'ai_skill_candidates', cid, None,
                  f"候选双集回归: {v.get('decision')}")
    return jsonify({'validation': v})


@ai_execution_admin_bp.post('/skill-candidates/<cid>/promote')
@require_permission('admin.ai_chat_admin')
def skill_candidate_promote(cid):
    from ai.skills.skill_fit import register_def_version, resolve_definition_path
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT def_kind, def_name, base_content_hash, edits, "
                "       fallback_content, status, source "
                "FROM ai_skill_candidates WHERE id = %s", (cid,))
            row = cur.fetchone()
            if not row:
                return jsonify({'error': '候选不存在'}), 404
            kind, name, base_hash, edits_raw, fallback, status, source_raw = row
            source = source_raw if isinstance(source_raw, dict) else {}
            if status != 'validated':
                return jsonify(
                    {'error': f'候选状态 {status}，仅 validated 可发布'}), 400
            # 基线漂移防护：当前最新版本的 hash 必须仍是候选所基于的 hash
            cur.execute(
                "SELECT content_hash FROM ai_skill_def_versions "
                "WHERE def_kind=%s AND def_name=%s "
                "ORDER BY first_seen_at DESC LIMIT 1",
                (kind, name))
            latest = cur.fetchone()
            if not latest or latest[0] != base_hash:
                expire_candidates_for_def(cur, kind, name)
                return jsonify({'error': '基线已漂移（定义被其他发布推进），'
                                         '候选已过期，请基于新版本重建'}), 409
            cur.execute("SELECT content FROM ai_skill_def_versions "
                        "WHERE def_kind=%s AND def_name=%s AND content_hash=%s",
                        (kind, name, base_hash))
            base_row = cur.fetchone()
            if not base_row or not base_row[0]:
                return jsonify({'error': '基线版本未归档正文'}), 409
            base_text = base_row[0]
            if fallback:
                new_text = fallback
            else:
                from ai.skills.skill_candidate_eval import apply_edits
                new_text, err = apply_edits(
                    base_text, edits_raw if isinstance(edits_raw, list) else [])
                if err:
                    return jsonify({'error': f'diff 非法: {err}'}), 400
            resolved = resolve_definition_path(kind, name, base_hash)
            if not resolved or not resolved.get('path'):
                return jsonify({'error': '定位不到定义文件路径'}), 404
            path = resolved['path']
            if not _path_in_allowed_roots(path):
                return jsonify({'error': 'path escapes allowed roots'}), 400
            if not os.path.isfile(path):
                return jsonify({'error': f'定义文件不存在: {path}'}), 404
            # pathlib 写入是 Mimosa 唯一放行形态（open-w 变量路径必拦）；
            # newline='' 防 CRLF 毁 hash（apply 路径同规矩）
            from pathlib import Path
            out_path = Path(path)
            out_path.write_text(new_text, encoding='utf-8', newline='')
            raw = out_path.read_bytes()
            new_hash = hashlib.sha256(raw).hexdigest()
            register_def_version(cur, kind, name, new_hash,
                                 content=raw.decode('utf-8'))
            label = f'技能候选发布 {datetime.now():%Y-%m-%d %H:%M}'
            cur.execute(
                "SELECT id FROM ai_skill_def_versions "
                "WHERE def_kind=%s AND def_name=%s AND content_hash=%s",
                (kind, name, new_hash))
            version_id = cur.fetchone()[0]
            cur.execute("UPDATE ai_skill_def_versions SET version_label = %s "
                        "WHERE id = %s", (label, version_id))
            cur.execute(
                "UPDATE ai_skill_candidates SET status='promoted', "
                "  decided_at=NOW(), decided_by=%s, promoted_version_id=%s "
                "WHERE id=%s",
                (flask_g.current_user['userId'], version_id, cid))
            expire_candidates_for_def(cur, kind, name)
        conn.commit()
    log_operation('update', 'ai_skill_candidates', cid, f'{kind}/{name}',
                  f'候选发布 → 版本 {version_id}（定义文件已回写）')
    return jsonify({'versionId': version_id, 'contentHash': new_hash,
                    'versionLabel': label})


@ai_execution_admin_bp.post('/skill-candidates/<cid>/reject')
@require_permission('admin.ai_chat_admin')
def skill_candidate_reject(cid):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_skill_candidates SET status='rejected', "
                        "  decided_at=NOW(), decided_by=%s "
                        "WHERE id=%s AND status IN ('pending','validated')",
                        (flask_g.current_user['userId'], cid))
            if cur.rowcount == 0:
                return jsonify({'error': '候选不存在或状态不允许拒绝'}), 400
        conn.commit()
    log_operation('update', 'ai_skill_candidates', cid, None, '候选拒绝（O2）')
    return jsonify({'ok': True})

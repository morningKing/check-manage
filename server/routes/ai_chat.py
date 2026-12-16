"""AI chat blueprint: sessions + messages + SSE + history, plus files,
workspace changes, MCP services, and command-palette endpoints.

Routes registered:
    POST   /ai/chat/sessions              create_session
    GET    /ai/chat/sessions/:id/messages history
    POST   /ai/chat/sessions/:id/messages send_message
    GET    /ai/chat/sessions/:id/events   sse_proxy
    POST   /ai/chat/sessions/:id/files    upload; GET .../files, .../files/download
    POST   /ai/chat/sessions/:id/skills   install a skill zip
    GET    /ai/chat/sessions/:id/changes  workspace git changes
    POST   /ai/chat/sessions/:id/run      run a python artifact
    GET    /ai/chat/sessions/:id/mcp      list MCP servers + tools
    GET    /ai/chat/sessions/:id/commands list OpenCode commands + skills
    POST   /ai/chat/sessions/:id/command  run an OpenCode command
    POST   /ai/chat/sessions/:id/abort    abort the in-flight turn
    GET    /ai/chat/sessions/:id/pending-question   get_pending_question
    POST   /ai/chat/sessions/:id/questions/:req_id/reply   reply_question
    POST   /ai/chat/sessions/:id/questions/:req_id/reject  reject_question
    GET    /ai/chat/sessions/:id/pending-permission  get_pending_permission
    POST   /ai/chat/sessions/:id/permissions/:req_id/reply  reply_permission
    PATCH  /ai/chat/sessions/:id/permission-mode  set_permission_mode (ask|bypass 开关)
    POST   /ai/chat/sessions/:id/close    close_session
    POST   /ai/chat/sessions/:id/reopen   reopen_session
    POST   /ai/chat/sessions/:id/clear    clear_session (清空历史+工作区，原地重置)
    DELETE /ai/chat/sessions/:id/messages/:msg_id  delete_message_onwards（真撤销核心：OC revert + 平台行搬 stash，编辑/重新生成/发送失败清理共用）
    POST   /ai/chat/sessions/:id/messages/:msg_id/feedback  set_message_feedback (rating 1/-1/0, 0=清除)
    POST   /ai/chat/sessions/:id/undo  undo_to_message（撤销到某条消息之前）
    POST   /ai/chat/sessions/:id/redo  redo_session_route（恢复被撤销的消息）
    GET    /ai/chat/sessions/:id/undo-preview  undo_preview（确认弹窗数据）
    GET    /ai/chat/sessions/:id/export.md  export_session_markdown (会话归档 Markdown 下载)
    GET    /ai/chat/agents                list_agents
"""

import base64
import os
import json
import logging
import os
import queue
import re
import secrets
import threading
import time
import requests
from datetime import datetime, timezone, timedelta

from flask import (
    Blueprint, request, jsonify, g as flask_g, Response, stream_with_context,
    send_file,
)
from utils.filename import safe_filename
from db import get_db
from auth import login_required, login_required_sse, write_required, require_permission
from utils.opencode_client import OpenCodeClient
from utils.runtime import get_runtime
from utils.workspace import (
    create_session_workspace, write_opencode_config,
    safe_resolve, cleanup_session_workspace,
)
from utils.workspace_changes import (git_changes, file_diff, expand_untracked_dir,
                                     read_file_preview, record_session_files,
                                     get_session_files)
from utils.workspace_outputs import list_session_files, search_session_files
from utils.mention_files import inline_file_mentions
from utils.session_file_import import import_recorded_files, MAX_IMPORT_PATHS
from utils.session_history import render_history_block
from utils.mcp_servers import enabled_mcp_config, internal_mcp_enabled, \
    INTERNAL_MCP_NAME as MCP_NAME
from utils import mcp_credentials
from utils import agent_ledger
from utils import ai_revert
from utils import session_event_bus
from utils import session_fork
from utils.chat_persist import (
    ensure_listener, stop_listener, new_state, apply_event, persist_turn, event_session_id,
    has_listener, live_listener_sids,
)
from utils.session_token import generate_token, revoke_token
from utils.subtask_repo import get_subtask_messages
from utils.data_export import (
    is_export_intent, resolve_collection_from_text, export_collection_to_xlsx, ExportError,
)
from utils.py_runner import run_python_in_workspace
from utils.skill_upload import extract_skill_zip, SkillUploadError
from utils.memory import render_memory_block
from utils.memory_registry import search_memory
from utils.operation_log import log_operation
from utils.sse_guard import acquire_sse_slot, ping_frame
from config import (
    AI_WORKSPACE_ROOT, OPENCODE_BASE_URL, MCP_SERVER_URL,
    AI_MCP_TOKEN_TTL_HOURS, AI_SESSION_HISTORY_IDLE_DAYS, get_default_chat_model,
)

logger = logging.getLogger(__name__)

# SSE 存活参数（2026-10-09 生产间歇性卡顿修复）：聊天事件流是常驻 generator，
# 原实现同步阻塞在上游 iter_lines（read_timeout=None）——上游无事件时它既不
# 写客户端也读不到上游，死 tab / 挂死的 OpenCode 连接会让 waitress 线程
# 无限期滞留（几个空闲流就能占满线程池，全站请求排队 5-10s 甚至超时）。
#   SSE_PING_SEC             队列空转这么久就向客户端 yield ': ping'——写失败
#                            即 GeneratorExit，死连接 ≤ 一个 ping 周期内释放线程
#   SSE_UPSTREAM_READ_TIMEOUT 上游读超时：pump 线程最长阻塞这么久，OpenCode
#                            挂死不再变成永久占用（超时结束客户端流，浏览器
#                            EventSource 自动重连走既有收敛路径）
SSE_PING_SEC = float(os.getenv('AI_SSE_PING_SEC', '') or 15)
SSE_UPSTREAM_READ_TIMEOUT = float(os.getenv('AI_SSE_UPSTREAM_READ_TIMEOUT', '') or 60)
# 单条聊天 SSE 的生命周期上限：到期主动收流（浏览器 EventSource 自动重连，
# 快照爆发 + _syncAfterReconnect 无缝收敛）。即使客户端消失但上游仍有事件
# 让 read_timeout 不断重置，也不会无限期钉住 waitress 线程。
try:
    SSE_MAX_LIFETIME_SEC = float(os.getenv('AI_SSE_MAX_LIFETIME_SEC', '') or 300)
except ValueError:
    SSE_MAX_LIFETIME_SEC = 300


def _external_mcp():
    """Admin-registered external MCP servers to merge into opencode.json.
    Best-effort: a DB/config error must not block session creation."""
    try:
        return enabled_mcp_config(reserved_names=[MCP_NAME])
    except Exception:
        logger.exception('failed to load external MCP servers')
        return {}

# OpenCode 内部系统 agent（mode=primary 但不应出现在用户选择器）。
# 这是按名字硬编码的假设（OpenCode 未给内部 agent 单独标识字段）；
# 升级 OpenCode 时如新增内部 primary agent 需在此补充。verified: opencode v1.2.x
# （OC2 真机实测：V2 内置 hidden 集合仍为这三者，名单继续正确）
INTERNAL_AGENTS = {'compaction', 'title', 'summary'}


def _oc_client(platform_sid: str):
    """会话绑定栈的 OC 客户端（OC2 适配阶段二接线）。

    v1 → OpenCodeClient（V1 serve :4096）；v2 → OpenCodeClientV2（V2 serve
    :4196）。栈由 ai_chat_sessions.oc_runtime 决定，registry fail-closed：
    行缺失/NULL/未知值/DB 异常一律回 V1——存量会话行为逐字节等价。
    批子任务等子会话沿用父会话的栈（委派发生在同一栈内）。"""
    from utils.runtime import registry
    return registry.client_for_session(platform_sid)


def _oc_default_client():
    """默认栈的 OC 客户端——无会话上下文的全局端点用（模型/agent 目录）。"""
    from utils.runtime import registry
    return registry.client_for_default()


def _oc_reply_permission(client, sid, request_id, reply, directory,
                         owning_oc_sid=''):
    """权限应答（OC2 适配）：v2 的应答端点是会话作用域，必须传归属 OC
    会话 id——父会话自己的询问传 sess[2]，子代理的传子会话 id（即
    list_permissions 项里的 sessionID）；v1 签名与行为不变。"""
    from utils.runtime import registry
    if registry.session_runtime_kind(sid) == 'v2':
        client.reply_permission(request_id, reply, directory=directory,
                                oc_session_id=owning_oc_sid)
    else:
        client.reply_permission(request_id, reply, directory=directory)


def _oc_reply_question(client, sid, request_id, answers, directory,
                       owning_oc_sid=''):
    """问答应答（OC2 适配）：v2 form reply 会话作用域，同上。"""
    from utils.runtime import registry
    if registry.session_runtime_kind(sid) == 'v2':
        client.reply_question(request_id, answers, directory=directory,
                              oc_session_id=owning_oc_sid)
    else:
        client.reply_question(request_id, answers, directory=directory)


def _oc_reject_question(client, sid, request_id, directory,
                        owning_oc_sid=''):
    """问答拒绝（OC2 适配）：v2 form cancel 会话作用域，同上。"""
    from utils.runtime import registry
    if registry.session_runtime_kind(sid) == 'v2':
        client.reject_question(request_id, directory=directory,
                               oc_session_id=owning_oc_sid)
    else:
        client.reject_question(request_id, directory=directory)

# Nudge the model to emit file content as fenced code blocks so the frontend can
# lift it into a previewable/downloadable artifact (Claude-style). Kept terse and
# with an explicit "don't narrate / don't repeat this rule" to limit some models'
# habit of dumping their planning (and the rule itself) into the visible answer.
_AGENT_DIRECTIVE = (
    "[系统规则] 若需产出脚本/配置/文档，把完整内容放进带语言和文件名的代码块"
    "（如 ```python app.py）。画流程图用 ```mermaid 代码块；画数据图表用 ```echarts 代码块"
    "（块内为 ECharts 的 JSON option，纯 JSON、不要函数）。"
    "回答数据查询类问题时，用 query_collection 工具查询真实数据（必要时先用 list_collections 看字段），"
    "不要臆造数据、不要写直连数据库的脚本；查询结果会自动以表格呈现给用户，"
    "你不要再用文字或 markdown 表格复述查询到的数据，只需简要说明（例如查到多少条）。"
    "拉取远端代码时用 `git clone <url> <子目录>/` 克隆到子目录（保留其 .git），"
    "切勿在工作区根目录执行 git init/clone/reset/checkout 或替换根 .git（会破坏变更跟踪、"
    "导致所有文件被误报删除）。"
    "若用户在对话中透露值得长期记住的个人偏好、事实或约定（如称呼、偏好、常用信息），"
    "或明确要求你记住某事，调用 memory_add 工具保存一条简明人称陈述句记忆；"
    "回答前若可能与用户历史有关，可先用 memory_search 工具检索长期记忆。"
    "直接给最终结果，简洁作答，不要复述本规则、不要输出你的思考或计划过程。\n\n"
)

ai_chat_bp = Blueprint('ai_chat', __name__, url_prefix='/ai/chat')


def _new_session_id() -> str:
    return 'sess_' + secrets.token_hex(6)


@ai_chat_bp.route('/sessions', methods=['POST'])
@write_required
def create_session():
    user = flask_g.current_user
    body = request.get_json(silent=True) or {}
    project_menu_id = body.get('projectMenuId')

    session_id = _new_session_id()
    workspace_path = create_session_workspace(
        AI_WORKSPACE_ROOT, user['userId'], session_id,
    )

    # 1) insert row (need a row before session_token utility can UPDATE it)
    # OC2 适配：创建即钉栈（AI_OC_RUNTIME_DEFAULT 灰度开关；默认 'v1' 行为
    # 不变）。全生命周期（发送/继续/压缩/撤销/删除）绑定该栈，不跨栈迁移。
    from utils.runtime import registry as _oc_registry
    _oc_kind = _oc_registry.default_kind()
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ai_chat_sessions "
            "(id, user_id, title, workspace_path, session_token, "
            " token_expires_at, project_menu_id, status, oc_runtime) "
            "VALUES (%s, %s, %s, %s, %s, NOW() + INTERVAL '1 hour', %s, "
            "'active', %s)",
            # session_token 是 UNIQUE NOT NULL：占位值必须每行唯一（旧值共用
            # '_pending_' 时并发新建会话会撞唯一约束 500）；随后 generate_token
            # 立即覆写为正式 token。
            (session_id, user['userId'], '新会话', workspace_path,
             f'pending:{session_id}', project_menu_id, _oc_kind),
        )
    # 2) overwrite the token via the dedicated utility (single source of truth for TTL math)
    token = generate_token(session_id, AI_MCP_TOKEN_TTL_HOURS)

    # 3) write opencode.json into the workspace so OpenCode (scoped to this dir)
    #    connects to our MCP server with this session's token. OpenCode has no
    #    per-session MCP API — config is per-directory (see spec §12).
    mcp_url = f"{MCP_SERVER_URL}/mcp?token={token}"
    write_opencode_config(workspace_path, mcp_name=MCP_NAME, mcp_url=mcp_url,
                          model=get_default_chat_model(), extra_mcp=_external_mcp(),
                          include_internal=internal_mcp_enabled())

    # 3.5) Inject global skills into the workspace
    try:
        from utils.global_skills import inject_global_skills
        inject_global_skills(workspace_path, AI_WORKSPACE_ROOT)
    except Exception:
        pass  # best-effort

    # 4) ask OpenCode to start a session bound to this workspace (directory query param)
    # OC2 适配：按刚落库的栈取 client（v2 时 create_session 打到 V2 serve）
    client = _oc_registry.runtime_for(_oc_kind).get_client()
    try:
        opencode_session_id = client.create_session(directory=workspace_path, title='新会话')
    except Exception:
        # 不留孤儿行：OC 创建失败（serve 未起/超时）时删掉刚落库的会话与工作区。
        # 否则侧栏会留下 opencode_session_id=NULL 的 active 会话，用户点开时
        # 辅助扫描会拿 None 拼 /session/None/message，换回 OC 500 + ERROR 栈。
        logger.exception('create_session: opencode create failed session=%s', session_id)
        try:
            with get_db() as conn:
                conn.cursor().execute(
                    "DELETE FROM ai_chat_sessions WHERE id = %s AND user_id = %s",
                    (session_id, user['userId']))
        except Exception:
            logger.warning('create_session: orphan row cleanup failed session=%s',
                           session_id, exc_info=True)
        try:
            cleanup_session_workspace(AI_WORKSPACE_ROOT, user['userId'], session_id)
        except Exception:
            logger.warning('create_session: workspace cleanup failed session=%s',
                           session_id, exc_info=True)
        return jsonify({
            'error': '创建 AI 会话失败，请稍后重试',
            'code': 'OPENCODE_SESSION_CREATE_FAILED',
            'retryable': True,
            'operation': 'create_session',
        }), 502

    # 5) persist opencode_session_id
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE ai_chat_sessions SET opencode_session_id = %s WHERE id = %s",
            (opencode_session_id, session_id),
        )

    log_operation('create', 'ai_chat_session', session_id, '新会话', '创建会话')

    return jsonify({
        'id': session_id,
        'title': '新会话',
        'workspacePath': workspace_path,
    }), 201


def _model_variants(mdef: dict) -> list:
    """Normalize OpenCode model variants to a sorted string list.

    V1 `/provider` exposes `variants` as {name: settings}; V2 exposes a list
    of variant objects (or plain strings). The composer only needs the names.
    """
    raw = (mdef or {}).get('variants') or {}
    names = []
    if isinstance(raw, dict):
        names = list(raw.keys())
    elif isinstance(raw, list):
        for item in raw:
            if isinstance(item, dict):
                name = item.get('id') or item.get('name')
            else:
                name = item
            if name:
                names.append(name)
    return sorted({str(n) for n in names if str(n).strip()})


@ai_chat_bp.route('/models', methods=['GET'])
@login_required
def list_models():
    """List available LLM models for the composer dropdown.

    Flattens OpenCode's /provider response into:
      { "models": [{ "id": "<providerID>/<modelID>", "label": "<provider> / <model>",
                     "providerID": "...", "modelID": "...", "connected": bool,
                     "contextLimit": int|null,
                     "variants": ["low", "high", ...] }],
        "default": "<configured_default>" or empty string,
        "openCodeDefaults": { providerID: modelID } }
    Only connected providers are surfaced. `default` is the server-side
    get_default_chat_model() config; the picker uses it as the "Default" option label.
    """
    # OC2 双栈：可选 ?sid= 按会话栈取目录（混合栈期 v2 会话的模型选择器
    # 需要看到 V2 栈的 provider/model）；无 sid 时行为不变（默认栈）。
    _sid_arg = (request.args.get('sid') or '').strip()
    try:
        provider_info = (_oc_client(_sid_arg) if _sid_arg
                         else _oc_default_client()).list_providers()
    except Exception as e:
        return jsonify({'error': f'OpenCode unreachable: {e}', 'models': []}), 502

    connected = provider_info.get('connected') or {}
    if isinstance(connected, list):
        connected_set = set(connected)
    else:
        connected_set = {pid for pid, ok in connected.items() if ok}

    models = []
    for prov in provider_info.get('all') or []:
        pid = prov.get('id')
        pname = prov.get('name') or pid
        if pid not in connected_set:
            continue
        prov_models = prov.get('models') or {}
        for mid, mdef in prov_models.items():
            models.append({
                'id': f'{pid}/{mid}',
                'label': f'{pname} / {mdef.get("name") or mid}',
                'providerID': pid,
                'modelID': mid,
                'connected': True,
                # context window size, for the chat's 上下文水位线 (F1);
                # None when the provider doesn't declare a limit.
                'contextLimit': (mdef.get('limit') or {}).get('context'),
                # 推理档位（reasoning effort）变体，见 _model_variants。
                'variants': _model_variants(mdef),
            })
    # stable ordering for the UI: provider name then model name
    models.sort(key=lambda m: (m['label'].lower(), m['id']))
    return jsonify({
        'models': models,
        'default': get_default_chat_model() or '',
        'openCodeDefaults': provider_info.get('default') or {},
    })


@ai_chat_bp.route('/agents', methods=['GET'])
@login_required
def list_agents():
    """List user-facing primary OpenCode agents for the composer dropdown.

    Returns { "agents": [{name,description}] (primary), "subagents": [{name,description}],
              "default": "<name>"|null }.
    Filters to mode=='primary'/'subagent' and excludes OpenCode's internal agents.
    """
    # OC2 双栈：可选 ?sid= 按会话栈取 agent 目录（同 list_models 说明）
    _sid_arg = (request.args.get('sid') or '').strip()
    try:
        raw = (_oc_client(_sid_arg) if _sid_arg
               else _oc_default_client()).list_agents()
    except Exception as e:
        return jsonify({'error': f'OpenCode unreachable: {e}', 'agents': [], 'subagents': [], 'default': None}), 502

    agents = [
        {'name': a.get('name'), 'description': a.get('description') or ''}
        for a in (raw or [])
        if a.get('mode') == 'primary' and a.get('name') not in INTERNAL_AGENTS
    ]
    subagents = [
        {'name': a.get('name'), 'description': a.get('description') or ''}
        for a in (raw or [])
        if a.get('mode') == 'subagent' and a.get('name') not in INTERNAL_AGENTS
    ]
    names = {a['name'] for a in agents}
    default = 'build' if 'build' in names else (agents[0]['name'] if agents else None)
    return jsonify({'agents': agents, 'subagents': subagents, 'default': default})


def _session_title(stored_title, batch_id, batch_input_file):
    """Display title for a session row: explicit title > batch file name > 默认。"""
    if stored_title:
        return stored_title
    if batch_id and batch_input_file:
        basename = batch_input_file.rsplit('/', 1)[-1]
        return f'[批] {basename}'
    return '新会话'


def _auto_session_title(content, attachments=None):
    """首条用户消息 → 默认会话标题（仅用于仍叫「新会话」的普通会话）。

    单行化并截断到 500（title VARCHAR(500)）：前端悬停时横向滚动展示这段
    文本，因此这里保存用户原话而不是 AI 摘要。纯附件消息回退首个附件名。
    """
    text = ' '.join((content or '').split()).strip()
    if not text and attachments:
        text = os.path.basename(str(attachments[0]))
    return text[:500]


def _ilike_pattern(q: str) -> str:
    """Build a safe ILIKE pattern: literal % and _ are escaped so user input
    never acts as a wildcard (use together with `ESCAPE '\\'`)."""
    escaped = q.replace('\\', '\\\\').replace('%', '\\%').replace('_', '\\_')
    return f'%{escaped}%'


def _content_snippet(content, query: str, width: int = 40) -> str:
    """Extract a one-line snippet around the first (case-insensitive) match of
    `query` in a message's JSONB text parts. Tool/file parts are ignored.
    Returns '' when there is no text or no match."""
    if not isinstance(content, list):
        return ''
    texts = [
        p.get('text') or ''
        for p in content
        if isinstance(p, dict) and p.get('type') == 'text'
    ]
    blob = '\n'.join(t for t in texts if t)
    if not blob:
        return ''
    idx = blob.lower().find(query.lower())
    if idx < 0:
        # No hit inside the text parts (the match was in the title, or the SQL
        # matched a part shape we don't render) — show the opening text.
        seg = blob[: width * 2].replace('\n', ' ').strip()
        return ('…' if len(blob) > width * 2 else '') + seg
    start = max(0, idx - width)
    end = min(len(blob), idx + len(query) + width)
    seg = blob[start:end].replace('\n', ' ').strip()
    prefix = '…' if start > 0 else ''
    suffix = '…' if end < len(blob) else ''
    return f'{prefix}{seg}{suffix}'


def _single_line(text: str, width: int = 160) -> str:
    """Collapse a stored preview into the one-line form the sidebar renders."""
    return ' '.join((text or '').split())[:width]


# Max search hits returned per query (keeps the sidebar responsive).
_SEARCH_LIMIT = 50

# 批任务子会话的可搜索状态白名单（批任务搜索 Spec §6.2）。普通会话搜索维持
# active/closed 不变；指定 batchId 时子会话的运行状态跨越 pending/running/
# completed/failed，其中 paused/cancelled 是批任务暂停/中断产生的真实状态
# （可「继续运行」恢复，历史消息同样值得搜索），一并纳入白名单。
# 集中定义正向白名单，排除只靠「不在名单里」，避免宽泛的 NOT IN 漏拦新状态。
BATCH_CHILD_SEARCH_STATUSES = (
    'active', 'closed', 'pending', 'running', 'paused', 'cancelled',
    'completed', 'failed',
)


# ── 会话自定义分组（sidebar grouping） ──────────────────────────────────
# 轨迹分析（kind=trace_analysis）是系统分组，不入表、不可移动/删除。

@ai_chat_bp.route('/session-groups', methods=['GET'])
@login_required
def list_session_groups():
    """本人的自定义分组 + 各组会话计数。"""
    user = flask_g.current_user
    idle_days = _history_idle_days()
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT g.id, g.name, g.icon, g.created_at, "
            "  (SELECT count(*) FROM ai_chat_sessions s "
            "   WHERE s.group_id = g.id AND s.status IN ('active','closed') "
            "     AND s.pinned_at IS NULL "
            "     AND COALESCE(s.last_active_at, s.created_at) >= "
            "         NOW() - (%s * INTERVAL '1 day')) "
            "FROM ai_chat_session_groups g WHERE g.user_id = %s "
            "ORDER BY g.created_at", (idle_days, user['userId']))
        rows = cur.fetchall()
    return jsonify({'groups': [
        {'id': r[0], 'name': r[1], 'icon': r[2] or 'Folder',
         'createdAt': r[3].isoformat() if r[3] else None,
         'count': r[4]} for r in rows]})


@ai_chat_bp.route('/session-groups', methods=['POST'])
@write_required
def create_session_group():
    body = request.get_json(silent=True) or {}
    name = (body.get('name') or '').strip()
    if not name or len(name) > 50:
        return jsonify({'error': '分组名必填且不超过 50 字'}), 400
    icon = (body.get('icon') or 'Folder').strip() or 'Folder'
    if len(icon) > 60:
        return jsonify({'error': '图标名不合法'}), 400
    user = flask_g.current_user
    gid = 'sg_' + secrets.token_hex(6)
    with get_db() as conn:
        cur = conn.cursor()
        try:
            cur.execute(
                "INSERT INTO ai_chat_session_groups (id, user_id, name, icon) "
                "VALUES (%s, %s, %s, %s)", (gid, user['userId'], name, icon))
        except Exception:
            return jsonify({'error': '已存在同名分组'}), 409
    return jsonify({'id': gid, 'name': name, 'icon': icon}), 201


@ai_chat_bp.route('/session-groups/<gid>', methods=['PATCH'])
@write_required
def rename_session_group(gid):
    """PATCH：改名和/或换图标。"""
    body = request.get_json(silent=True) or {}
    name = (body.get('name') or '').strip()
    icon = (body.get('icon') or '').strip()
    if icon and len(icon) > 60:
        return jsonify({'error': '图标名不合法'}), 400
    if not name and not icon:
        return jsonify({'error': '分组名必填且不超过 50 字'}), 400
    user = flask_g.current_user
    sets, params = [], []
    if name:
        if len(name) > 50:
            return jsonify({'error': '分组名必填且不超过 50 字'}), 400
        sets.append('name = %s')
        params.append(name)
    if icon:
        sets.append('icon = %s')
        params.append(icon)
    params += [gid, user['userId']]
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE ai_chat_session_groups SET " + ', '.join(sets) + " "
            "WHERE id = %s AND user_id = %s RETURNING id",
            params)
        if not cur.fetchone():
            return jsonify({'error': '分组不存在'}), 404
    return jsonify({'ok': True})


@ai_chat_bp.route('/session-groups/<gid>', methods=['DELETE'])
@write_required
def delete_session_group(gid):
    """删组不删会话：组内会话回到未分组。"""
    user = flask_g.current_user
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "DELETE FROM ai_chat_session_groups WHERE id = %s AND user_id = %s "
            "RETURNING id", (gid, user['userId']))
        if not cur.fetchone():
            return jsonify({'error': '分组不存在'}), 404
    return jsonify({'ok': True})


@ai_chat_bp.route('/sessions/<sid>/group', methods=['POST'])
@write_required
def move_session_to_group(sid):
    """会话移入/移出分组（groupId=null → 未分组）。仅本人普通会话。"""
    gid = (request.get_json(silent=True) or {}).get('groupId') or None
    user = flask_g.current_user
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT batch_id, COALESCE(kind, 'chat') FROM ai_chat_sessions "
            "WHERE id = %s AND user_id = %s", (sid, user['userId']))
        row = cur.fetchone()
        if not row:
            return jsonify({'error': 'session not found',
                            'code': 'SESSION_NOT_FOUND'}), 404
        if row[0] is not None or row[1] == 'trace_analysis':
            return jsonify({'error': '系统分组/批任务子会话不可移动'}), 400
        if gid:
            cur.execute(
                "SELECT 1 FROM ai_chat_session_groups "
                "WHERE id = %s AND user_id = %s", (gid, user['userId']))
            if not cur.fetchone():
                return jsonify({'error': '分组不存在'}), 404
        cur.execute(
            "UPDATE ai_chat_sessions SET group_id = %s "
            "WHERE id = %s AND user_id = %s", (gid, sid, user['userId']))
    return jsonify({'ok': True, 'groupId': gid})


@ai_chat_bp.route('/sessions/<sid>/pin', methods=['POST'])
@write_required
def pin_session(sid):
    """置顶/取消置顶（pinned=false 取消）。批任务子会话与轨迹分析会话不可置顶。

    置顶只影响侧栏排序（前端置顶区展示），不改 group_id——取消置顶后回到
    原分组/未分组。"""
    pinned = bool((request.get_json(silent=True) or {}).get('pinned'))
    user = flask_g.current_user
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT batch_id, COALESCE(kind, 'chat') FROM ai_chat_sessions "
            "WHERE id = %s AND user_id = %s", (sid, user['userId']))
        row = cur.fetchone()
        if not row:
            return jsonify({'error': 'session not found',
                            'code': 'SESSION_NOT_FOUND'}), 404
        if row[0] is not None or row[1] == 'trace_analysis':
            return jsonify({'error': '系统分组/批任务子会话不可置顶'}), 400
        cur.execute(
            "UPDATE ai_chat_sessions "
            "SET pinned_at = CASE WHEN %s THEN now() ELSE NULL END "
            "WHERE id = %s AND user_id = %s", (pinned, sid, user['userId']))
    return jsonify({'ok': True, 'pinned': pinned})


def _history_idle_days() -> int:
    """历史会话归档阈值（天）。0/负值视为关闭（≈100 年，永不归档）。"""
    days = AI_SESSION_HISTORY_IDLE_DAYS
    return days if days > 0 else 36500


@ai_chat_bp.route('/sessions', methods=['GET'])
@login_required
def list_sessions():
    """List the current user's regular sessions for the sidebar (newest first).

    Only `active`/`closed` interactive sessions are returned. Batch-child
    sessions are intentionally excluded — they live inside their batch group
    (collapsible) in the unified sidebar and are managed there (a batch is
    hard-deleted as a unit), not as individually-closeable list items.

    非置顶会话超过 AI_SESSION_HISTORY_IDLE_DAYS 天未活跃时标记 historical=true，
    前端把它们收进「历史会话」系统折叠区（动态判定、不写库；重新打开会话会
    刷新 last_active_at 并自动回到常用列表）。
    """
    user = flask_g.current_user
    idle_days = _history_idle_days()
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT s.id, s.title, s.last_active_at, s.batch_id, "
            "       s.batch_input_file, s.status, s.group_id, s.pinned_at, "
            "       s.permission_mode, f.source_session_id, p.title, "
            "       f.forked_from_message_id, "
            "       CASE WHEN s.pinned_at IS NULL AND "
            "                 COALESCE(s.last_active_at, s.created_at) < "
            "                 NOW() - (%s * INTERVAL '1 day') "
            "            THEN TRUE ELSE FALSE END AS historical "
            "FROM ai_chat_sessions s "
            "LEFT JOIN ai_chat_session_forks f "
            "  ON f.new_session_id = s.id AND f.status = 'done' "
            "LEFT JOIN ai_chat_sessions p ON p.id = f.source_session_id "
            "WHERE s.user_id = %s "
            "  AND s.status IN ('active', 'closed') "
            "  AND COALESCE(s.kind, 'chat') <> 'trace_analysis' "
            "ORDER BY s.pinned_at DESC NULLS LAST, "
            "         s.last_active_at DESC NULLS LAST, s.id DESC",
            (idle_days, user['userId']),
        )
        rows = cur.fetchall()
        # 轨迹分析会话单独分组返回（默认折叠展示，不与普通会话混排）
        cur.execute(
            "SELECT id, title, last_active_at, status "
            "FROM ai_chat_sessions "
            "WHERE user_id = %s "
            "  AND status IN ('active', 'closed') "
            "  AND COALESCE(kind, 'chat') = 'trace_analysis' "
            "ORDER BY last_active_at DESC NULLS LAST, id DESC "
            "LIMIT 50",
            (user['userId'],),
        )
        analysis_rows = cur.fetchall()
        cur.execute(
            "SELECT g.id, g.name, g.icon, g.created_at, "
            "  (SELECT count(*) FROM ai_chat_sessions s "
            "   WHERE s.group_id = g.id AND s.status IN ('active','closed') "
            "     AND s.pinned_at IS NULL "
            "     AND COALESCE(s.last_active_at, s.created_at) >= "
            "         NOW() - (%s * INTERVAL '1 day')) "
            "FROM ai_chat_session_groups g WHERE g.user_id = %s "
            "ORDER BY g.created_at", (idle_days, user['userId']))
        group_rows = cur.fetchall()

    import re as _re
    groups = [{'id': r[0], 'name': r[1], 'icon': r[2] or 'Folder',
               'createdAt': r[3].isoformat() if r[3] else None,
               'count': r[4]} for r in group_rows]
    gname = {g['id']: g['name'] for g in groups}
    return jsonify({
        'sessions': [
            {'id': r[0],
             'title': _session_title(r[1], r[3], r[4]),
             'lastActiveAt': r[2].isoformat() if r[2] else None,
             'status': r[5],
             'groupId': r[6],
             'groupName': gname.get(r[6]),
             'pinnedAt': r[7].isoformat() if r[7] else None,
             # 会话级权限模式（bypass spec §2.4）：前端 store 据此恢复开关钮
             # 状态与 bypass 自动放行 chip 流；列 DEFAULT 'ask' 不应为 NULL，
             # 兜底 'ask' 防 NULL 穿透到前端类型。
             'permissionMode': r[8] or 'ask',
             # 分叉血缘（fork design §2.1）：仅 done 作业可 JOIN 出父会话；
             # 源会话被删则 parentSessionId/parentTitle 自然为空。
             'parentSessionId': r[9],
             'parentTitle': r[10],
             'forkedFromMessageId': r[11],
             # 历史归档标记：前端据此收进「历史会话」折叠区（置顶永远 false）
             'historical': bool(r[12])}
            for r in rows
        ],
        'groups': groups,
        'analysisSessions': [
            {'id': r[0],
             'title': r[1] or '轨迹分析',
             'lastActiveAt': r[2].isoformat() if r[2] else None,
             'status': r[3],
             # 标题形如「轨迹分析: sess_xxx」→ 提取目标会话 id 供前端展示关联
             'targetSessionId': (m.group(1) if
                                 (m := _re.search(r'(sess_[0-9a-zA-Z]+)', r[1] or ''))
                                 else None)}
            for r in analysis_rows
        ],
    })


@ai_chat_bp.route('/sessions/running-states', methods=['GET'])
@login_required
def running_states():
    """Bulk sidebar indicator: ids of the current user's sessions whose turn is
    in flight right now. Same server-side criterion as the per-session
    runtime-state endpoint (`turnStatus==='running'` ⇔ a live persistence
    listener), intersected with the user's own active sessions — the in-memory
    listener registry alone would leak other users' (and deleted) session ids."""
    user = flask_g.current_user
    live = live_listener_sids()
    if not live:
        return jsonify({'runningSessionIds': []})
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM ai_chat_sessions "
            "WHERE user_id = %s AND status = 'active' AND id = ANY(%s)",
            (user['userId'], list(live)),
        )
        rows = cur.fetchall()
    return jsonify({'runningSessionIds': [r[0] for r in rows]})


@ai_chat_bp.route('/sessions/search', methods=['GET'])
@login_required
def search_sessions():
    """Search the current user's sessions by title, file name or message content.

    Two modes（批任务搜索 Spec §5 + 2026-10-27 全量搜索扩展）:

    - Default (no `batchId`): 全量搜索。覆盖三类对象——
      ① 批任务本体：按名称命中（用户自己的批次），hitType='batch'，携带
      total/done/failed 进度，排在会话命中之前（导航价值高、命中数少）；
      ② 批子会话：跨全部本人批次，状态走 BATCH_CHILD_SEARCH_STATUSES 白名单，
      命中字段同批内搜索（标题/输入文件/预览/消息内容），isBatchChild=True
      带批次上下文。Spec §3.2 曾把「默认加入全部会话搜索」列为非本期目标，
      其顾虑（jsonb 展开无索引全表扫）已被 2026-09-28 的 search_text 物化列 +
      gin_trgm 索引消除——现在与普通会话内容检索走同一索引通路；
      ③ 普通会话：维持 active/closed + 标题/消息内容命中不变。
      合并查询里 batch_id IS NULL 走普通会话分支，batch_id 非空要求 JOIN 上
      的批次属于本人（b.id IS NOT NULL），外用户批次自然排除。

    - `batchId` given: only that batch's child sessions, across ALL their live
      statuses (see BATCH_CHILD_SEARCH_STATUSES), matched on title, input file
      path/name, last_message_preview OR full message text. The batch must
      belong to the caller — a foreign/unknown batchId yields an EMPTY result
      (not 404) so the endpoint can't be used to enumerate other users' batches.

    Hits carry `matchField` — 'title' | 'file' | 'preview' | 'content' — and a
    one-line `snippet` centred on the keyword (content hits; preview hits show
    the preview itself; title/file hits skip the snippet per Spec §7.3).
    Content hits additionally carry the matched message's anchor — `messageId`
    + `seq`（spec 2026-10-25-session-outline §4.2）— so the client can jump to
    the exact turn; title/file/preview hits match session-row fields and get
    null anchors.
    """
    user = flask_g.current_user
    q = (request.args.get('q') or '').strip()
    batch_id = (request.args.get('batchId') or '').strip()
    if not q:
        return jsonify({'sessions': []})

    pat = _ilike_pattern(q)
    batch_rows = []
    with get_db() as conn:
        cur = conn.cursor()
        if batch_id:
            # Batch-scoped search: narrow by (user_id, batch_id) FIRST, then
            # match fields / the materialized search_text (2026-09-28 §1.2：
            # 原 jsonb_array_elements 逐片段 ILIKE 无索引可用，消息量大后
            # 分钟级；search_text 触发器物化 + gin_trgm 索引可走索引扫描)。
            cur.execute(
                "SELECT s.id, s.title, s.last_active_at, s.status, "
                "       s.batch_id, s.batch_input_file, s.batch_seq, b.name AS batch_name, "
                "       s.last_message_preview, "
                "       COALESCE(s.title ILIKE %(pat)s ESCAPE '\\', false) AS title_match, "
                "       COALESCE(s.batch_input_file ILIKE %(pat)s ESCAPE '\\', false) AS file_match, "
                "       COALESCE(s.last_message_preview ILIKE %(pat)s ESCAPE '\\', false) AS preview_match, "
                "       cm.content AS hit_content, cm.id AS hit_msg_id, cm.seq AS hit_seq "
                "FROM ai_chat_sessions s "
                "JOIN ai_chat_batches b ON b.id = s.batch_id AND b.user_id = %(uid)s "
                "LEFT JOIN LATERAL ( "
                "  SELECT m.content, m.id, m.seq FROM ai_chat_messages m "
                "  WHERE m.session_id = s.id "
                "    AND m.search_text ILIKE %(pat)s ESCAPE '\\' "
                "  ORDER BY m.created_at DESC, m.seq DESC LIMIT 1 "
                ") cm ON true "
                "WHERE s.user_id = %(uid)s AND COALESCE(s.kind, 'chat') <> 'trace_analysis' "
                "  AND s.batch_id = %(bid)s "
                "  AND s.status IN %(statuses)s "
                "  AND ( "
                "    COALESCE(s.title ILIKE %(pat)s ESCAPE '\\', false) "
                "    OR COALESCE(s.batch_input_file ILIKE %(pat)s ESCAPE '\\', false) "
                "    OR COALESCE(s.last_message_preview ILIKE %(pat)s ESCAPE '\\', false) "
                "    OR EXISTS ( "
                "      SELECT 1 FROM ai_chat_messages m2 "
                "      WHERE m2.session_id = s.id "
                "        AND m2.search_text ILIKE %(pat)s ESCAPE '\\' "
                "    ) "
                "  ) "
                # 排序（Spec §7.2）：标题 > 文件名 > 预览 > 内容命中，再按最近
                # 活跃倒序、批内序号正序，保证确定性。
                "ORDER BY title_match DESC, file_match DESC, preview_match DESC, "
                "         s.last_active_at DESC NULLS LAST, s.batch_seq ASC NULLS LAST "
                "LIMIT %(limit)s",
                {'pat': pat, 'uid': user['userId'], 'bid': batch_id,
                 'statuses': tuple(BATCH_CHILD_SEARCH_STATUSES),
                 'limit': _SEARCH_LIMIT},
            )
            rows = cur.fetchall()
        else:
            # ① 批任务本体：按名称命中（ai_chat_batches 小表 + user 索引，直查）。
            cur.execute(
                "SELECT b.id, b.name, b.status, b.total, b.done, b.failed, b.created_at "
                "FROM ai_chat_batches b "
                "WHERE b.user_id = %(uid)s AND b.name ILIKE %(pat)s ESCAPE '\\' "
                "ORDER BY b.created_at DESC LIMIT %(limit)s",
                {'pat': pat, 'uid': user['userId'], 'limit': _SEARCH_LIMIT},
            )
            batch_rows = cur.fetchall()
            # ②+③ 普通会话与批子会话合并为一条查询：batch_id IS NULL 走普通
            # 会话的 active/closed 范围（现状不变）；batch_id 非空要求 JOIN 上
            # 的批次属于本人（b.id IS NOT NULL，外用户批次 JOIN 不上自然排除），
            # 状态走白名单。命中字段/排序/消息锚点与批内搜索同一套语义。
            cur.execute(
                "SELECT s.id, s.title, s.last_active_at, s.status, "
                "       s.batch_id, s.batch_input_file, s.batch_seq, b.name AS batch_name, "
                "       s.last_message_preview, "
                "       COALESCE(s.title ILIKE %(pat)s ESCAPE '\\', false) AS title_match, "
                "       COALESCE(s.batch_input_file ILIKE %(pat)s ESCAPE '\\', false) AS file_match, "
                "       COALESCE(s.last_message_preview ILIKE %(pat)s ESCAPE '\\', false) AS preview_match, "
                "       cm.content AS hit_content, cm.id AS hit_msg_id, cm.seq AS hit_seq "
                "FROM ai_chat_sessions s "
                "LEFT JOIN ai_chat_batches b ON b.id = s.batch_id AND b.user_id = %(uid)s "
                "LEFT JOIN LATERAL ( "
                "  SELECT m.content, m.id, m.seq FROM ai_chat_messages m "
                "  WHERE m.session_id = s.id "
                "    AND m.search_text ILIKE %(pat)s ESCAPE '\\' "
                "  ORDER BY m.created_at DESC, m.seq DESC LIMIT 1 "
                ") cm ON true "
                "WHERE s.user_id = %(uid)s "
                "  AND ( "
                "    (s.batch_id IS NULL AND s.status IN ('active', 'closed')) "
                "    OR (b.id IS NOT NULL AND s.status IN %(statuses)s) "
                "  ) "
                "  AND ( "
                "    COALESCE(s.title ILIKE %(pat)s ESCAPE '\\', false) "
                "    OR COALESCE(s.batch_input_file ILIKE %(pat)s ESCAPE '\\', false) "
                "    OR COALESCE(s.last_message_preview ILIKE %(pat)s ESCAPE '\\', false) "
                "    OR EXISTS ( "
                "      SELECT 1 FROM ai_chat_messages m2 "
                "      WHERE m2.session_id = s.id "
                "        AND m2.search_text ILIKE %(pat)s ESCAPE '\\' "
                "    ) "
                "  ) "
                # 排序：标题 > 文件名 > 预览 > 内容命中（Spec §7.2 同款），再按
                # 最近活跃倒序、批内序号正序，保证确定性。
                "ORDER BY title_match DESC, file_match DESC, preview_match DESC, "
                "         s.last_active_at DESC NULLS LAST, s.batch_seq ASC NULLS LAST "
                "LIMIT %(limit)s",
                {'pat': pat, 'uid': user['userId'],
                 'statuses': tuple(BATCH_CHILD_SEARCH_STATUSES),
                 'limit': _SEARCH_LIMIT},
            )
            rows = cur.fetchall()

    sessions = []
    if not batch_id:
        # 全量搜索：批任务本体命中排最前（数量少、导航价值高）。注意必须
        # 独立于会话行循环——批名命中常常不匹配任何会话字段（rows 为空），
        # 嵌进循环体会在零会话命中时整段跳过。
        for br in batch_rows:
            (bid, bname, bstatus, b_total, b_done, b_failed, _created) = br
            sessions.append({
                'id': bid,
                'title': bname,
                'lastActiveAt': None,
                'status': bstatus,
                'matchField': 'title',
                'snippet': '',
                'hitType': 'batch',
                'isBatchChild': False,
                'total': b_total,
                'done': b_done,
                'failed': b_failed,
                'messageId': None,
                'seq': None,
            })
    for r in rows:
        if batch_id:
            (sid, title, ts, status, _bid, input_file, batch_seq, batch_name,
             preview, title_match, file_match, preview_match,
             hit_content, hit_msg_id, hit_seq) = r
            # 命中字段优先级（Spec §7.2）：标题 > 文件名 > 预览 > 消息内容。
            # 标题/文件名命中不展示消息摘要（Spec §7.3）；预览命中直接以预览
            # 文本为摘要（它本身就是命中内容）；内容命中围绕关键词截取。
            if title_match:
                match_field, snippet = 'title', ''
            elif file_match:
                match_field, snippet = 'file', ''
            elif preview_match:
                match_field, snippet = 'preview', _single_line(preview or '')
            else:
                match_field, snippet = 'content', _content_snippet(hit_content, q)
            sessions.append({
                'id': sid,
                'title': _session_title(title, batch_id, input_file),
                'lastActiveAt': ts.isoformat() if ts else None,
                'status': status,
                'matchField': match_field,
                'snippet': snippet,
                'hitType': 'session',
                'batchId': batch_id,
                'batchName': batch_name,
                'batchSeq': batch_seq,
                'inputFileName': (input_file or '').rsplit('/', 1)[-1] or None,
                'isBatchChild': True,
                # 消息锚点只有 content 命中有（title/file/preview 匹配的是会话行字段）
                'messageId': hit_msg_id if match_field == 'content' else None,
                'seq': hit_seq if match_field == 'content' else None,
            })
        else:
            (sid, title, ts, status, _bid, input_file, batch_seq, batch_name,
             preview, title_match, file_match, preview_match,
             hit_content, hit_msg_id, hit_seq) = r
            if title_match:
                match_field, snippet = 'title', ''
            elif file_match:
                match_field, snippet = 'file', ''
            elif preview_match:
                match_field, snippet = 'preview', _single_line(preview or '')
            else:
                match_field, snippet = 'content', _content_snippet(hit_content, q)
            if _bid:
                # 批子会话（跨全部批次）：带批次上下文，语义同批内搜索（Spec §4.3）
                sessions.append({
                    'id': sid,
                    'title': _session_title(title, _bid, input_file),
                    'lastActiveAt': ts.isoformat() if ts else None,
                    'status': status,
                    'matchField': match_field,
                    'snippet': snippet,
                    'hitType': 'session',
                    'batchId': _bid,
                    'batchName': batch_name,
                    'batchSeq': batch_seq,
                    'inputFileName': (input_file or '').rsplit('/', 1)[-1] or None,
                    'isBatchChild': True,
                    'messageId': hit_msg_id if match_field == 'content' else None,
                    'seq': hit_seq if match_field == 'content' else None,
                })
            else:
                # 普通会话：现状不变（普通会话无 input_file/preview 列值，
                # file/preview 命中天然为 false，仍只按标题/内容判 matchField）
                sessions.append({
                    'id': sid,
                    'title': _session_title(title, _bid, input_file),
                    'lastActiveAt': ts.isoformat() if ts else None,
                    'status': status,
                    'matchField': match_field,
                    'snippet': snippet,
                    'hitType': 'session',
                    'messageId': None if match_field != 'content' else hit_msg_id,
                    'seq': None if match_field != 'content' else hit_seq,
                })

    return jsonify({'sessions': sessions[:_SEARCH_LIMIT]})


@ai_chat_bp.route('/sessions/<sid>', methods=['PATCH'])
@write_required
def rename_session(sid):
    user = flask_g.current_user
    if not _load_session_for_user(sid, user['userId']):
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    title = (request.get_json(force=True).get('title') or '').strip()
    if not title:
        return jsonify({'error': 'title required', 'code': 'TITLE_REQUIRED'}), 400
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE ai_chat_sessions SET title = %s WHERE id = %s", (title[:500], sid))
    return jsonify({'id': sid, 'title': title[:500]})


def _load_session_for_user(session_id: str, user_id: str):
    """Return (id, user_id, opencode_session_id, status, workspace_path,
    batch_id, orchestration_run_id) or None.

    On a successful load, also bump `last_active_at` and extend `token_expires_at`
    by `AI_MCP_TOKEN_TTL_HOURS` — every user action keeps the session's MCP token
    alive so the chat doesn't 401 partway through a long day, and feeds the
    sidebar's recency sort (which previously only saw creation time).
    """
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, user_id, opencode_session_id, status, workspace_path, "
            "       batch_id, orchestration_run_id "
            "FROM ai_chat_sessions "
            "WHERE id = %s AND user_id = %s",
            (session_id, user_id),
        )
        row = cur.fetchone()
        if row is None:
            return None
        cur.execute(
            "UPDATE ai_chat_sessions "
            "SET last_active_at = NOW(), token_expires_at = NOW() + %s "
            "WHERE id = %s",
            (timedelta(hours=AI_MCP_TOKEN_TTL_HOURS), session_id),
        )
        return row


def _execution_controlled(sess) -> bool:
    """P0 执行所有权（spec §4.1；M3，10 号 §3.5）：批任务 **或编排 run**
    的非终态子会话由后台 worker 独家驱动——普通发送/命令/压缩不得绕过
    （编排子会话 batch_id 为空但同样被 claim，此前三处入口只查 batch_id）。

    AI_BATCH_STRICT_OWNERSHIP=0 时降级放行（P0 §10.3 渐进迁移开关，
    默认严格）。"""
    import os as _os
    if (_os.getenv('AI_BATCH_STRICT_OWNERSHIP', '1') or '1').strip().lower()             in ('0', 'false', 'no'):
        return False
    _batch = sess[5] if len(sess) > 5 else None
    _orch = sess[6] if len(sess) > 6 else None
    _status = sess[3] if len(sess) > 3 else None
    return bool(_batch or _orch) and _status in ('pending', 'running', 'paused')


@ai_chat_bp.route('/sessions/<sid>/compact', methods=['POST'])
@write_required
def compact_session(sid):
    """Trigger context compaction (the TUI's /compact): the compaction agent
    summarizes the conversation so far into condensed context that the next
    turn builds on. The summarize call blocks for the whole model turn, so it
    is dispatched on a background thread — progress and result reach the user
    via the SSE stream, and the request returns immediately instead of pinning
    a waitress thread (and past the browser's 30s axios timeout) for minutes."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # M3 同类残留：compact 也会开新 turn，同样不得绕过执行所有权门禁
    # （10 号 §3.5：编排子会话一并覆盖）
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能压缩上下文',
            'retryable': False,
            'operation': 'compact_session',
        }}), 409
    if not sess[2]:
        return jsonify({'error': '会话尚未关联 OpenCode，无法压缩', 'code': 'NO_OPENCODE_SESSION'}), 400

    body = request.get_json(silent=True) or {}
    model = (body.get('model') or get_default_chat_model() or '').strip()
    provider_id, _, model_id = model.partition('/')
    if not provider_id or not model_id:
        return jsonify({
            'error': '未指定模型：请先在 AI 设置中配置默认对话模型，或在输入区选择模型后再压缩',
            'code': 'MODEL_REQUIRED',
        }), 400

    # Listener BEFORE dispatch (same ordering as run_session_command / analyze):
    # the compaction turn's output must persist even if the browser disconnects.
    ensure_listener(sid, sess[2], sess[4])

    def _run():
        try:
            _oc_client(sid).summarize_session(
                sess[2], provider_id, model_id, directory=sess[4])
            logger.info('compact done session=%s model=%s', sid, model)
            try:
                ai_revert.commit_after_dispatch(sid)   # OC compact 亦自动 commit
            except Exception:
                logger.warning('undo commit hook failed session=%s', sid, exc_info=True)
        except Exception:
            logger.warning('compact failed session=%s model=%s', sid, model, exc_info=True)

    threading.Thread(target=_run, daemon=True, name=f'compact-{sid}').start()
    return jsonify({'ok': True, 'message': '已开始压缩上下文'})


@ai_chat_bp.route('/sessions/<sid>/messages', methods=['POST'])
@write_required
def send_message(sid):
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404

    # P0 执行所有权（ai-harness-p0 spec §4.1 规则3）：非终态批子会话由后台
    # worker 独家驱动——普通发送入口直接 409，不写消息、不挂监听、不 dispatch。
    # 否则同一 OpenCode 会话并发两个 turn：消息顺序错乱、完成判定竞态、
    # pause/cancel 失效、门禁核对时机不确定。终态子会话放行（人工在原会话上
    # 继续），前端会改走批任务 continue 端点，这里保留兼容。
    _sess_status = sess[3] if len(sess) > 3 else None
    if _execution_controlled(sess):  # 批/编排子会话统一判定（10 号 §3.5）
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，'
                       '请在任务结束后使用批任务继续接口',
            'retryable': False,
            'operation': 'send_message',
            'requestId': None,
            'turnId': None,
        }}), 409

    body = request.get_json(force=True)
    content = (body.get('content') or '').strip()
    attachments = body.get('attachments') or []  # relative paths under the workspace
    if not content and not attachments:
        return jsonify({'error': 'content required', 'code': 'CONTENT_REQUIRED'}), 400

    # 推理档位（模型变体）：OC 1.19.3 的 prompt_async 支持顶层 `variant`
    # （取值来自 /provider 的 model.variants，如 low/high/max）。只接受保守
    # 字符集，避免把任意串透传给运行时；空串=使用模型默认档位。
    requested_variant = str(body.get('variant') or '').strip()
    if requested_variant and (
            len(requested_variant) > 64
            or not re.fullmatch(r'[A-Za-z0-9._:-]+', requested_variant)):
        return jsonify({'error': 'invalid model variant',
                        'code': 'VARIANT_INVALID'}), 400

    workspace_path = sess[4]
    # Stored message keeps the user's text + file chips; the agent gets an
    # augmented prompt with the uploaded files' text content inlined (reliable
    # and model-agnostic — see notes in send_message tests).
    stored_parts = [{'type': 'text', 'text': content}] if content else []
    mem_block = ''
    if content:
        mems = search_memory(user['userId'], content, limit=5)
        mem_block = render_memory_block(mems)
    prompt = _AGENT_DIRECTIVE + mem_block + content
    image_atts = []          # (name, rel, mime) 供 dispatch 透传
    for rel in attachments:
        name = os.path.basename(rel)
        mime = _image_mime(rel)
        if mime:
            stored_parts.append({'type': 'image', 'name': name, 'path': rel})
            image_atts.append({'name': name, 'path': rel, 'mime': mime})
            continue
        stored_parts.append({'type': 'file', 'name': name, 'path': rel})
        inlined = _read_text_attachment(workspace_path, rel)
        if inlined is not None:
            prompt += f"\n\n[用户上传的文件 {name}]\n```\n{inlined}\n```"
        else:
            abs_path = _safe_workspace_path(workspace_path, rel)
            prompt += f"\n\n[用户上传的文件 {name}，路径：{abs_path}（如需要可用工具读取）]"
    # 图片大小闸门（Task 9）：超限直接 400，不进 dispatch。文件缺失/不可读
    # （OSError）不拦——交给 _build_image_parts 的 file:// 降级，缺图不 500
    # （test_image_missing_file_no_500）。
    for img in image_atts:
        ap_ = _safe_workspace_path(workspace_path, img['path'])
        try:
            oversize = ap_ and os.path.getsize(ap_) > IMAGE_MAX_BYTES
        except OSError:
            oversize = False
        if oversize:
            return jsonify({'error': 'image too large (max 5MB)',
                            'code': 'IMAGE_TOO_LARGE'}), 400

    # @-mentioned files in the message text (F2): inline their contents for the
    # agent with the same text/binary handling as attachments. Agent @mentions
    # (structured agentMentions) and files already attached are skipped; the
    # stored user text keeps the raw `@path` markers so the bubble renders them
    # as clickable file chips (the agent sees both the marker and the content).
    _agent_mention_names = [
        a.get('name') for a in (body.get('agentMentions') or [])
        if isinstance(a, dict) and a.get('name')
    ]
    prompt += inline_file_mentions(
        workspace_path, content,
        agent_names=_agent_mention_names, already_attached=attachments,
    )

    # Export-intent fallback: if the user asks to export a known collection to
    # Excel, do it server-side and deterministically (real platform data), so a
    # real .xlsx lands in outputs/ even when the model doesn't call the MCP tool.
    # The produced file is surfaced via the outputs/ list on session.idle.
    role = user.get('role')
    if is_export_intent(content):
        match = resolve_collection_from_text(content)
        if match:
            collection, label = match
            try:
                res = export_collection_to_xlsx(collection, workspace_path, role=role)
                prompt += (
                    f"\n\n[系统已将「{label}」的 {res['rows']} 条数据导出为文件 {res['path']}，"
                    "用户可在「产出文件」处下载。请简要告知用户已导出，不要重复生成脚本。]"
                )
            except ExportError:
                pass  # unknown collection / no permission → let the agent handle it

    msg_id = 'msg_' + secrets.token_hex(6)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ai_chat_messages (id, session_id, role, content) "
            "VALUES (%s, %s, 'user', %s)",
            (msg_id, sid, json.dumps(stored_parts or [{'type': 'text', 'text': ''}])),
        )
        # 会话标题：仍为默认「新会话」时，用首条用户输入自动命名（用户改过
        # 标题后不再覆盖；批任务/巡检/轨迹分析会话不参与）。
        auto_title = _auto_session_title(content, attachments)
        if auto_title:
            cur.execute(
                "UPDATE ai_chat_sessions SET title = %s WHERE id = %s "
                "AND batch_id IS NULL AND scan_task_id IS NULL "
                "AND COALESCE(kind, 'chat') = 'chat' "
                "AND (title IS NULL OR btrim(title) = '' OR title = '新会话')",
                (auto_title, sid),
            )

    # undo-redo spec §2.2d：rebuild 撤销后首次发送 → 用既有恢复机制把被保留
    # 的历史重放给新 OC 会话（与 _recover_session_and_resend 同一格式）。
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT context_replay_pending FROM ai_chat_sessions "
            "WHERE id = %s AND user_id = %s", (sid, user['userId']))
        _rp = cur.fetchone()
    if _rp and _rp[0]:
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE ai_chat_sessions SET context_replay_pending = FALSE "
                "WHERE id = %s", (sid,))
        _replayed = render_history_block(sid, exclude_msg_id=msg_id)
        if _replayed:
            prompt = _replayed + prompt

    # Per-message model override: composer dropdown sends a `model` field
    # ("<providerID>/<modelID>"). Empty/missing falls back to get_default_chat_model()
    # (which itself may be empty, in which case OpenCode picks its default).
    requested_model = (body.get('model') or '').strip()
    effective_model = requested_model or get_default_chat_model()
    requested_agent = (body.get('agent') or '').strip()
    # requested_variant 已在入口校验；空串=模型默认档位（不覆盖）。
    agent_mentions = body.get('agentMentions')
    if not isinstance(agent_mentions, list):
        agent_mentions = []
    import requests as _requests
    client = _oc_client(sid)
    oc_sid = sess[2]
    logger.info('send_message session=%s oc=%s user=%s model=%s variant=%s '
                'agent=%s attachments=%d',
                sid, oc_sid, user['userId'], effective_model or 'default',
                requested_variant or 'default', requested_agent or 'default',
                len(attachments))

    # Execution audit (execution-audit Spec §9.1): record the attempt at the
    # dispatch boundary — requested vs effective agent/model, prompt hashes,
    # and which augmentations were folded into the effective prompt.
    from utils import execution_audit
    _mentions = _agent_mention_names
    audit_attempt_id = execution_audit.create_attempt(
        session_id=sid, source_type='interactive', operation='send',
        requested_agent=requested_agent or None,
        effective_agent=requested_agent or None,
        agent_resolution='requested' if requested_agent else 'runtime_default',
        requested_model=requested_model or None,
        effective_model=effective_model or None,
        model_resolution='requested' if requested_model
                         else ('session_default' if effective_model
                               else 'runtime_default'),
        raw_user_content=content or '',
        effective_prompt=prompt.strip(),
        prompt_version='chat-v1',
        augmentations={
            'agent_directive': bool(content),
            'memory_injected': bool(mem_block),
            'attachments': [
                {'name': os.path.basename(a), 'path': a,
                 'content_inlined': _read_text_attachment(workspace_path, a) is not None}
                for a in attachments
            ],
            'mentioned_agents': _mentions,
            'export_fallback': bool(is_export_intent(content)),
            'model_variant': requested_variant or None,
        },
        workspace_path=sess[4],
    )
    if audit_attempt_id:
        # 三合一封装（scan+save+def_versions 被动归档）：绕开直接 save+scan
        # 会让归档静默失效、SkillOpt 左栏恒空（护栏 test_manifest_passive_archive_wired）
        execution_audit.collect_and_save_workspace_manifests(audit_attempt_id, sess[4])
        if requested_agent:
            execution_audit.save_manifests(audit_attempt_id, [{
                'kind': 'agent', 'name': requested_agent, 'source': 'runtime_global',
                'injected': False, 'selected': 'requested',
            }])
    # Attach the persistence listener BEFORE dispatching the prompt: OpenCode
    # starts emitting the turn's events (incl. the first assistant message and
    # its tool:'task' part) immediately, and a subscription established after
    # send_prompt_async returns misses them — those events are not replayable.
    # The idle-time REST backfill covers any remainder of this race.
    # 外部 MCP 请求头凭据托管：回合开始前把工作区里的托管服务与库里的当前值对齐
    # （文件 + 运行时推送成对）。只在回合边界做——回合进行中推送会让本步已解析
    # 的工具调用得到 Not connected（探针 S6）。旁路：失败不阻塞发送。
    try:
        mcp_credentials.ensure_session_mcp_fresh(sid, sess[4])
    except Exception:
        logger.warning('mcp credential align failed session=%s', sid, exc_info=True)
    ensure_listener(sid, oc_sid, sess[4])
    try:
        client.send_prompt_async(
            oc_sid, prompt.strip(), model=effective_model, directory=sess[4],
            agent=requested_agent, agent_parts=agent_mentions,
            image_parts=_build_image_parts(workspace_path, image_atts) if image_atts else None,
            variant=requested_variant,
        )
        if audit_attempt_id:
            execution_audit.record_event(
                audit_attempt_id, 'dispatch.ok', session_id=sid,
                payload={'model': effective_model, 'agent': requested_agent})
    except _requests.RequestException as e:
        if audit_attempt_id:
            execution_audit.record_event(
                audit_attempt_id, 'dispatch.failed', session_id=sid,
                status='error', payload={'error': str(e)[:500]})
        logger.warning('send_message OpenCode dispatch failed session=%s oc=%s: %s; '
                       'recovering session', sid, oc_sid, e)
        try:
            oc_sid = _recover_session_and_resend(
                client, sid, sess[4], msg_id, prompt.strip(),
                effective_model, requested_agent, agent_mentions,
                image_parts=_build_image_parts(workspace_path, image_atts) if image_atts else None,
                variant=requested_variant,
            )
        except _requests.RequestException as e2:
            # P0 spec §8.1: a dispatch failure must converge the turn to a
            # structured, retryable error — never a plain 500 that the FE would
            # show as an endless "正在回复". The persisted user message id is
            # returned so the FE retry can clean it up before re-sending.
            logger.error('send_message recovery failed session=%s: %s', sid, e2)
            if audit_attempt_id:
                execution_audit.finish_latest_running(
                    sid, 'failed', error_code='OPENCODE_UNAVAILABLE',
                    error_message=str(e2)[:500])
            stop_listener(sid)
            return jsonify({'error': {
                'code': 'OPENCODE_UNAVAILABLE',
                'message': 'AI 运行时暂时不可用，本轮发送未完成，可点击重试',
                'retryable': True,
                'operation': 'send_message',
                'messageId': msg_id,
            }}), 502
        logger.info('send_message recovered session=%s new_oc=%s', sid, oc_sid)
        if audit_attempt_id:
            execution_audit.record_event(
                audit_attempt_id, 'dispatch.recovered', session_id=sid,
                payload={'new_opencode_session_id': oc_sid})
        stop_listener(sid)
        ensure_listener(sid, oc_sid, sess[4])
    # undo-redo spec §2.4：新回合已被 OC 接受（OC prompt 开头自动提交撤销，
    # E3）——平台侧同步收口，重做窗口关闭。失败不阻断发送。
    try:
        ai_revert.commit_after_dispatch(sid)
    except Exception:
        logger.warning('undo commit hook failed session=%s', sid, exc_info=True)
    return jsonify({
        'messageId': msg_id,
        'model': effective_model or None,
        'variant': requested_variant or None,
        'agent': requested_agent or None,
    }), 202


def _safe_workspace_path(workspace_path: str, rel: str):
    try:
        return safe_resolve(workspace_path, rel)
    except Exception:
        return None


def _read_text_attachment(workspace_path: str, rel: str, max_bytes: int = 200_000):
    """Return decoded text of an uploaded file, or None if missing/binary/too big."""
    abs_path = _safe_workspace_path(workspace_path, rel)
    if not abs_path or not os.path.isfile(abs_path):
        return None
    try:
        if os.path.getsize(abs_path) > max_bytes:
            return None
        with open(abs_path, 'rb') as f:
            raw = f.read()
        return raw.decode('utf-8')
    except (UnicodeDecodeError, OSError):
        return None


# mime -> 扩展名元组：jpg/jpeg 同属 image/jpeg（前端 isImagePath 的 jpe?g
# 与这里必须一致，否则 photo.jpeg 显示图片芯片却落成普通 file part）。
IMAGE_MIMES = {'image/png': ('.png',), 'image/jpeg': ('.jpg', '.jpeg'),
               'image/webp': ('.webp',), 'image/gif': ('.gif',)}
IMAGE_MAX_BYTES = 5 * 1024 * 1024
# Task 8 spike 结论；砍掉场景本代码不存在
IMAGE_PART_MODE = 'dataurl'   # 或 'filepath'


def _image_mime(rel: str):
    ext = os.path.splitext(rel)[1].lower()
    for mime, exts in IMAGE_MIMES.items():
        if ext in exts:
            return mime
    return None


def _build_image_parts(workspace_path, images):
    """images: [{name, path, mime}] → OpenCode file part 入参。URL 形态按 spike；
    dataurl 读文件失败（缺失/权限）降级 file:// 形态，不让发消息 500。"""
    out = []
    for img in images:
        abs_path = _safe_workspace_path(workspace_path, img['path'])
        url = None
        if IMAGE_PART_MODE == 'dataurl' and abs_path and os.path.isfile(abs_path):
            try:
                with open(abs_path, 'rb') as f:
                    b64 = base64.b64encode(f.read()).decode()
                url = f"data:{img['mime']};base64,{b64}"
            except OSError:
                url = None
        if url is None:
            # abs_path 可为 None（非法路径安全解析失败）：file://+'' 降级为
            # 占位 URL，不向上抛 TypeError 打破本函数"不让发消息 500"的约定。
            url = 'file://' + (abs_path or '')
        out.append({'name': img['name'], 'mime': img['mime'], 'url': url})
    return out


def _recover_session_and_resend(client, sid, workspace_path, current_msg_id,
                                prompt, model, agent, agent_parts, image_parts=None,
                                variant=''):
    """OpenCode session 失效时：新建 session + 注入历史 + 更新绑定 + 重发。返回新的 opencode_session_id。"""
    new_oc = client.create_session(directory=workspace_path, title='恢复会话')
    history = render_history_block(sid, exclude_msg_id=current_msg_id)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE ai_chat_sessions SET opencode_session_id=%s WHERE id=%s", (new_oc, sid))
    client.send_prompt_async(new_oc, (history + prompt).strip(), model=model,
                             directory=workspace_path, agent=agent, agent_parts=agent_parts,
                             image_parts=image_parts, variant=variant)
    return new_oc


def _export_filename(title: str) -> str:
    """文件名安全化：替换非法字符/控制符，压缩空白，截 60 字符，加时间戳。"""
    safe = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', (title or '').strip())
    safe = re.sub(r'\s+', '_', safe).strip('._')[:60] or 'session'
    return f"{safe}-{datetime.now().strftime('%Y%m%d-%H%M')}.md"


def _render_export_parts(parts) -> str:
    lines = []
    for p in parts or []:
        if not isinstance(p, dict):
            continue
        t = p.get('type')
        if t == 'text' and p.get('text'):
            lines.append(str(p['text']))
        elif t == 'reasoning' and p.get('text'):
            lines.append(f"<details><summary>🤔 思考过程</summary>\n\n{p['text']}\n\n</details>")
        elif t == 'tool_use':
            try:
                args = json.dumps(p.get('input'), ensure_ascii=False)[:2000]
            except (TypeError, ValueError):
                args = ''
            lines.append(f"<details><summary>🔧 {p.get('name') or 'tool'}</summary>\n\n"
                         f"```json\n{args}\n```\n\n</details>")
        elif t == 'file':
            lines.append(f"- 📎 {p.get('name')}")
        elif t == 'image':
            lines.append(f"- 🖼️ {p.get('name')}")
        elif t == 'subtask_use':
            # 委托子代理占位（chat_persist._flatten_scope 落库形状：subtaskId/
            # agent/description/status/segmentCount）——归档不许静默丢（spec B.1）。
            name = p.get('agent') or p.get('subtaskId') or '子代理'
            lines.append(f"<details><summary>🧩 子代理 {name}（{p.get('status') or '未知'}）</summary>\n\n"
                         f"{p.get('description') or ''}\n\n</details>")
        elif t == 'error' and p.get('text'):
            # 回合级错误留痕（chat_persist scope['error'] 落库形状 {'text'}）。
            lines.append(f"> ⚠️ {p['text']}")
        elif t == 'run_result':
            # run_script 运行结果（ai_chat.run_script 落库形状）。
            extra = '，超时' if p.get('timedOut') else ''
            lines.append(f"- 🧾 {p.get('filename')}（exit {p.get('exitCode')}{extra}）")
    return '\n\n'.join(lines)


def _render_export_markdown(title: str, rows) -> str:
    """rows: [(role, content_parts)] 按 seq 时序。人读归档（区别于 LLM 恢复的
    render_history_block：那个有损、不含工具细节）。"""
    head = (f"# {title}\n\n"
            f"> 导出时间：{datetime.now().strftime('%Y-%m-%d %H:%M')} ｜ 消息数：{len(rows)}\n")
    body = []
    for role, parts in rows:
        who = '🧑 用户' if role == 'user' else '🤖 助手'
        body.append(f"## {who}\n\n{_render_export_parts(parts)}")
    return head + '\n' + '\n\n'.join(body)


# ---------------- 撤销/重做（undo-redo spec §2.3） ----------------
def _undo_error_response(e: 'ai_revert.UndoError'):
    return jsonify({'error': {'code': e.code, 'message': e.message,
                              'retryable': e.retryable,
                              'operation': e.operation}}), e.status


@ai_chat_bp.route('/sessions/<sid>/undo-preview', methods=['GET'])
@login_required
def undo_preview(sid):
    """撤销预览：确认弹窗数据（条数/文件/能力/模式）。只读。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    msg_id = request.args.get('messageId') or ''
    try:
        return jsonify(ai_revert.preview_undo(sid, msg_id))
    except ai_revert.UndoError as e:
        return _undo_error_response(e)


@ai_chat_bp.route('/sessions/<sid>/undo', methods=['POST'])
@write_required
def undo_to_message(sid):
    """撤销到某条用户消息之前：OpenCode revert + 平台行搬 stash（可重做）。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能撤销',
            'retryable': False, 'operation': 'undo',
        }}), 409
    body = request.get_json(force=True) or {}
    msg_id = body.get('messageId') or ''
    try:
        result = ai_revert.undo_from_message(sid, msg_id)
    except ai_revert.UndoError as e:
        return _undo_error_response(e)
    log_operation('update', 'ai_chat_session', sid, sid,
                  f"撤销到消息（{result['deleted']} 条，"
                  f"约 {(result['revert'] or {}).get('fileCount', 0)} 文件）")
    return jsonify(result)


@ai_chat_bp.route('/sessions/<sid>/redo', methods=['POST'])
@write_required
def redo_session_route(sid):
    """重做：恢复最近一次撤销的全部消息（stash 搬回 + unrevert）。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能重做',
            'retryable': False, 'operation': 'redo',
        }}), 409
    try:
        result = ai_revert.redo(sid)
    except ai_revert.UndoError as e:
        return _undo_error_response(e)
    log_operation('update', 'ai_chat_session', sid, sid,
                  f"重做（恢复 {result['deleted']} 条）")
    return jsonify(result)


# ---------------- 会话分叉（2026-12-01 fork design §2.3）----------------
def _fork_error_response(e: 'session_fork.ForkError'):
    payload = {'code': e.code, 'message': e.message,
               'retryable': e.retryable, 'operation': e.operation}
    payload.update(e.extra or {})
    return jsonify({'error': payload}), e.status


@ai_chat_bp.route('/sessions/<sid>/fork', methods=['POST'])
@write_required
def fork_session_route(sid):
    """从某条消息分叉出新会话（异步作业：复制工作区 + OC fork）。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    if sess[3] in ('deleted', 'archived', 'revoked'):
        return jsonify({'error': {
            'code': 'INVALID_STATUS', 'message': '该状态会话不可分叉',
            'retryable': False, 'operation': 'fork',
        }}), 409
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能分叉',
            'retryable': False, 'operation': 'fork',
        }}), 409
    body = request.get_json(silent=True) or {}
    msg_id = (body.get('messageId') or '').strip()
    if not msg_id:
        return jsonify({'error': 'messageId required',
                        'code': 'MESSAGE_REQUIRED'}), 400
    if has_listener(sid):
        return jsonify({'error': {
            'code': 'SESSION_BUSY',
            'message': '回合进行中，请先停止当前回复再分叉',
            'retryable': True, 'operation': 'fork',
        }}), 409
    try:
        job = session_fork.start_fork(sid, msg_id, user['userId'])
    except session_fork.ForkError as e:
        return _fork_error_response(e)
    log_operation('create', 'ai_chat_session', sid, sid,
                  f'发起分叉（消息 {msg_id}，作业 {job["jobId"]}）')
    return jsonify(job), 202


@ai_chat_bp.route('/sessions/<sid>/fork-jobs/<job_id>', methods=['GET'])
@login_required
def fork_job_status(sid, job_id):
    """分叉作业轮询：running/done/failed + 新会话 id（完成时）。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    view = session_fork.get_job_view(sid, job_id)
    if view is None:
        return jsonify({'error': 'fork job not found',
                        'code': 'FORK_JOB_NOT_FOUND'}), 404
    return jsonify(view)


@ai_chat_bp.route('/sessions/<sid>/messages/<mid>/feedback', methods=['POST'])
@login_required
def set_message_feedback(sid, mid):
    """消息点赞/点踩（2026-10-30 第一档 Feature A）。rating 0=清除。"""
    user = flask_g.current_user
    if not _load_session_for_user(sid, user['userId']):
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    body = request.get_json(force=True)
    try:
        rating = int(body.get('rating'))
    except (TypeError, ValueError):
        return jsonify({'error': 'rating must be 1/-1/0', 'code': 'BAD_RATING'}), 400
    if rating not in (1, -1, 0):
        return jsonify({'error': 'rating must be 1/-1/0', 'code': 'BAD_RATING'}), 400
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT role FROM ai_chat_messages WHERE id=%s AND session_id=%s",
                    (mid, sid))
        row = cur.fetchone()
        if not row:
            return jsonify({'error': 'message not found', 'code': 'MESSAGE_NOT_FOUND'}), 404
        if row[0] != 'assistant':
            return jsonify({'error': 'only assistant messages can be rated',
                            'code': 'NOT_ASSISTANT'}), 400
        if rating == 0:
            cur.execute("DELETE FROM ai_chat_message_feedback WHERE message_id=%s", (mid,))
        else:
            cur.execute(
                "INSERT INTO ai_chat_message_feedback (message_id, session_id, rating, updated_at) "
                "VALUES (%s,%s,%s,NOW()) "
                "ON CONFLICT (message_id) DO UPDATE SET rating=EXCLUDED.rating, updated_at=NOW()",
                (mid, sid, rating))
    return jsonify({'messageId': mid, 'rating': rating})


@ai_chat_bp.route('/sessions/<sid>/messages', methods=['GET'])
@login_required
def get_messages(sid):
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404

    since = request.args.get('since')
    before = request.args.get('before')
    # 分页窗口（大数据量优化 §1.1，2026-09-28）：长会话不再全量返回。
    # since（增量轮询）保持既有 id 语义；无 since 的初始加载/向前翻页取
    # 最新 limit 条（窗口内按 seq 时序正序返回），hasMore 标记是否还有
    # 更早历史，前端用 seq 做 before 游标（seq 是单调序列，消息 id 是
    # 随机 token 与时序无关）。
    try:
        limit = int(request.args.get('limit') or 200)
    except ValueError:
        limit = 200
    limit = max(1, min(limit, 1000))
    with get_db() as conn:
        cur = conn.cursor()
        if since:
            cur.execute(
                "SELECT m.id, m.role, m.content, m.created_at, m.meta, m.seq, f.rating "
                "FROM ai_chat_messages m "
                "LEFT JOIN ai_chat_message_feedback f ON f.message_id = m.id "
                "WHERE m.session_id = %s AND m.id > %s "
                "ORDER BY m.seq ASC",
                (sid, since),
            )
            rows = cur.fetchall()
            has_more = False
        else:
            if before:
                cur.execute(
                    "SELECT m.id, m.role, m.content, m.created_at, m.meta, m.seq, f.rating "
                    "FROM ai_chat_messages m "
                    "LEFT JOIN ai_chat_message_feedback f ON f.message_id = m.id "
                    "WHERE m.session_id = %s AND m.seq < %s "
                    "ORDER BY m.seq DESC LIMIT %s",
                    (sid, before, limit + 1),
                )
            else:
                cur.execute(
                    "SELECT m.id, m.role, m.content, m.created_at, m.meta, m.seq, f.rating "
                    "FROM ai_chat_messages m "
                    "LEFT JOIN ai_chat_message_feedback f ON f.message_id = m.id "
                    "WHERE m.session_id = %s "
                    "ORDER BY m.seq DESC LIMIT %s",
                    (sid, limit + 1),
                )
            rows = cur.fetchall()
            has_more = len(rows) > limit
            rows = rows[:limit]
            rows.reverse()  # 窗口内恢复时间正序，与原全量行为一致

        # 撤销态（undo-redo spec §2.3）：任何端打开页面即收敛（重做横幅）。
        # 读态复用编排器的 get_revert_state——与 SSE session.revert 广播
        # 同键名（含 ocMessageId），避免两处字典形状漂移。
        revert = ai_revert.get_revert_state(conn, sid)

    return jsonify({
        'messages': [
            {'id': r[0], 'role': r[1], 'content': r[2],
             'createdAt': r[3].isoformat() if r[3] else None,
             'meta': r[4], 'seq': r[5], 'rating': r[6]}
            for r in rows
        ],
        'hasMore': has_more,
        'revert': revert,
    })


@ai_chat_bp.route('/sessions/<sid>/turns', methods=['GET'])
@login_required
def get_turns(sid):
    """会话大纲（spec 2026-10-25-session-outline §4.1）：用户输入回合投影。

    用户消息在会话内稀疏，不分页一次全量（兜底 LIMIT 500）；preview 为
    单行摘要（text 优先，纯文件给文件名列表），空壳用户消息跳过。
    """
    user = flask_g.current_user
    if not _load_session_for_user(sid, user['userId']):
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, seq, created_at, content FROM ai_chat_messages "
            "WHERE session_id = %s AND role = 'user' ORDER BY seq LIMIT 500",
            (sid,),
        )
        rows = cur.fetchall()
    turns = []
    for r in rows:
        preview = _turn_preview(r[3])
        if preview is None:
            continue
        turns.append({'id': r[0], 'seq': r[1],
                      'createdAt': r[2].isoformat() if r[2] else None,
                      'preview': preview})
    return jsonify({'turns': turns})


_BATCH_DIRECTIVE_PREFIX = (
    '[系统规则] 本会话是无人值守的批处理任务'
)


def _strip_batch_directive(text: str) -> str:
    """剥批任务无人值守指令样板前缀（'…不要向用户复述本规则。'止）；
    非样板开头原样返回。"""
    if not text.startswith(_BATCH_DIRECTIVE_PREFIX):
        return text
    marker = '不要向用户复述本规则。'
    idx = text.find(marker)
    if idx < 0:
        return text
    return text[idx + len(marker):].strip()


def _turn_preview(content, limit=160):
    """从用户消息 content parts 提炼单行预览：text 优先，纯文件给文件名摘要。

    批子会话的存量行以拼装 prompt 落库（开头是无人值守系统规则样板）——
    剥掉已知样板前缀再取预览，让大纲显示用户原文而非系统提示词
    （缺陷修复 2026-11-16；新落库已改存原文，此处兜底存量）。
    返回 None 表示无任何可展示内容（调用方跳过该消息）。
    """
    parts = content if isinstance(content, list) else []
    for p in parts:
        if isinstance(p, dict) and p.get('type') == 'text':
            text = ' '.join(str(p.get('text') or '').split()).strip()
            if text:
                return _strip_batch_directive(text)[:limit]
    names = [str(p.get('name') or '') for p in parts
             if isinstance(p, dict) and p.get('type') == 'file' and p.get('name')]
    if names:
        shown = '、'.join(names[:3])
        if len(names) > 3:
            shown += f' 等 {len(names)} 个'
        return ('📎 ' + shown)[:limit]
    return None


@ai_chat_bp.route('/sessions/<sid>/subtasks/<subtask_id>/messages', methods=['GET'])
@login_required
def get_subtask_messages_route(sid, subtask_id):
    """子代理的完整对话，只读。归属校验靠子代理自己的 root_session_id 一路
    追溯到当前用户，不需要额外确认 sid 就是那个 root（subtaskId 本身已经
    是全局唯一的 OpenCode sessionID，subtask_repo 已经做了归属判断）。"""
    user = flask_g.current_user
    data = get_subtask_messages(subtask_id, owner_user_id=user['userId'])
    if data is None:
        return jsonify({'error': 'subtask not found', 'code': 'SUBTASK_NOT_FOUND'}), 404
    st = data['subtask']
    return jsonify({
        'subtask': {
            'id': st['id'], 'agent': st.get('agent'), 'description': st.get('description'),
            'status': st['status'], 'error': st.get('error_message'),
            'segments': st.get('turn_segments') or [],
        },
        'messages': [
            {'id': m['id'], 'role': m['role'], 'content': m['content'],
             'createdAt': m['created_at'].isoformat() if m.get('created_at') else None,
             'meta': m.get('meta')}
            for m in data['messages']
        ],
        'truncated': data['truncated'],
        'total': data['total'],
    })


@ai_chat_bp.route('/sessions/<sid>/subtasks/<subtask_id>/compact', methods=['POST'])
@write_required
def compact_subtask(sid, subtask_id):
    """压缩一个子代理会话的上下文（task_id 复用场景下，子会话跨多轮迭代
    上下文单调增长，与主会话面临同样的问题——子会话就是普通 OpenCode
    session，summarize 一视同仁）。与主会话 compact 相同的后台线程模式；
    仅对已完结的子任务开放，运行中的子会话压缩会和在跑的回合冲突。
    压缩后用 task_id 续跑依然有效（resume 从总结继续）。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # M3（10 号 §3.5）：父会话为批/编排受控子会话时，其子代理会话可能正被
    # 运行中的父回合驱动（子代理复用），压缩与在跑回合冲突——同样 409
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '父会话正在由后台执行器控制，暂不能压缩其子代理会话',
            'retryable': False,
            'operation': 'compact_subtask',
        }}), 409
    if not sess[2] or not sess[4]:
        return jsonify({'error': '会话尚未关联 OpenCode 工作区', 'code': 'NO_OPENCODE_SESSION'}), 400

    data = get_subtask_messages(subtask_id, owner_user_id=user['userId'])
    if data is None:
        return jsonify({'error': 'subtask not found', 'code': 'SUBTASK_NOT_FOUND'}), 404
    # 归属校验（10 号 §3.5 附带）：子任务必须真属于 URL 中的父会话，
    # 不能仅凭 owner 枚举他人（同 owner 其他会话）的子任务
    if data['subtask'].get('root_session_id') not in (None, sid):
        return jsonify({'error': 'subtask not found', 'code': 'SUBTASK_NOT_FOUND'}), 404
    if data['subtask'].get('status') == 'running':
        return jsonify({'error': '子代理仍在运行中，结束后才能压缩', 'code': 'SUBTASK_RUNNING'}), 409

    body = request.get_json(silent=True) or {}
    model = (body.get('model') or get_default_chat_model() or '').strip()
    provider_id, _, model_id = model.partition('/')
    if not provider_id or not model_id:
        return jsonify({
            'error': '未指定模型：请先在 AI 设置中配置默认对话模型，或在输入区选择模型后再压缩',
            'code': 'MODEL_REQUIRED',
        }), 400

    # 子会话的压缩回合事件经由父会话工作区的事件流到达：ensure_listener 挂上
    # 后，persist_subtasks 会把总结更新进 ai_chat_subtask_messages（SubtaskBubble
    # 重新展开即可看到），浏览器断开也不丢。必须把目标子会话**预注册**进监听器
    # 的追踪状态——新监听器没有历史发现记录（压缩回合不会产生新的 tool:'task'
    # part 触发发现），不预注册的话子会话事件会被当成无关会话直接丢弃。
    ensure_listener(sid, sess[2], sess[4],
                    known_subtasks=[(subtask_id, data['subtask'].get('status'))])

    def _run():
        try:
            _oc_client(sid).summarize_session(
                subtask_id, provider_id, model_id, directory=sess[4])
            logger.info('subtask compact done session=%s subtask=%s model=%s',
                        sid, subtask_id, model)
        except Exception:
            logger.warning('subtask compact failed session=%s subtask=%s model=%s',
                           sid, subtask_id, model, exc_info=True)

    threading.Thread(target=_run, daemon=True, name=f'compact-subtask-{subtask_id}').start()
    return jsonify({'ok': True, 'message': '已开始压缩子代理上下文'})


@ai_chat_bp.route('/sessions/<sid>/subtasks', methods=['GET'])
@login_required
def list_subtasks(sid):
    """P3-B5：列出会话的全部子代理（含状态）——运行中的子代理可见，
    用户据此决定是否单独取消某个子代理。归属校验与 compact 同一模式：
    根会话必须属于当前用户（_load_session_for_user 已按 user_id 过滤），
    子任务按 root_session_id 挂在 URL 中的会话上，不枚举他人数据。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, agent, status, description, created_at, completed_at, "
            "       error_message "
            "FROM ai_chat_subtasks WHERE root_session_id = %s "
            "ORDER BY created_at", (sid,))
        rows = cur.fetchall()
    return jsonify([
        {'id': r[0], 'agent': r[1], 'status': r[2], 'description': r[3],
         'created_at': r[4].isoformat() if r[4] else None,
         'completed_at': r[5].isoformat() if r[5] else None,
         'error_message': r[6]}
        for r in rows
    ])


@ai_chat_bp.route('/sessions/<sid>/subtasks/<subtask_id>/abort', methods=['POST'])
@login_required
def abort_subtask(sid, subtask_id):
    """P3-B5：取消指定的运行中子代理——用户对失控子代理的干预（与主会话
    abort 同一生命线语义），**刻意不加** _execution_controlled 门禁：父会话
    正被批任务/编排 worker 驱动时，用户仍必须能单独叫停其中一个子代理。

    best-effort abort：OpenCode 不可达/子会话已自行结束都不 500——DB 终态
    照常落（残余回合的 idle 事件由监听器忽略或对账收敛），取消结果以
    subtask.status='failed' 为准。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # 归属校验（同 compact_subtask）：子任务必须真属于 URL 中的父会话，
    # 不能仅凭 owner 枚举同 owner 其他会话的子任务
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT status FROM ai_chat_subtasks "
            "WHERE id = %s AND root_session_id = %s", (subtask_id, sid))
        row = cur.fetchone()
    if row is None:
        return jsonify({'error': 'subtask not found', 'code': 'SUBTASK_NOT_FOUND'}), 404
    if row[0] != 'running':
        return jsonify({'error': {
            'code': 'SUBTASK_NOT_RUNNING',
            'message': '子代理已结束，无需取消',
            'retryable': False,
            'operation': 'abort_subtask',
        }}), 409
    # 父会话的 workspace_path 作为 directory；NULL 时传空串（与上游 abort 一致，
    # abort_session 只在非空时带 directory 参数）
    try:
        _oc_client(sid).abort_session(
            subtask_id, directory=(sess[4] or ''))
    except Exception as e:
        logger.warning('abort_subtask no-op session=%s subtask=%s: %s',
                       sid, subtask_id, e)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE ai_chat_subtasks SET status = 'failed', "
            "error_message = '已被用户手动取消', completed_at = NOW() "
            "WHERE id = %s AND status = 'running'", (subtask_id,))
    return jsonify({'aborted': True, 'subtaskId': subtask_id})


def _format_sse(event: str, data: dict) -> str:
    return f"event: {event}\ndata: {json.dumps(data)}\n\n"


def _midturn_snapshot_events(client, opencode_session_id: str, directory: str) -> list:
    """订阅起点的回合快照爆发（2026-10-08 批子会话 subagent 区块不渲染修复）。

    OpenCode 事件不回放：中途挂流（批子会话由 worker 驱动、浏览器随时打开；
    或断线重连）会错过本回合的 message.updated，前端按消息 id 把关的门禁
    随后丢弃该回合全部 part 事件——委托区块/文本一个都不渲染，但任务照常
    跑。这里按 REST 快照补发一爆发，同构于实时事件：message.updated（带
    snapshot 标记，前端据此收编流式目标并置 streaming）+ 逐 part 的
    message.part.updated（前端按 part id 就地重建索引）。

    仅当最近一条 assistant 消息缺 time.completed（回合进行中）才发；已完成
    的回合由持久化历史收敛，无需爆发。REST 失败静默跳过——爆发是增强，
    不是事件流的前提。爆发与实时订阅之间有一个亚秒窗口的事件不重发，
    part 快照本身是幂等 upsert，由后续快照/回合收敛兜底。"""
    if not opencode_session_id:
        # 尚未关联 OC 的会话（创建失败遗留/导入/种子）没有回合可取——直接跳过，
        # 不能让 get_messages(None) 拼出 /session/None/message。
        return []
    try:
        msgs = client.get_messages(opencode_session_id, directory=directory) or []
    except Exception:  # noqa: BLE001
        logger.warning('midturn snapshot fetch failed oc=%s',
                       opencode_session_id, exc_info=True)
        return []
    for m in reversed(msgs):
        info = (m or {}).get('info') or {}
        if info.get('role') != 'assistant':
            continue
        if ((info.get('time') or {}).get('completed')):
            return []          # 最近一条 assistant 已完成：没有进行中的回合
        events = [{'event': 'message.updated',
                   'data': {'properties': {'info': info, 'snapshot': True}}}]
        for p in (m.get('parts') or []):
            events.append({'event': 'message.part.updated',
                           'data': {'properties': {'part': p, 'snapshot': True}}})
        return events
    return []


@ai_chat_bp.route('/sessions/<sid>/tool-calls', methods=['GET'])
@login_required
def get_session_tool_calls(sid):
    """会话的全部工具调用时间线（根会话 + 全部子代理，agent_tool_calls 账本）。

    落账时机：批任务在 worker 持久化时、交互会话在回合收敛时——进行中的
    回合可能尚不完整，前端提供刷新。tool 参数可按工具名过滤。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    tool = (request.args.get('tool') or '').strip() or None
    calls = agent_ledger.list_tool_calls(sid, tool=tool)
    return jsonify({'calls': calls, 'total': len(calls)})


@ai_chat_bp.route('/sessions/<sid>/batch', methods=['GET'])
@login_required
def batch_of_session(sid):
    """批任务子会话 → 所属批次 id(归属校验)。供前端从通知/URL 直开批子会话:
    批子会话不在普通会话列表里,前端需要先选中批次再以轮询方式打开子会话。"""
    user = flask_g.current_user
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT s.batch_id FROM ai_chat_sessions s "
                "WHERE s.id = %s AND s.user_id = %s AND s.batch_id IS NOT NULL",
                (sid, user['userId']),
            )
            row = cur.fetchone()
    if not row:
        return jsonify({'error': 'not a batch child session', 'code': 'NOT_BATCH_CHILD'}), 404
    return jsonify({'batchId': row[0]})


@ai_chat_bp.route('/sessions/<sid>/skill-fit', methods=['GET'])
@login_required
def session_skill_fit(sid):
    """本会话最新 attempt 的拟合摘要（owner 只读，2026-10-01 非目标③）：
    AI 会话页的轻量拟合入口数据源——只回摘要（score/status/stepTotal），
    明细仍在管理页 SkillOpt。无 attempt / 无拟合 → {data: null}。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT a.id FROM ai_execution_attempts a "
                "WHERE a.session_id = %s "
                "ORDER BY a.started_at DESC NULLS LAST LIMIT 1", (sid,))
            row = cur.fetchone()
            if not row:
                return jsonify({'data': None})
            cur.execute(
                "SELECT def_kind, def_name, steps_total, steps_hit, score, status "
                "FROM ai_skill_fit_results WHERE attempt_id = %s "
                "ORDER BY def_kind, def_name", (row[0],))
            cols = ['defKind', 'defName', 'stepsTotal', 'stepsHit', 'score', 'status']
            fits = [dict(zip(cols, r)) for r in cur.fetchall()]
    return jsonify({'data': fits or None})


def _pump_upstream_events(q, client, directory: str):
    """后台线程：把「读上游 SSE」从请求线程里拆出来。

    事件原样入队；EOF / 异常 / 读超时统一以 None 哨兵收尾。请求线程只在
    q.get(timeout=SSE_PING_SEC) 上有界等待，空转即向客户端发 ping——两头的
    死连接（浏览器已关 / OpenCode 挂死）都能在有限时间内被发现并释放线程。
    上游结束时主循环收流，浏览器 EventSource 自动重连（订阅起点快照爆发 +
    _syncAfterReconnect 的收敛语义与断线场景完全一致，不新造状态机）。
    """
    try:
        for evt in client.subscribe_events(
                directory=directory, read_timeout=SSE_UPSTREAM_READ_TIMEOUT):
            q.put(evt)
    except Exception:  # noqa: BLE001 —— 上游断开/超时统一走哨兵，主循环决定收流
        logger.info('sse upstream ended dir=%s', directory, exc_info=True)
    finally:
        q.put(None)


def _pump_bus_events(bus_q, out_q):
    """平台侧事件（session.revert 等）转发进主流队列；unregister 后以 None 收尾。"""
    while True:
        item = bus_q.get()
        if item is None:
            break
        out_q.put(item)


@ai_chat_bp.route('/sessions/<sid>/events', methods=['GET'])
@login_required_sse
def sse_events(sid):
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404

    opencode_session_id = sess[2]
    client = _oc_client(sid)

    # SSE 并发准入：占满时立刻 503（浏览器重连退避），绝不把 REST 可用的线程也吃掉
    slot = acquire_sse_slot()
    if slot is None:
        return jsonify({'error': {
            'code': 'SSE_CAPACITY',
            'message': 'AI 事件流并发已满，请稍后重试',
            'retryable': True,
        }}), 503, {'Retry-After': '3', 'X-Accel-Buffering': 'no'}

    def generate():
        # OpenCode text parts arrive as full snapshots keyed by part id; track the
        # latest snapshot per assistant part so we can persist on session.idle.
        # subscribe_events(directory=...) is scoped to this session's workspace;
        # we still filter by session id below as a guard.
        # Track the latest snapshot of each assistant part (text + tool) keyed by
        # part id, preserving arrival order, so the persisted message matches the
        # live stream — including rendered tool results (e.g. query_collection).
        state = new_state()
        bus_q = None
        logger.info('sse stream open session=%s oc=%s', sid, opencode_session_id)
        try:
            # 订阅锚点：先把本会话的 OpenCode sessionID 告诉前端——事件携带
            # 的是 OC 内部 id，与订阅用的平台会话 id 不同，前端事件归属路由
            # （把子代理事件排除在父会话流式状态之外，2026-10-11 子代理区块
            # 缺陷修复）需要这个判据。必须先于快照爆发与实时流，消除子代理
            # 事件先于委托发现到达时的判别竞态。
            # 平台事件总线注册（undo-redo spec §2.6）：ai_revert 提交后
            # broadcast 的 session.revert 帧经 bus_pump 汇入主流队列，其他
            # 已连标签页即时收敛。bus_q 必须先于任何 yield 注册，保证 finally
            # 里的 unregister / None 哨兵总能拿到已绑定的队列。
            bus_q = session_event_bus.register(sid)
            yield _format_sse('session.hello',
                              {'sessionID': opencode_session_id, 'sessionId': sid})
            # 订阅起点先补发进行中回合的快照爆发（见 _midturn_snapshot_events），
            # 再进入实时流。爆发同样喂 apply_event：代理自己的累积状态与前端
            # 同步预热——中途挂流触发的兜底持久化（无后台监听器时）才不会缺
            # 订阅前的那截内容。
            for evt in _midturn_snapshot_events(client, opencode_session_id, sess[4]):
                apply_event(state, evt, opencode_session_id)
                yield _format_sse(evt['event'], evt['data']['properties'])
            q = queue.Queue()
            pump = threading.Thread(
                target=_pump_upstream_events, args=(q, client, sess[4]),
                daemon=True, name=f'sse-pump-{sid[:8]}')
            pump.start()
            # 平台总线转发线程：与 OC pump 并行喂同一个主流队列，帧形一致，
            # 主循环零特判（session.revert 无 sessionID → 相关性闸门放行，
            # apply_event 对未知类型返回 None → 原样转发给前端）。
            bus_pump = threading.Thread(target=_pump_bus_events, args=(bus_q, q),
                                        daemon=True, name=f'sse-bus-{sid[:8]}')
            bus_pump.start()
            deadline = time.monotonic() + SSE_MAX_LIFETIME_SEC
            while True:
                remaining = deadline - time.monotonic()
                if remaining <= 0:
                    logger.info('sse stream max lifetime reached session=%s', sid)
                    return
                try:
                    evt = q.get(timeout=min(SSE_PING_SEC, remaining))
                except queue.Empty:
                    if time.monotonic() >= deadline:
                        logger.info('sse stream max lifetime reached session=%s', sid)
                        return
                    # 空闲心跳：注释帧对 EventSource 不可见，但带填充字节让它
                    # 快速填满死连接缓冲（配合 proxy 写超时秒~分钟级释放线程）。
                    yield ping_frame()
                    continue
                if evt is None:
                    # 上游断开（EOF/异常/读超时）：结束客户端流。浏览器 EventSource
                    # 自动重连，重连路径的快照爆发 + _syncAfterReconnect 负责
                    # 收敛——与旧实现的断线语义一致，只是不再无限期挂住线程。
                    return
                etype = evt.get('event', '')
                props = (evt.get('data') or {}).get('properties') or {}
                ev_sid = event_session_id(props)

                # apply_event is the routing authority — it already knows how to
                # tell a subtask's own events apart from a genuinely unrelated
                # session (and, for a message.part.updated part announcing a new
                # delegation, how to resolve scope even though the part's own
                # sessionID names the *delegate target*, not the owning session).
                # Call it unconditionally: for a truly unrelated session it's a
                # no-op (_resolve_scope returns (None, False) and apply_event
                # returns None immediately), so this is safe. Check `relevant`
                # *after* the call — state['subtasks'] only gains the new entry
                # as a side effect of this same call, so checking beforehand
                # would drop the very event that discovers the subtask.
                sig = apply_event(state, evt, opencode_session_id)

                # 相关性闸门。例外：permission.* 永不因「子代理尚未被发现」被丢
                # ——子代理的 permission.asked 可能早于教我们认它的 task part 到
                # 达（发现依赖该 part 的 metadata.sessionId），丢掉它就等于让一
                # 个正在阻塞中的回合静默挂死（2026-10-14 实测的交互会话挂死形态）。
                # 订阅本身按会话工作区目录隔离（目录与平台会话一一对应），故目录
                # 内的 permission 事件都属于本会话图谱；越界 id 在应答端 fail-closed。
                relevant = (not ev_sid) or (ev_sid == opencode_session_id) \
                    or (ev_sid in state['subtasks']) \
                    or etype.startswith('permission.')
                if not relevant:
                    continue

                if sig in ('idle', 'error'):
                    # Don't persist for a batch child — its worker is the sole
                    # writer (REST, keyed on message ids); persisting here (a
                    # merged turn keyed on a mid-stream turn_msg_id) would
                    # duplicate. Otherwise defer to the background listener when
                    # one owns the session, else persist as a fallback. 'error'
                    # (session.error) must take this path too — after it the
                    # stream may never see idle, and the turn's error part
                    # (chat_persist._flatten_scope) is the only trace the turn
                    # failed at all.
                    if state['turn_msg_id'] and not sess[5] and not has_listener(sid):
                        persist_turn(sid, state)
                    # 动作账本与到位门禁（设计 M2）：与后台监听器的收口互为备份，
                    # 幂等键 (oc_session_id, part_id) 去重，双路径只落一份账。
                    try:
                        from utils import agent_ledger as _al
                        _al.finalize_interactive_turn(sid, opencode_session_id,
                                                      state, get_db=get_db)
                    except Exception:
                        pass
                    state = new_state()

                yield _format_sse(etype, props)
                if time.monotonic() >= deadline:
                    logger.info('sse stream max lifetime reached session=%s', sid)
                    return
        except GeneratorExit:
            return
        except Exception:
            # Upstream OpenCode SSE error/drop — previously vanished, leaving the
            # browser to silently reconnect with no server-side trace.
            logger.exception('sse stream error session=%s oc=%s', sid, opencode_session_id)
            return
        finally:
            slot.release()
            if bus_q is not None:
                session_event_bus.unregister(sid, bus_q)
                bus_q.put(None)      # 收掉 bus 转发线程
            logger.info('sse stream closed session=%s', sid)

    resp = Response(
        stream_with_context(generate()),
        mimetype='text/event-stream',
        headers={'Cache-Control': 'no-cache', 'X-Accel-Buffering': 'no'},
    )
    resp.call_on_close(slot.release)
    return resp


@ai_chat_bp.route('/sessions/<sid>/lsp-formatter', methods=['GET'])
@login_required
def lsp_formatter_status(sid):
    """LSP 活跃服务 + Formatter 目录（透传 OpenCode，工作区维度）。
    LSP 由 OpenCode 按工作区文件类型惰性启动，编辑工具的结果会自动附带
    LSP 诊断（服务端行为）；Formatter 默认全部关闭，需在 OpenCode 配置的
    `formatter` 键里启用。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    client = _oc_client(sid)
    out = {'lsp': [], 'formatters': []}
    try:
        out['lsp'] = client.list_lsp(directory=sess[4])
    except Exception:
        logger.warning('lsp status failed session=%s', sid, exc_info=True)
    try:
        out['formatters'] = client.list_formatters(directory=sess[4])
    except Exception:
        logger.warning('formatter status failed session=%s', sid, exc_info=True)
    return jsonify(out)


@ai_chat_bp.route('/sessions/<sid>/files', methods=['POST'])
@write_required
def upload_file(sid):
    """Upload a file into the session workspace's uploads/ dir."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'error': 'file required', 'code': 'FILE_REQUIRED'}), 400

    workspace_path = sess[4]
    safe_name = safe_filename(f.filename)  # preserves Unicode (e.g. 中文) names
    rel = f"uploads/{safe_name}"
    dest = safe_resolve(workspace_path, rel)  # raises on traversal
    os.makedirs(os.path.dirname(dest), exist_ok=True)
    f.save(dest)
    return jsonify({'name': safe_name, 'path': rel, 'size': os.path.getsize(dest)}), 201


@ai_chat_bp.route('/sessions/<sid>/skills', methods=['POST'])
@write_required
def upload_skill(sid):
    """Install an OpenCode skill zip into <workspace>/.opencode/skills/<name>/.
    OpenCode then discovers it via GET /skill?directory=<workspace>; the chat's
    command palette picks it up after loadPaletteItems refresh."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'error': 'file required', 'code': 'BAD_FILE'}), 400
    try:
        res = extract_skill_zip(sess[4], f)
    except SkillUploadError as e:
        return jsonify({'error': e.message, 'code': e.code}), 400
    return jsonify(res), 201


@ai_chat_bp.route('/sessions/<sid>/files', methods=['GET'])
@login_required
def list_files(sid):
    """List the session's files for the 产出文件 / inputs panels.

    Returns every generated file under the workspace (recursively, tagged
    dir='outputs' under outputs/, else dir='workspace') plus uploads/ inputs
    (dir='uploads'). Excludes nested git repos, noise dirs, dotfiles and the
    per-session opencode.json. Heavy lifting lives in
    utils.workspace_outputs.list_session_files so the admin cross-user endpoint
    and future callers share one scan impl — see §2.7 of the admin 产出文件
    design."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    workspace_path = sess[4]
    if not workspace_path:   # batch child sessions have no workspace dir
        return jsonify({'files': [], 'truncated': False})
    files, truncated = list_session_files(workspace_path)
    return jsonify({'files': files, 'truncated': truncated})


@ai_chat_bp.route('/sessions/<sid>/files/search', methods=['GET'])
@login_required
def search_files(sid):
    """@ 联想服务端文件搜索（含克隆仓库内容）。

    list_files 面向文件抽屉，整棵跳过嵌套 git 仓库（改动归变更文件面板）；
    @ 联想恰恰要触及克隆代码树，故走本端点：同一套排除规则但不跳过嵌套
    仓库，按 q 评分截 top-N，不受 LISTFILES_MAX_FILES 截断影响。q 空时按
    扫描序返回前 N 个（uploads 优先），供输入框裸 @ 唤起展示全集。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    workspace_path = sess[4]
    if not workspace_path:   # batch child sessions have no workspace dir
        return jsonify({'files': [], 'truncated': False})
    try:
        limit = int(request.args.get('limit', 20))
    except (TypeError, ValueError):
        limit = 20
    files, truncated = search_session_files(workspace_path, request.args.get('q', ''),
                                            limit=limit)
    return jsonify({'files': files, 'truncated': truncated})


@ai_chat_bp.route('/sessions/<sid>/changes', methods=['GET'])
@login_required
def list_changes(sid):
    """List files the session changed (added/modified/deleted) in its workspace
    git repos, via git status. Used by the chat's 变更文件 panel."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    if not sess[4]:   # batch child sessions have no workspace dir
        return jsonify({'changes': [], 'truncated': False, 'ok': True})
    changes, truncated, ok = git_changes(sess[4])
    if ok:
        record_session_files(sid, changes)   # 面板刷新顺手维护独立记录
    return jsonify({'changes': changes, 'truncated': truncated, 'ok': ok})


@ai_chat_bp.route('/sessions/<sid>/file-records', methods=['GET'])
@login_required
def session_file_records(sid):
    """会话产出文件的独立记录（ai_chat_session_files）：历次扫描累积的新增/
    修改路径，含首次/最近出现时间。与 /changes 的实时面板互补——这里只读、
    不触发 git 扫描，文件即使后来被还原也保留记录。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    return jsonify({'files': get_session_files(sid)})


@ai_chat_bp.route('/sessions/<sid>/file-records/import', methods=['POST'])
@login_required
def import_session_files(sid):
    """把记录过的会话产出文件按需导入系统 data_files，返回文件 id。
    body: {'paths': [<工作区相对路径>, ...]}。幂等——已导入过的直接返回原 id。
    只允许导入被自动记录过的路径（白名单），见 utils/session_file_import.py。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    if not sess[4]:
        return jsonify({'error': 'session has no workspace', 'code': 'NO_WORKSPACE'}), 400
    paths = (request.get_json(silent=True) or {}).get('paths')
    if not isinstance(paths, list) or not paths:
        return jsonify({'error': 'paths required', 'code': 'PATHS_REQUIRED'}), 400
    if len(paths) > MAX_IMPORT_PATHS:
        return jsonify({'error': f'单次最多导入 {MAX_IMPORT_PATHS} 个文件',
                        'code': 'TOO_MANY'}), 400
    results = import_recorded_files(sid, sess[4], paths,
                                    uploaded_by=user['userId'])
    return jsonify({'results': results})


@ai_chat_bp.route('/sessions/<sid>/changes/expand', methods=['GET'])
@login_required
def expand_change_dir(sid):
    """List the individual files inside a folded `dir/` change entry (large
    brand-new dirs are collapsed in 变更文件; this expands one on demand)."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    rel = request.args.get('dir', '').strip()
    if not rel:
        return jsonify({'error': 'dir required', 'code': 'DIR_REQUIRED'}), 400
    if not sess[4]:
        return jsonify({'files': []})
    try:
        safe_resolve(sess[4], rel.rstrip('/'))  # block traversal; result unused
    except Exception:
        return jsonify({'error': 'bad path', 'code': 'BAD_PATH'}), 400
    return jsonify({'files': expand_untracked_dir(sess[4], rel)})


@ai_chat_bp.route('/sessions/<sid>/diff', methods=['GET'])
@login_required
def file_diff_endpoint(sid):
    """Return a single changed file's diff (modified) or capped content (added).
    Path is validated against the workspace root to block traversal."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    rel = request.args.get('path', '').strip()
    if not rel:
        return jsonify({'error': 'path required', 'code': 'PATH_REQUIRED'}), 400
    try:
        safe_resolve(sess[4], rel)  # raises on traversal; result unused
    except Exception:
        return jsonify({'error': 'bad path', 'code': 'BAD_PATH'}), 400
    return jsonify(file_diff(sess[4], rel))


@ai_chat_bp.route('/sessions/<sid>/preview', methods=['GET'])
@login_required
def preview_file(sid):
    """Return a workspace file's capped text content for in-panel preview. Unlike
    /diff this is git-independent, so it works for 产出文件 under outputs/ (which
    git ignores). Path is validated against the workspace root."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    rel = request.args.get('path', '').strip()
    if not rel:
        return jsonify({'error': 'path required', 'code': 'PATH_REQUIRED'}), 400
    try:
        abs_path = safe_resolve(sess[4], rel)
    except Exception:
        return jsonify({'error': 'bad path', 'code': 'BAD_PATH'}), 400
    if not os.path.isfile(abs_path):
        return jsonify({'error': 'not found', 'code': 'FILE_NOT_FOUND'}), 404
    return jsonify(read_file_preview(abs_path))


@ai_chat_bp.route('/sessions/<sid>/mcp', methods=['GET'])
@login_required
def list_mcp_services(sid):
    """List configured MCP servers + their tools for the chat's MCP 服务 block.
    Deterministic: servers/status from OpenCode, tools from our MCP server — never
    via the model."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    try:
        servers_raw = _oc_client(sid).list_mcp(sess[4])
    except Exception:
        return jsonify({'servers': [], 'error': 'opencode unavailable'})
    try:
        resp = requests.get(f"{MCP_SERVER_URL}/tools", timeout=5)
        resp.raise_for_status()
        our_tools = resp.json()
        if not isinstance(our_tools, list):
            our_tools = []
    except Exception:
        our_tools = []
    servers = [
        {
            'name': name,
            'status': (servers_raw.get(name) or {}).get('status', 'unknown'),
            'tools': our_tools if name == MCP_NAME else [],
        }
        for name in sorted(servers_raw.keys())
    ]
    return jsonify({'servers': servers})


@ai_chat_bp.route('/sessions/<sid>/commands', methods=['GET'])
@login_required
def list_session_commands(sid):
    """List OpenCode commands + skills for the chat's command palette."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    client = _oc_client(sid)
    try:
        commands = [{'name': c['name'], 'description': c.get('description', '')}
                    for c in client.list_commands(sess[4])]
    except Exception:
        commands = []
    try:
        skills = [{'name': s['name'], 'description': s.get('description', '')}
                  for s in client.list_skills(sess[4])]
    except Exception:
        skills = []
    return jsonify({'commands': commands, 'skills': skills})


@ai_chat_bp.route('/sessions/<sid>/command', methods=['POST'])
@write_required
def run_session_command(sid):
    """Run an OpenCode command in the session; its turn streams via the SSE proxy."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # P0 执行所有权（M3）：与 send_message 一致——非终态批/编排子会话由
    # 后台 worker 独家驱动，command 入口同样不得绕过（否则可再开并发 turn）。
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能执行命令',
            'retryable': False,
            'operation': 'run_session_command',
        }}), 409
    body = request.get_json(force=True)
    command = (body.get('command') or '').strip()
    arguments = (body.get('arguments') or '').strip()
    if not command:
        return jsonify({'error': 'command required', 'code': 'COMMAND_REQUIRED'}), 400
    shown = '/' + command + (' ' + arguments if arguments else '')
    msg_id = 'msg_' + secrets.token_hex(6)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ai_chat_messages (id, session_id, role, content) "
            "VALUES (%s, %s, 'user', %s)",
            (msg_id, sid, json.dumps([{'type': 'text', 'text': shown}])),
        )
    # Attach the persistence listener BEFORE the blocking run_command call:
    # run_command waits for the full turn to complete (can be minutes), and SSE
    # events are not replayable — by the time it returns, every event for this
    # turn has already been emitted and lost. ensure_listener is a no-op if a
    # live listener is already running for this session.
    ensure_listener(sid, sess[2], sess[4])
    _oc_client(sid).run_command(
        sess[2], command, arguments, model=get_default_chat_model(), directory=sess[4],
    )
    # undo-redo spec §2.4：新回合已被 OC 接受（OC prompt 开头自动提交撤销，
    # E3）——平台侧同步收口，重做窗口关闭。失败不阻断发送。
    try:
        ai_revert.commit_after_dispatch(sid)
    except Exception:
        logger.warning('undo commit hook failed session=%s', sid, exc_info=True)
    return jsonify({'messageId': msg_id}), 202


@ai_chat_bp.route('/sessions/<sid>/abort', methods=['POST'])
@write_required
def abort_session(sid):
    """Abort the in-flight turn (prompt or command). OpenCode then emits
    session.idle on the SSE so the UI clears its 'thinking' state.

    P0 spec §10.1: idempotent — a repeated call, or one racing the turn's
    natural completion, must succeed (no error, no double abort), and an
    unreachable OpenCode is reported as a no-op rather than a 500."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': {
            'code': 'SESSION_NOT_FOUND', 'message': 'session not found',
            'retryable': False, 'operation': 'abort',
        }}), 404
    stopped = False
    if sess[2]:
        try:
            _oc_client(sid).abort_session(sess[2], directory=sess[4])
            stopped = True
        except requests.RequestException as e:
            logger.warning('abort_session no-op session=%s: %s', sid, e)
    return jsonify({'ok': True, 'stopped': stopped}), 200


@ai_chat_bp.route('/sessions/<sid>/runtime-state', methods=['GET'])
@login_required
def runtime_state(sid):
    """Server-side turn state for reconnect recovery (P0 spec §9.3): after an
    SSE reconnect the FE queries this to decide whether to keep waiting for the
    running turn (resync via message reload) or converge to idle."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': {
            'code': 'SESSION_NOT_FOUND', 'message': 'session not found',
            'retryable': False, 'operation': 'runtime_state',
        }}), 404
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM ai_chat_messages WHERE session_id = %s "
            "ORDER BY created_at DESC LIMIT 1", (sid,))
        row = cur.fetchone()
    running = bool(sess[2]) and sess[3] == 'active' and has_listener(sid)
    return jsonify({
        'sessionId': sid,
        'sessionStatus': sess[3],
        'turnStatus': 'running' if running else 'idle',
        'opencodeSessionId': sess[2],
        'lastMessageId': row[0] if row else None,
        'error': None,
    })


@ai_chat_bp.route('/sessions/<sid>/pending-question', methods=['GET'])
@login_required
def get_pending_question(sid):
    """Rehydrate a still-unanswered `question.asked` (OpenCode's built-in
    interactive multi-choice tool) for this session. Needed because the SSE
    event fires once — a question asked while the browser tab was closed or
    mid-reconnect is otherwise lost forever (unlike batch turns, interactive
    sessions have no server-side accumulation of pending state)."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    try:
        pending = _oc_client(sid).list_questions(directory=sess[4])
    except Exception:
        logger.exception('list_questions failed session=%s', sid)
        return jsonify({'data': None}), 200
    match = next((q for q in pending if q.get('sessionID') == sess[2]), None)
    return jsonify({'data': match}), 200


@ai_chat_bp.route('/sessions/<sid>/questions/<request_id>/reply', methods=['POST'])
@write_required
def reply_question(sid, request_id):
    """Answer a pending question. `request_id` must actually belong to this
    session's own pending list (checked against a fresh `list_questions()`,
    same owned-id-set pattern as `routes/ai.py::delete_my_memory`) — otherwise
    a caller could pass another session's/user's requestID and answer on their
    behalf, since OpenCode's own endpoint doesn't scope by our session/user."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    body = request.get_json(force=True) or {}
    answers = body.get('answers')
    if not isinstance(answers, list) or not answers:
        return jsonify({'error': 'answers is required'}), 400
    client = _oc_client(sid)
    pending = client.list_questions(directory=sess[4])
    match_q = next((q for q in pending
                    if q.get('id') == request_id
                    and q.get('sessionID') == sess[2]), None)
    if not match_q:
        return jsonify({'error': 'question not found', 'code': 'QUESTION_NOT_FOUND'}), 404
    _oc_reply_question(client, sid, request_id, answers, sess[4],
                       match_q.get('sessionID') or '')
    return jsonify({'ok': True}), 200


@ai_chat_bp.route('/sessions/<sid>/questions/<request_id>/reject', methods=['POST'])
@write_required
def reject_question(sid, request_id):
    """Decline a pending question (same ownership check as reply_question)."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    client = _oc_client(sid)
    pending = client.list_questions(directory=sess[4])
    match_q = next((q for q in pending
                    if q.get('id') == request_id
                    and q.get('sessionID') == sess[2]), None)
    if not match_q:
        return jsonify({'error': 'question not found', 'code': 'QUESTION_NOT_FOUND'}), 404
    _oc_reject_question(client, sid, request_id, sess[4],
                        match_q.get('sessionID') or '')
    return jsonify({'ok': True}), 200


def _child_session_agents(client, sess) -> dict:
    """本会话消息流里的子代理：{子会话 OC id: agent 名}。

    授权询问/重水化都发生在回合中途，而 `ai_chat_subtasks` 行要到回合结束才
    落库——中途唯一能拿到「这个 OC 会话是不是本会话委派出去的子代理」的地方
    就是父会话自己的消息流：在跑的 task 工具 part 带着
    `state.metadata.sessionId`（真实子会话 id）与 `state.input.subagent_type`
    （agent 名）。取不到就返回空 dict（fail-closed：宁可让人等一下重开会话，
    也不把别的会话的请求当自家的放行）。"""
    out: dict = {}
    if not sess[2]:
        # 会话未关联 OC（创建失败遗留/导入/DB 种子）：没有消息流可扫，也不该
        # 拿 None 拼 /session/None/message 打 OpenCode（会换回 500 + ERROR 栈）。
        return out
    try:
        raw = client.get_messages(sess[2], directory=sess[4]) or []
    except Exception:
        logger.exception('child session scan failed sid=%s oc=%s', sess[0], sess[2])
        return out

    def _scan(parts):
        for p in parts or []:
            if not isinstance(p, dict):
                continue
            state = p.get('state') or {}
            md = state.get('metadata') or {}
            cid = md.get('sessionId') or md.get('sessionID')
            if cid:
                agent = (state.get('input') or {}).get('subagent_type')
                if cid not in out or (not out[cid] and agent):
                    out[cid] = agent
            if p.get('type') == 'subtask':
                _scan(p.get('parts'))          # 子代理占位 part 里的嵌套部分

    for m in raw:
        info = m.get('info') or {}
        if info.get('role') == 'assistant':
            _scan(m.get('parts'))
    return out


@ai_chat_bp.route('/sessions/<sid>/pending-permission', methods=['GET'])
@login_required
def get_pending_permission(sid):
    """Rehydrate a still-unanswered `permission.asked`（OpenCode 权限门——如
    `external_directory: ask` 下读工作区外的文件）。与 pending-question 同理：
    事件只发一次，浏览器断线/重连期间出现的询问否则永久丢失。无人值守的批
    子会话不走这里（工作区已写项目级 allow / 清扫自动拒绝）。

    归属不止父会话自己：本会话**委派出去的子代理**（子会话）的询问同样浮
    出来——它阻塞的是父回合（父的 task 工具在等子代理返回），只认父会话 id
    会让这类询问在 UI 上永不可见。子代理的条目带 `subtaskAgent` 标注来源。

    bypass 会话上本路径兼任第二道自动放行网（监听器 `_auto_approve_if_bypass`
    线程死亡时的兜底）：逐条 reply 'once'，放行成功的不进响应，失败的保留
    （fail-open 手动卡）。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    client = _oc_client(sid)
    try:
        pending = client.list_permissions(directory=sess[4])
    except Exception:
        logger.exception('list_permissions failed session=%s', sid)
        return jsonify({'data': None, 'items': []}), 200
    # 一个回合可以并发挂起多条（模型一次发多个工具调用，每条工作区外访问
    # 各自询问）。只回第一条的话，其余在 UI 上永不可见、OpenCode 侧却一直
    # 挂着等应答 → 回合静默卡死（2026-10-14 实测）。data 保留首条兼容旧
    # 调用方，items 给全量。
    kids = _child_session_agents(client, sess)
    matches = []
    for q in pending:
        if q.get('sessionID') == sess[2]:
            matches.append(q)
        elif q.get('sessionID') in kids:
            matches.append({**q, 'subtaskAgent': kids.get(q['sessionID'])})
    # bypass 自愈放行（第二道网）：事件侧自动放行依赖持久化监听线程存活，
    # 线程死亡/事件丢失时无人应答、回合卡死——本端点是前端重新拿挂起项的
    # 对账必经路径，顺手补放行。单次索引读 permission_mode（同
    # _auto_approve_if_bypass：询问稀有，保证中途翻转即时生效）。读失败按
    # 非 bypass 处理（fail-open 回落手动卡）；reply 失败的条目保留在响应里
    # （fail-open 手动卡，by design），成功的从响应消失（前端不落 pending）。
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT permission_mode FROM ai_chat_sessions WHERE id=%s",
                        (sid,))
            row = cur.fetchone()
        bypass = bool(row) and row[0] == 'bypass'
    except Exception:
        logger.exception('permission_mode read failed session=%s', sid)
        bypass = False
    if bypass:
        failed = []
        for q in matches:
            try:
                _oc_reply_permission(client, sid, q.get('id'), 'once',
                                     sess[4], q.get('sessionID') or '')
                logger.info('permission auto-approved (bypass rehydrate) '
                            'session=%s request=%s type=%s',
                            sid, q.get('id'), q.get('permission') or 'unknown')
            except Exception as e:
                logger.warning('bypass rehydrate reply failed session=%s request=%s: %s',
                               sid, q.get('id'), e)
                failed.append(q)
        matches = failed
    return jsonify({'data': matches[0] if matches else None, 'items': matches}), 200


@ai_chat_bp.route('/sessions/<sid>/permissions/<request_id>/reply', methods=['POST'])
@write_required
def reply_permission(sid, request_id):
    """应答一个挂起的权限询问。`response` 是 once（仅本次）/ always（该模式
    全局放行，写进 OpenCode 配置）/ reject（本次拒绝，模型继续）。request_id
    必须属于本会话自己的挂起列表（与 reply_question 同款归属校验）。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    body = request.get_json(force=True) or {}
    response = body.get('response')
    if response not in ('once', 'always', 'reject'):
        return jsonify({'error': 'response must be once/always/reject'}), 400
    client = _oc_client(sid)
    pending = client.list_permissions(directory=sess[4])
    # 归属：父会话自己的请求，或本会话委派出去的子代理（子会话）的请求——
    # 子代理的询问阻塞的是父回合的 task 工具，父会话 UI 是唯一能答的地方。
    kids = _child_session_agents(client, sess)

    def _owned(q) -> bool:
        if q.get('id') != request_id:
            return False
        return q.get('sessionID') == sess[2] or q.get('sessionID') in kids

    match_q = next((q for q in pending if _owned(q)), None)
    if not match_q:
        return jsonify({'error': 'permission not found', 'code': 'PERMISSION_NOT_FOUND'}), 404
    _oc_reply_permission(client, sid, request_id, response, sess[4],
                         match_q.get('sessionID') or '')
    return jsonify({'ok': True}), 200


@ai_chat_bp.route('/sessions/<sid>/permission-mode', methods=['PATCH'])
@write_required
def set_permission_mode(sid):
    """会话级 bypass 开关（bypass spec 2026-10-31 §2.2）。'ask'=照常弹权限卡；
    'bypass'=监听器自动放行权限询问（once）。切到 bypass 时立即放行存量挂起
    （含本会话委派的子代理的询问，归属与 reply_permission._owned 同款）。
    backfill 失败时回滚到原模式再 500——「报错=什么都没改」，否则 UI 回滚
    而库已 bypass，监听器照常自动放行，用户被误导。
    批/编排子会话（含终态）一律拒绝：非终态由 worker 独家驱动，终态的
    continue 走批 worker、其权限链自动拒绝 asks——bypass 对它们都是误导。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # _execution_controlled 只覆盖非终态（pending/running/paused）；批/编排
    # 子会话终态（completed/failed/...）也要拒——sess[5]=batch_id, sess[6]=orchestration_run_id
    if _execution_controlled(sess) or bool(sess[5] or sess[6]):
        return jsonify({'error': '批任务受控会话不支持切换 bypass 模式',
                        'code': 'BATCH_CONTROLLED'}), 409
    body = request.get_json(force=True) or {}
    mode = body.get('mode')
    if mode not in ('ask', 'bypass'):
        return jsonify({'error': "mode must be 'ask' or 'bypass'",
                        'code': 'BAD_MODE'}), 400
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT permission_mode FROM ai_chat_sessions WHERE id=%s", (sid,))
        _row = cur.fetchone()
        _prev = (_row[0] if _row else None) or 'ask'
        cur.execute("UPDATE ai_chat_sessions SET permission_mode=%s WHERE id=%s",
                    (mode, sid))
    if mode == 'bypass':
        try:
            client = _oc_client(sid)
            kids = _child_session_agents(client, sess)
            for q in client.list_permissions(directory=sess[4]):
                if q.get('sessionID') != sess[2] and q.get('sessionID') not in kids:
                    continue
                try:
                    _oc_reply_permission(client, sid, q.get('id'), 'once',
                                         sess[4], q.get('sessionID') or '')
                    logger.info('permission auto-approved (bypass toggle backfill) '
                                'session=%s request=%s type=%s',
                                sid, q.get('id'), q.get('permission') or 'unknown')
                except Exception as e:
                    logger.warning('toggle backfill reply failed session=%s request=%s: %s',
                                   sid, q.get('id'), e)
        except Exception:
            # backfill 失败=本次切换整体失败：回滚模式，保证「报错=什么都没改」
            # （否则 UI 回滚 ask 而库已 bypass，监听器照常自动放行，用户被误导）
            with get_db() as conn:
                conn.cursor().execute(
                    "UPDATE ai_chat_sessions SET permission_mode=%s WHERE id=%s",
                    (_prev, sid))
            raise
    return jsonify({'sessionId': sid, 'mode': mode})


@ai_chat_bp.route('/sessions/<sid>/messages/<msg_id>', methods=['DELETE'])
@write_required
def delete_message_onwards(sid, msg_id):
    """真撤销（undo-redo spec §2.3）：OpenCode revert（上下文回退 + 文件按步
    还原）+ 平台行搬入 stash（可重做，下次发送提交）。编辑/重新生成/发送失败
    清理三个调用方共用。响应 = {'deleted', 'revert', 'messages'}。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # M3 门禁（遗留项 5）：非终态批/编排子会话由后台执行器独家驱动，
    # 删消息（Edit/Retry 的前提是独占回合）不得绕过
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能删除消息',
            'retryable': False,
            'operation': 'delete_message',
        }}), 409
    try:
        result = ai_revert.undo_from_message(sid, msg_id)
    except ai_revert.UndoError as e:
        return _undo_error_response(e)
    log_operation('update', 'ai_chat_session', sid, sid,
                  f'删除该消息及之后（撤销 {result["deleted"]} 条）')
    return jsonify(result)


@ai_chat_bp.route('/sessions/<sid>/files/download', methods=['GET'])
@login_required_sse
def download_file(sid):
    """Download any file under the session workspace (path is safe_resolve'd)."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    rel = request.args.get('path', '')
    try:
        abs_path = safe_resolve(sess[4], rel)
    except Exception:
        return jsonify({'error': 'bad path', 'code': 'BAD_PATH'}), 400
    if not os.path.isfile(abs_path):
        return jsonify({'error': 'not found', 'code': 'FILE_NOT_FOUND'}), 404
    return send_file(abs_path, as_attachment=True, download_name=os.path.basename(abs_path))


@ai_chat_bp.route('/sessions/<sid>/export.md', methods=['GET'])
@login_required_sse  # <a download> 直链带不了 Authorization header，兼收 ?access_token=（files/download 同款）
def export_session_markdown(sid):
    """会话归档导出（2026-10-30 第一档 Feature B）。全量不截断。"""
    from urllib.parse import quote
    user = flask_g.current_user
    if not _load_session_for_user(sid, user['userId']):
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("SELECT title FROM ai_chat_sessions WHERE id=%s", (sid,))
        # 所有权校验与 SELECT 之间存在 TOCTOU：会话被并发删除时 fetchone()
        # 返回 None，直接 [0] 会 TypeError→500（查 rows 空分支同款兜底）。
        title = (cur.fetchone() or ['会话'])[0] or '会话'
        cur.execute("SELECT role, content FROM ai_chat_messages "
                    "WHERE session_id=%s ORDER BY seq", (sid,))
        rows = [(r[0], r[1] if isinstance(r[1], list) else []) for r in cur.fetchall()]
    md = _render_export_markdown(title, rows)
    resp = Response(md, mimetype='text/markdown')
    resp.headers['Content-Disposition'] = (
        'attachment; filename="export.md"; filename*=UTF-8\'\''
        + quote(_export_filename(title)))
    return resp


@ai_chat_bp.route('/sessions/<sid>/run', methods=['POST'])
@write_required
def run_script(sid):
    """User-triggered: run a (Python) script in the session workspace to produce
    the actual result file when the agent only gave a script. Deterministic,
    independent of the model. Returns stdout/stderr + files written to outputs/."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # M3 门禁（遗留项 5）：非终态批/编排子会话由后台执行器独家驱动，
    # 手工跑脚本（写工作区 + 落历史消息）不得绕过
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能运行脚本',
            'retryable': False,
            'operation': 'run_script',
        }}), 409
    body = request.get_json(force=True) or {}
    code = body.get('code') or ''
    filename = body.get('filename') or 'script'
    if not code.strip():
        return jsonify({'error': 'code required', 'code': 'CODE_REQUIRED'}), 400
    result = run_python_in_workspace(code, sess[4])

    # Persist the run result as a message so it survives reload (part of history).
    msg_id = 'msg_' + secrets.token_hex(6)
    part = {
        'type': 'run_result',
        'filename': filename,
        'exitCode': result['exitCode'],
        'timedOut': result['timedOut'],
        'stdout': result['stdout'],
        'stderr': result['stderr'],
        'outputFiles': result['outputFiles'],
    }
    # undo-redo spec §2.4：run_script 写平台侧行前收口撤销（该轮不在 OC，
    # OC 到下次 prompt 自然提交）
    try:
        ai_revert.commit_after_dispatch(sid)
    except Exception:
        logger.warning('undo commit hook failed session=%s', sid, exc_info=True)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "INSERT INTO ai_chat_messages (id, session_id, role, content) "
            "VALUES (%s, %s, 'assistant', %s)",
            (msg_id, sid, json.dumps([part])),
        )
    result['messageId'] = msg_id
    return jsonify(result)


@ai_chat_bp.route('/sessions/<sid>/close', methods=['POST'])
@write_required
def close_session(sid):
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # M3 门禁（遗留项 5）：非终态批/编排子会话由后台执行器独家驱动，
    # close 会改 status、停 listener，不得绕过（要停失控任务请走 abort）
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能关闭',
            'retryable': False,
            'operation': 'close_session',
        }}), 409
    if sess[3] in ('archived', 'deleted'):
        return jsonify({'error': '该状态会话不可关闭', 'code': 'INVALID_STATUS'}), 409
    # P0 spec §10.2: 关闭 ≠ 停止回合，但关闭运行中的会话必须先停掉在跑的回合，
    # 否则会留下继续执行、却没人持久化的"孤儿回合"。abort 放在 stop_listener
    # 之前，让监听器还能把被中止回合的尾部事件落库。
    stopped_turn = False
    if sess[2] and has_listener(sid):
        try:
            _oc_client(sid).abort_session(sess[2], directory=sess[4])
            stopped_turn = True
        except requests.RequestException:
            logger.warning('close_session: abort in-flight turn failed session=%s', sid,
                           exc_info=True)
    # close 是软关闭、可 reopen：仅改 status + 停 listener；
    # 保留 token / workspace / OpenCode session，使 reopen 能续上（失效则 M3 重建）。
    stop_listener(sid)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE ai_chat_sessions SET status='closed' WHERE id=%s AND user_id=%s",
                    (sid, user['userId']))
    log_operation('update', 'ai_chat_session', sid, sid, '关闭会话')
    return jsonify({'ok': True, 'status': 'closed', 'stoppedTurn': stopped_turn})


@ai_chat_bp.route('/sessions/<sid>/reopen', methods=['POST'])
@write_required
def reopen_session(sid):
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    if sess[3] == 'archived':
        return jsonify({'error': '已归档会话不可重开', 'code': 'SESSION_ARCHIVED'}), 403
    if sess[3] == 'deleted':
        return jsonify({'error': '已删除会话不可重开', 'code': 'INVALID_STATUS'}), 409
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE ai_chat_sessions SET status = 'active' WHERE id=%s AND user_id=%s",
                    (sid, user['userId']))
    log_operation('update', 'ai_chat_session', sid, sid, '重开会话')
    return jsonify({'ok': True, 'status': 'active'})


@ai_chat_bp.route('/sessions/<sid>/clear', methods=['POST'])
@write_required
def clear_session(sid):
    """清空会话：保留会话本身（行/在列表中可见），但清空对话历史与工作区文件，
    并重置 OpenCode 上下文，使会话恢复成「全新」状态、可立即继续使用。

    与可逆的 close、不可逆的 delete 不同——clear 原地重置：删旧 OpenCode 会话、
    rmtree 工作区并重建脚手架、重新签发 token、新建 OpenCode 会话、删光消息，
    最后置 active。permission_mode 一并重置为 ask（上下文清空=全新会话，
    不继承旧会话的 bypass）。仅本人；archived/deleted 状态不可清空。"""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    if sess[3] in ('archived', 'deleted'):
        return jsonify({'error': '该状态会话不可清空', 'code': 'INVALID_STATUS'}), 409
    # M3 门禁（遗留项 5）：非终态批/编排子会话由后台执行器独家驱动，
    # clear（删 OpenCode 会话/重建工作区/重绑 oc id）不得绕过
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能清空',
            'retryable': False,
            'operation': 'clear_session',
        }}), 409
    old_oc = sess[2]
    # 1) 停监听 + 删旧 OpenCode 会话（先删以释放工作区句柄，Windows 上尤为重要）
    stop_listener(sid)
    client = _oc_client(sid)
    if old_oc:
        try:
            client.delete_session(old_oc)
        except Exception:
            pass  # 404 = 已不存在
    # 2) 清空并重建工作区脚手架（uploads/ outputs/ .gitignore git init）
    cleanup_session_workspace(AI_WORKSPACE_ROOT, user['userId'], sid)
    workspace_path = create_session_workspace(AI_WORKSPACE_ROOT, user['userId'], sid)
    # 3) 重新签发 token（新 TTL）+ 用新 token 重写 opencode.json 的 MCP url
    token = generate_token(sid, AI_MCP_TOKEN_TTL_HOURS)
    mcp_url = f"{MCP_SERVER_URL}/mcp?token={token}"
    write_opencode_config(workspace_path, mcp_name=MCP_NAME, mcp_url=mcp_url,
                          model=get_default_chat_model(), extra_mcp=_external_mcp(),
                          include_internal=internal_mcp_enabled())
    # 4) 新建 OpenCode 会话（绑定重建后的工作区）= 上下文重置
    new_oc = client.create_session(directory=workspace_path, title='新会话')
    # 5) 删历史 + 重绑 opencode_session_id + 置 active
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("DELETE FROM ai_chat_messages WHERE session_id = %s", (sid,))
        cur.execute("DELETE FROM ai_chat_subtasks WHERE root_session_id = %s", (sid,))
        # undo-redo spec §2.4：清空会话＝全新开始，撤销暂存与可重做工作集
        # 一并清掉，重放待办 flag 同步复位（新 OC 会话无需历史重放）
        cur.execute("DELETE FROM ai_chat_message_stash WHERE session_id = %s", (sid,))
        cur.execute("DELETE FROM ai_chat_session_reverts WHERE session_id = %s", (sid,))
        cur.execute(
            "UPDATE ai_chat_sessions SET opencode_session_id = %s, status = 'active', "
            "permission_mode = 'ask', workspace_path = %s, "
            "context_replay_pending = FALSE "
            "WHERE id = %s AND user_id = %s",
            (new_oc, workspace_path, sid, user['userId']),
        )
    log_operation('update', 'ai_chat_session', sid, sid, '清空会话')
    return jsonify({'ok': True, 'status': 'active'})


@ai_chat_bp.route('/sessions/<sid>', methods=['DELETE'])
@write_required
def delete_session(sid):
    """Personal hard-ish delete (distinct from the reopenable `close`): mark the
    session 'deleted' so it leaves the list and can't be reopened, kill its token
    and OpenCode session, and clean up its workspace. The DB row + messages are
    kept for audit; the deletion itself is logged to operation_logs."""
    user = flask_g.current_user
    sess = _load_session_for_user(sid, user['userId'])
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    # M3 门禁（遗留项 5）：非终态批/编排子会话由后台执行器独家驱动，
    # 删除会话（吊销 token/重绑状态）不得绕过（要停失控任务请走 abort）
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能删除会话',
            'retryable': False,
            'operation': 'delete_session',
        }}), 409
    opencode_session_id = sess[2]
    # P0 spec §10.3: 删除存在运行中回合的会话时先发起停止，避免 OpenCode 继续
    # 往一个已删除的会话里执行（abort 幂等、best-effort）。
    if opencode_session_id:
        try:
            _oc_client(sid).abort_session(
                opencode_session_id, directory=sess[4])
        except Exception:
            pass
    stop_listener(sid)
    if opencode_session_id:
        try:
            _oc_client(sid).delete_session(opencode_session_id)
        except Exception:
            pass  # 404 from OpenCode = already gone
    # Security-critical first: kill the token + mark dead so a failed file cleanup
    # (e.g. Windows handle held by OpenCode) can't leave an authenticated session.
    revoke_token(sid)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE ai_chat_sessions SET status = 'deleted' WHERE id = %s AND user_id = %s",
                    (sid, user['userId']))
        # undo-redo spec §2.4：软删不留悬挂可重做工作集（消息行按审计保留不变）
        cur.execute("DELETE FROM ai_chat_message_stash WHERE session_id = %s", (sid,))
        cur.execute("DELETE FROM ai_chat_session_reverts WHERE session_id = %s", (sid,))
    # P0 §7.3 WORKSPACE_CLEANUP_FAILED：清理失败（Windows 句柄占用等）不得
    # 伪装成完全成功——207 多状态返回，token 已吊销、行已标记删除，安全边界不受影响
    cleanup_failed = False
    try:
        cleanup_session_workspace(AI_WORKSPACE_ROOT, user['userId'], sid)
        from config import AI_WORKSPACE_ROOT as _root
        import os as _os
        if _os.path.isdir(_os.path.join(_root, f'user-{user["userId"]}', sid)):
            cleanup_failed = True
    except Exception:
        cleanup_failed = True
    log_operation('delete', 'ai_chat_session', sid, sid, '清空会话' if False else '删除会话')
    if cleanup_failed:
        return jsonify({'ok': True, 'status': 'deleted',
                        'error': {'code': 'WORKSPACE_CLEANUP_FAILED',
                                  'message': '会话已删除，但工作区文件清理失败（可能被占用），可稍后手动清理',
                                  'retryable': True,
                                  'operation': 'delete_session'}}), 207
    return jsonify({'ok': True, 'status': 'deleted'})


# --- Admin governance endpoints (require admin.ai_chat_admin capability) ---


@ai_chat_bp.route('/admin/sessions', methods=['GET'])
@require_permission('admin.ai_chat_admin')
def admin_list_sessions():
    """List all sessions across all users (admin only, max 500)."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, user_id, title, status, last_active_at FROM ai_chat_sessions "
            "WHERE batch_id IS NULL ORDER BY last_active_at DESC NULLS LAST, id DESC LIMIT 500")
        rows = cur.fetchall()
    return jsonify({'sessions': [
        {'id': r[0], 'userId': r[1], 'title': r[2] or '新会话', 'status': r[3],
         'lastActiveAt': r[4].isoformat() if r[4] else None} for r in rows]})


@ai_chat_bp.route('/sessions/<sid>/archive', methods=['POST'])
@require_permission('admin.ai_chat_admin')
def archive_session(sid):
    """Archive any session (admin only)."""
    # M3 门禁（遗留项 5）：非终态批/编排子会话由后台执行器独家驱动，admin
    # 归档（改 status + 停 listener）同样不得绕过。admin 可归档任意用户的
    # 会话，故不按 user_id 过滤、只读行不做 last_active 续期。
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, user_id, opencode_session_id, status, workspace_path, "
            "       batch_id, orchestration_run_id "
            "FROM ai_chat_sessions WHERE id = %s", (sid,))
        sess = cur.fetchone()
    if not sess:
        return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    if _execution_controlled(sess):
        return jsonify({'error': {
            'code': 'BATCH_SESSION_CONTROLLED',
            'message': '批任务子会话正在由后台执行器控制，暂不能归档',
            'retryable': False,
            'operation': 'archive_session',
        }}), 409
    stop_listener(sid)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute("UPDATE ai_chat_sessions SET status='archived' WHERE id=%s", (sid,))
        if cur.rowcount == 0:
            return jsonify({'error': 'session not found', 'code': 'SESSION_NOT_FOUND'}), 404
    log_operation('update', 'ai_chat_session', sid, sid, '归档会话（admin）')
    return jsonify({'ok': True, 'status': 'archived'})



"""AI 会话分叉核心（2026-12-01 fork design §2.2/§2.4）。

三层收敛在一处：①边界解析/消息 id 映射（纯函数）②作业状态 SQL 助手
③复制工作区 + OC 原生 fork/move + 平台行复制的执行器。路由只做守卫与
202/轮询映射。

关键不变量：
- assistant 行 id＝该回合第一条 OC assistant 消息 id（撤销锚点）。fork
  复制出的消息 id 全部重建，因此复制平台行时必须按 created 顺序把源 id
  映射成 fork 后的新 id，否则分叉后的撤销/重做锚点全部失效；
- 源会话工作区 opencode.json 内嵌源 MCP token，复制时排除、新会话重签；
- 代理对 /api/ai/chat/* 非 SSE 请求硬超时 30s，所以复制工作区/OC fork
  全部在后台线程执行，路由只返回 202 + jobId。
"""
import json
import logging
import os
import secrets
import threading
from datetime import datetime, timedelta, timezone

import psycopg2

from config import (
    AI_WORKSPACE_ROOT, AI_MCP_TOKEN_TTL_HOURS, MCP_SERVER_URL,
    get_default_chat_model,
)
from db import get_db
from ai.skills.global_skills import inject_global_skills
from data.mcp_servers import (
    enabled_mcp_config, internal_mcp_enabled, INTERNAL_MCP_NAME,
)
from projects.workspace import (
    create_session_workspace, fork_workspace, write_opencode_config,
    WorkspaceTooLarge,
)

logger = logging.getLogger(__name__)

FORK_TITLE_SUFFIX = '（分叉）'
STALE_JOB_MINUTES = 30


class ForkError(Exception):
    """分叉失败：路由层映射为结构化错误响应（报错＝什么都没改）。"""

    def __init__(self, code: str, message: str, *, status: int = 409,
                 retryable: bool = False, operation: str = 'fork',
                 extra: dict | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.status = status
        self.retryable = retryable
        self.operation = operation
        self.extra = extra or {}


def _client_for(sid: str):
    """会话绑定栈的 OC 客户端（v2 的 fork 方法抛 NotImplementedError →
    执行器自动回退 replay）。"""
    from ai.runtime import registry
    return registry.client_for_session(sid)


# ================================================================ 纯函数
def _oc_index_map(oc_messages) -> dict:
    out = {}
    for i, m in enumerate(oc_messages or []):
        info = (m or {}).get('info') or {}
        mid = info.get('id')
        if mid and mid not in out:
            out[mid] = i
    return out


def _first_oc_user_index(oc_messages) -> int | None:
    for i, m in enumerate(oc_messages or []):
        info = (m or {}).get('info') or {}
        if info.get('role') == 'user' and info.get('id'):
            return i
    return None


def resolve_fork_boundary(rows, copy_upper: int, oc_messages,
                          has_pending_revert: bool = False) -> dict:
    """分叉边界解析（纯函数，独立单测）。

    rows：平台可见行 [{'id','role','seq'}]（seq 升序）；
    copy_upper：复制范围上界（含）；assistant 目标取目标 seq，user 目标取
    seq-1（不复制该提问本身）。

    返回 {'mode': 'native'|'replay', 'oc_boundary': str|None,
          'expected_count': int, 'reason': str|None}。

    oc_boundary＝传给 OC fork 的 messageID（复制严格早于它）；None 表示
    no-body fork（整会话克隆）。expected_count＝该边界下应复制出的消息数，
    执行器用它核验 fork 结果（防 OC 版本漂移静默多拷/少拷）。
    """
    oc = list(oc_messages or [])
    rows = list(rows or [])
    last_visible = rows[-1]['seq'] if rows else None
    if last_visible is None:
        return {'mode': 'native', 'oc_boundary': None,
                'expected_count': len(oc), 'reason': None}
    if copy_upper > last_visible:
        return {'mode': 'replay', 'oc_boundary': None,
                'expected_count': 0, 'reason': 'range-invalid'}
    copied = [r for r in rows if r['seq'] <= copy_upper]
    has_assistant = any(r['role'] == 'assistant' for r in copied)
    if not oc:
        if has_assistant:
            return {'mode': 'replay', 'oc_boundary': None,
                    'expected_count': 0, 'reason': 'oc-empty'}
        return {'mode': 'native', 'oc_boundary': None,
                'expected_count': 0, 'reason': None}
    # 复制范围为空：边界＝第一条 OC user 消息（复制零条）
    if not copied:
        fidx = _first_oc_user_index(oc)
        if fidx is None:
            return {'mode': 'replay', 'oc_boundary': None,
                    'expected_count': 0, 'reason': 'boundary-missing'}
        return {'mode': 'native',
                'oc_boundary': oc[fidx]['info']['id'],
                'expected_count': fidx, 'reason': None}
    # 覆盖全部可见历史：无挂起撤销时整会话 fork（no-body）
    if copy_upper >= last_visible and not has_pending_revert:
        return {'mode': 'native', 'oc_boundary': None,
                'expected_count': len(oc), 'reason': None}
    idx_map = _oc_index_map(oc)
    anchor = None
    for r in copied:
        if r['role'] == 'assistant' and r['id'] in idx_map:
            anchor = r
    if anchor is None:
        if has_assistant:
            return {'mode': 'replay', 'oc_boundary': None,
                    'expected_count': 0, 'reason': 'anchor-missing'}
        fidx = _first_oc_user_index(oc)
        if fidx is None:
            return {'mode': 'replay', 'oc_boundary': None,
                    'expected_count': 0, 'reason': 'boundary-missing'}
        return {'mode': 'native', 'oc_boundary': oc[fidx]['info']['id'],
                'expected_count': fidx, 'reason': None}
    anchor_idx = idx_map[anchor['id']]
    boundary_idx = None
    for i in range(anchor_idx + 1, len(oc)):
        info = (oc[i] or {}).get('info') or {}
        if info.get('role') == 'user' and info.get('id'):
            boundary_idx = i
            break
    if boundary_idx is None:
        # 中段分叉但锚之后没有 OC user 消息：无法表达边界（整会话会多拷）
        return {'mode': 'replay', 'oc_boundary': None,
                'expected_count': 0, 'reason': 'boundary-missing'}
    boundary = oc[boundary_idx]['info']['id']
    # 防御：复制范围内的 assistant 锚若出现在边界之后，说明 OC 顺序与平台
    # 历史错位（历史数据污染），native 复制不可信 → replay
    for r in copied:
        if r['role'] == 'assistant':
            i = idx_map.get(r['id'])
            if i is not None and i >= boundary_idx:
                return {'mode': 'replay', 'oc_boundary': None,
                        'expected_count': 0, 'reason': 'boundary-order'}
    return {'mode': 'native', 'oc_boundary': boundary,
            'expected_count': boundary_idx, 'reason': None}


def build_message_id_map(src_msgs, forked_msgs, expected_count: int) -> dict | None:
    """源 OC 消息 → fork 后消息的 id 映射（按 created 顺序逐位核验）。

    fork 复制出的消息 id 重建、`info.time.created` 保真（E2）。条数或任一位
    时间戳不符即返回 None（调用方回退 replay）——绝不把错位映射写进平台。
    """
    src = list(src_msgs or [])
    forked = list(forked_msgs or [])
    if expected_count is None:
        expected_count = len(src)
    if expected_count > len(src) or len(forked) != expected_count:
        return None
    out = {}
    for i in range(expected_count):
        si = (src[i] or {}).get('info') or {}
        fi = (forked[i] or {}).get('info') or {}
        sc = ((si.get('time') or {}).get('created')) or 0
        fc = ((fi.get('time') or {}).get('created')) or 0
        if sc != fc:
            return None
        if si.get('id') and fi.get('id'):
            out[si['id']] = fi['id']
    return out


def _fork_title(title) -> str:
    base = (title or '新会话').strip() or '新会话'
    while base.endswith(FORK_TITLE_SUFFIX):
        base = base[:-len(FORK_TITLE_SUFFIX)].rstrip()
    return (base + FORK_TITLE_SUFFIX)[:500]


def _new_session_id() -> str:
    return 'sess_' + secrets.token_hex(6)


# ================================================================ 读上下文 / 规划
def _load_source(sid: str) -> dict:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT user_id, opencode_session_id, status, workspace_path, "
            "       title, project_menu_id, branch_id, group_id, "
            "       permission_mode, COALESCE(oc_runtime, 'v1'), "
            "       COALESCE(kind, 'chat'), agent, model "
            "FROM ai_chat_sessions WHERE id = %s", (sid,))
        r = cur.fetchone()
    if r is None:
        raise ForkError('SESSION_NOT_FOUND', 'session not found', status=404)
    return dict(zip(
        ['user_id', 'oc_sid', 'status', 'workspace_path', 'title',
         'project_menu_id', 'branch_id', 'group_id', 'permission_mode',
         'oc_runtime', 'kind', 'agent', 'model'], r))


def plan_fork(sid: str, msg_id: str, *, exclude_job_id: str | None = None) -> dict:
    """读会话/消息/OC 列表并产出分叉计划（同步、只读；路由快速失败用）。

    `exclude_job_id`：执行器内部重规划时排除自己的 running 作业行（否则
    「已有分叉任务进行中」会把自己挡掉）。"""
    src = _load_source(sid)
    if src['status'] in ('deleted', 'archived', 'revoked'):
        raise ForkError('INVALID_STATUS', '该状态会话不可分叉')
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT seq, role FROM ai_chat_messages "
            "WHERE id = %s AND session_id = %s", (msg_id, sid))
        t = cur.fetchone()
        if t is None:
            raise ForkError('MESSAGE_NOT_FOUND', 'message not found', status=404)
        target_seq, target_role = t
        cur.execute(
            "SELECT id, role, seq FROM ai_chat_messages "
            "WHERE session_id = %s ORDER BY seq ASC", (sid,))
        rows = [{'id': r[0], 'role': r[1], 'seq': r[2]} for r in cur.fetchall()]
        cur.execute(
            "SELECT 1 FROM ai_chat_session_reverts WHERE session_id = %s",
            (sid,))
        pending_revert = cur.fetchone() is not None
        if exclude_job_id:
            cur.execute(
                "SELECT 1 FROM ai_chat_session_forks "
                "WHERE source_session_id = %s AND status = 'running' "
                "AND id <> %s", (sid, exclude_job_id))
        else:
            cur.execute(
                "SELECT 1 FROM ai_chat_session_forks "
                "WHERE source_session_id = %s AND status = 'running'", (sid,))
        if cur.fetchone() is not None:
            raise ForkError('FORK_IN_PROGRESS', '该会话已有分叉任务进行中，请稍候')
    copy_upper = target_seq if target_role == 'assistant' else target_seq - 1
    oc_messages = []
    if src['oc_sid']:
        try:
            oc_messages = _client_for(sid).get_messages(
                src['oc_sid'], directory=src['workspace_path'] or '') or []
        except Exception:
            logger.warning('fork plan: get_messages failed sid=%s oc=%s',
                           sid, src['oc_sid'], exc_info=True)
            oc_messages = []
    plan = resolve_fork_boundary(rows, copy_upper, oc_messages, pending_revert)
    if not src['oc_sid']:
        # 无 OC 会话（种子/失败会话）：native 无从谈起，replay 也能保住文本历史
        plan = {'mode': 'replay', 'oc_boundary': None,
                'expected_count': 0, 'reason': 'no-oc-session'}
    plan.update({
        'sid': sid, 'user_id': src['user_id'], 'title': src['title'],
        'workspace_path': src['workspace_path'], 'oc_sid': src['oc_sid'],
        'copy_upper': copy_upper, 'target_role': target_role,
        'oc_messages': oc_messages,
        'message_count': sum(1 for r in rows if r['seq'] <= copy_upper),
        'source': src,
    })
    return plan


# ================================================================ 作业状态
def _load_job(job_id: str) -> dict | None:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, source_session_id, user_id, forked_from_message_id, "
            "       mode, status FROM ai_chat_session_forks WHERE id = %s",
            (job_id,))
        r = cur.fetchone()
    if r is None:
        return None
    return dict(zip(['id', 'source_session_id', 'user_id',
                     'forked_from_message_id', 'mode', 'status'], r))


def _set_phase(job_id: str, phase: str, mode: str | None = None) -> None:
    with get_db() as conn:
        cur = conn.cursor()
        if mode is None:
            cur.execute(
                "UPDATE ai_chat_session_forks SET phase = %s, "
                "updated_at = NOW() WHERE id = %s", (phase, job_id))
        else:
            cur.execute(
                "UPDATE ai_chat_session_forks SET phase = %s, mode = %s, "
                "updated_at = NOW() WHERE id = %s", (phase, mode, job_id))


def _fail_job(job_id: str, code: str, message: str) -> None:
    try:
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE ai_chat_session_forks SET status = 'failed', "
                "error_code = %s, error_message = %s, completed_at = NOW(), "
                "updated_at = NOW() WHERE id = %s AND status = 'running'",
                (code, (message or '')[:1000], job_id))
    except Exception:
        logger.warning('fork job fail-mark failed job=%s', job_id, exc_info=True)


def _complete_job(cur, job_id: str, new_sid: str, mode: str) -> None:
    cur.execute(
        "UPDATE ai_chat_session_forks SET status = 'done', "
        "new_session_id = %s, mode = %s, phase = 'finalizing', "
        "completed_at = NOW(), updated_at = NOW() WHERE id = %s",
        (new_sid, mode, job_id))


def mark_stale_running(minutes: int = STALE_JOB_MINUTES) -> int:
    """进程崩溃兜底：超过 minutes 的 running 作业置 failed（幂等）。"""
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE ai_chat_session_forks SET status = 'failed', "
                "error_code = 'STALE', "
                "error_message = '分叉任务超时未完成（已由启动钩子收口）', "
                "completed_at = NOW(), updated_at = NOW() "
                "WHERE status = 'running' AND created_at < NOW() - "
                "      (%s || ' minutes')::interval", (int(minutes),))
            n = cur.rowcount
    except Exception:
        logger.warning('fork stale mark failed', exc_info=True)
        return 0
    return n or 0


def get_job_view(source_sid: str, job_id: str) -> dict | None:
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, status, phase, mode, new_session_id, error_code, "
            "       error_message FROM ai_chat_session_forks "
            "WHERE id = %s AND source_session_id = %s", (job_id, source_sid))
        r = cur.fetchone()
        if r is None:
            return None
        title = None
        if r[4]:
            cur.execute("SELECT title FROM ai_chat_sessions WHERE id = %s",
                        (r[4],))
            t = cur.fetchone()
            title = t[0] if t else None
    return {'jobId': r[0], 'status': r[1], 'phase': r[2], 'mode': r[3],
            'newSessionId': r[4], 'title': title,
            'error': ({'code': r[5], 'message': r[6]} if r[5] else None)}


# ================================================================ 启动 / 执行
def start_fork(sid: str, msg_id: str, user_id: str) -> dict:
    """守卫+规划后建作业行并起后台线程；返回 202 载荷。"""
    plan = plan_fork(sid, msg_id)
    # 先把该源会话的陈旧 running 收口（部分唯一索引会挡住 insert）
    try:
        with get_db() as conn:
            conn.cursor().execute(
                "UPDATE ai_chat_session_forks SET status = 'failed', "
                "error_code = 'STALE', "
                "error_message = '分叉任务超时未完成（已自动收口）', "
                "completed_at = NOW(), updated_at = NOW() "
                "WHERE source_session_id = %s AND status = 'running' "
                "AND created_at < NOW() - (%s || ' minutes')::interval",
                (sid, int(STALE_JOB_MINUTES)))
    except Exception:
        logger.warning('fork stale sweep failed sid=%s', sid, exc_info=True)
    job_id = 'fork_' + secrets.token_hex(8)
    try:
        with get_db() as conn:
            conn.cursor().execute(
                "INSERT INTO ai_chat_session_forks "
                "(id, source_session_id, user_id, forked_from_message_id, "
                " fork_seq, mode) VALUES (%s, %s, %s, %s, %s, %s)",
                (job_id, sid, user_id, msg_id, plan['copy_upper'],
                 plan['mode']))
    except psycopg2.errors.UniqueViolation:
        raise ForkError('FORK_IN_PROGRESS',
                        '该会话已有分叉任务进行中，请稍候')
    threading.Thread(target=execute_fork, args=(job_id, plan),
                     name=f'fork-{job_id}', daemon=True).start()
    logger.info('fork started job=%s source=%s msg=%s mode=%s rows=%d',
                job_id, sid, msg_id, plan['mode'], plan['message_count'])
    return {'jobId': job_id, 'status': 'running', 'phase': 'copying'}


def _write_fork_config(dst_ws: str, token: str) -> None:
    extra = {}
    try:
        extra = enabled_mcp_config(reserved_names=[INTERNAL_MCP_NAME])
    except Exception:
        logger.warning('fork: load external mcp failed', exc_info=True)
    mcp_url = f"{MCP_SERVER_URL}/mcp?token={token}"
    write_opencode_config(
        dst_ws, mcp_name=INTERNAL_MCP_NAME, mcp_url=mcp_url,
        model=get_default_chat_model(), extra_mcp=extra,
        include_internal=internal_mcp_enabled())
    try:
        inject_global_skills(dst_ws, AI_WORKSPACE_ROOT)
    except Exception:
        logger.warning('fork: inject global skills failed', exc_info=True)


def _safe_delete_oc(client, oc_sid: str) -> None:
    if not oc_sid:
        return
    try:
        client.delete_session(oc_sid)
    except Exception:
        logger.warning('fork compensation delete_session failed oc=%s',
                       oc_sid, exc_info=True)


def _native_fork(client, plan: dict, dst_ws: str):
    """原生 fork + move + id 映射；任一步失败返回 (None, {}) 交给 replay。"""
    src_oc = plan['oc_sid']
    forked_oc = None
    try:
        forked = client.fork_session(
            src_oc, plan['oc_boundary'],
            directory=plan['workspace_path'] or '')
        forked_oc = (forked or {}).get('id')
        if not forked_oc:
            raise RuntimeError('fork_session returned no id')
    except Exception:
        logger.warning('fork native fork_session failed source=%s → replay',
                       plan['sid'], exc_info=True)
        return None, {}
    try:
        client.move_session(forked_oc, dst_ws)
    except Exception:
        logger.warning('fork native move_session failed oc=%s → replay',
                       forked_oc, exc_info=True)
        _safe_delete_oc(client, forked_oc)
        return None, {}
    try:
        forked_msgs = client.get_messages(forked_oc, directory=dst_ws) or []
        id_map = build_message_id_map(
            plan['oc_messages'], forked_msgs, plan['expected_count'])
    except Exception:
        logger.warning('fork native verify failed oc=%s → replay',
                       forked_oc, exc_info=True)
        id_map = None
    if id_map is None:
        logger.warning('fork native id-map mismatch source=%s oc=%s → replay',
                       plan['sid'], forked_oc)
        _safe_delete_oc(client, forked_oc)
        return None, {}
    return forked_oc, id_map


def _insert_session_row(cur, *, new_sid, plan, token, dst_ws, oc_sid, mode):
    src = plan['source']
    expires = datetime.now(timezone.utc) + timedelta(hours=AI_MCP_TOKEN_TTL_HOURS)
    cur.execute(
        "INSERT INTO ai_chat_sessions "
        "(id, user_id, title, workspace_path, session_token, token_expires_at, "
        " project_menu_id, branch_id, group_id, permission_mode, oc_runtime, "
        " agent, model, kind, status, opencode_session_id, "
        " context_replay_pending) "
        "VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, "
        "        'chat', 'active', %s, %s)",
        (new_sid, plan['user_id'], _fork_title(src.get('title')),
         dst_ws, token, expires, src.get('project_menu_id'),
         src.get('branch_id'), src.get('group_id'),
         src.get('permission_mode') or 'ask', src.get('oc_runtime') or 'v1',
         src.get('agent'), src.get('model'), oc_sid, mode == 'replay'))


def _copy_rows(cur, src_sid: str, dst_sid: str, copy_upper: int,
               id_map: dict) -> dict:
    """复制可见行到新会话；返回 {源消息 id: 新消息 id}（feedback 映射用）。

    assistant 行优先用 OC fork 后的新 id（保锚点）；未命中/用户行生成新
    平台 id。meta 置 NULL（不继承源会话 tokens/cost/性能窗口）。"""
    cur.execute(
        "SELECT id, role, content, created_at FROM ai_chat_messages "
        "WHERE session_id = %s AND seq <= %s ORDER BY seq ASC",
        (src_sid, copy_upper))
    remap = {}
    for mid, role, content, created_at in cur.fetchall():
        new_id = id_map.get(mid) if role == 'assistant' else None
        if not new_id:
            new_id = 'msg_' + secrets.token_hex(6)
        remap[mid] = new_id
        cur.execute(
            "INSERT INTO ai_chat_messages "
            "(id, session_id, role, content, meta, created_at) "
            "VALUES (%s, %s, %s, %s, NULL, %s)",
            (new_id, dst_sid, role, json.dumps(content), created_at))
    return remap


def _copy_files(cur, src_sid: str, dst_sid: str) -> int:
    cur.execute(
        "INSERT INTO ai_chat_session_files "
        "(session_id, path, status, data_file_id, first_seen_at, last_seen_at) "
        "SELECT %s, path, status, data_file_id, first_seen_at, last_seen_at "
        "FROM ai_chat_session_files WHERE session_id = %s "
        "ON CONFLICT (session_id, path) DO NOTHING", (dst_sid, src_sid))
    return cur.rowcount or 0


def _copy_feedback(cur, src_sid: str, dst_sid: str, remap: dict) -> int:
    cur.execute(
        "SELECT f.message_id, f.rating FROM ai_chat_message_feedback f "
        "JOIN ai_chat_messages m ON m.id = f.message_id "
        "WHERE m.session_id = %s", (src_sid,))
    n = 0
    for mid, rating in cur.fetchall():
        new_id = remap.get(mid)
        if not new_id:
            continue
        cur.execute(
            "INSERT INTO ai_chat_message_feedback "
            "(message_id, session_id, rating) VALUES (%s, %s, %s) "
            "ON CONFLICT (message_id) DO NOTHING",
            (new_id, dst_sid, rating))
        n += 1
    return n


def execute_fork(job_id: str, plan: dict | None = None) -> None:
    """后台线程主体：copying → forking → finalizing；失败清理补偿。"""
    job = _load_job(job_id)
    if job is None or job['status'] != 'running':
        return
    sid = job['source_session_id']
    new_sid = _new_session_id()
    dst_ws = None
    client = None
    oc_sid = None
    try:
        if plan is None:
            plan = plan_fork(sid, job['forked_from_message_id'],
                             exclude_job_id=job_id)
        _set_phase(job_id, 'copying', plan['mode'])
        src_ws = plan.get('workspace_path')
        if not src_ws or not os.path.isdir(src_ws):
            raise ForkError('NO_WORKSPACE', '源会话工作区不存在，无法复制',
                            status=409)
        try:
            max_mb = int(os.getenv('AI_FORK_WORKSPACE_MAX_MB', '2048') or 0)
        except (TypeError, ValueError):
            max_mb = 2048
        try:
            ws_info = fork_workspace(src_ws, str(
                os.path.join(AI_WORKSPACE_ROOT, plan['user_id'], new_sid)),
                max_mb=max_mb)
        except WorkspaceTooLarge as e:
            raise ForkError(
                'FORK_WORKSPACE_TOO_LARGE',
                f'工作区 {e.size_mb:.0f}MB 超过分叉上限 {e.max_mb}MB，'
                '请联系管理员调整 AI_FORK_WORKSPACE_MAX_MB',
                status=413,
                extra={'sizeMb': round(e.size_mb, 1), 'maxMb': e.max_mb})
        dst_ws = create_session_workspace(
            AI_WORKSPACE_ROOT, plan['user_id'], new_sid)
        token = secrets.token_urlsafe(32)
        _write_fork_config(dst_ws, token)

        _set_phase(job_id, 'forking')
        client = _client_for(sid)
        mode = plan['mode']
        id_map = {}
        if mode == 'native':
            oc_sid, id_map = _native_fork(client, plan, dst_ws)
            if oc_sid is None:
                mode = 'replay'
        if mode == 'replay':
            try:
                oc_sid = client.create_session(directory=dst_ws,
                                               title='分叉会话')
            except Exception as e:
                raise ForkError(
                    'OPENCODE_UNAVAILABLE',
                    'AI 运行时暂时不可用，分叉未完成，请稍后重试',
                    status=502, retryable=True) from e
            id_map = {}

        _set_phase(job_id, 'finalizing', mode)
        with get_db() as conn:
            cur = conn.cursor()
            # 与 undo/clear 串行：避免复制过程中源行被搬进 stash
            cur.execute("SELECT pg_advisory_xact_lock(hashtext(%s))", (sid,))
            _insert_session_row(cur, new_sid=new_sid, plan=plan, token=token,
                                dst_ws=dst_ws, oc_sid=oc_sid, mode=mode)
            remap = _copy_rows(cur, sid, new_sid, plan['copy_upper'], id_map)
            files = _copy_files(cur, sid, new_sid)
            feedback = _copy_feedback(cur, sid, new_sid, remap)
            _complete_job(cur, job_id, new_sid, mode)
        logger.info(
            'fork done job=%s source=%s new=%s mode=%s rows=%d files=%d '
            'feedback=%d ws=%.1fMB oc=%s',
            job_id, sid, new_sid, mode, len(remap), files, feedback,
            ws_info.get('sizeMb') or 0, oc_sid)
    except Exception as e:
        code = e.code if isinstance(e, ForkError) else 'FORK_FAILED'
        message = e.message if isinstance(e, ForkError) else str(e)[:500]
        logger.error('fork failed job=%s source=%s code=%s: %s',
                     job_id, sid, code, message, exc_info=True)
        _fail_job(job_id, code, message)
        if client is not None:
            _safe_delete_oc(client, oc_sid)
        if dst_ws:
            try:
                from projects.workspace import cleanup_session_workspace
                cleanup_session_workspace(AI_WORKSPACE_ROOT,
                                          plan['user_id'], new_sid)
            except Exception:
                logger.warning('fork cleanup workspace failed new=%s',
                               new_sid, exc_info=True)

"""批任务会话人工接管公开入口（无 JWT，接管令牌 + 双层限速）。
公开攻击面收敛于此蓝图（与 kefu_public 同纪律）：全系统未挂 JWT 的路由仅
/auth/login、/kefu/*、/external/takeover/* 三处，评审时按此清单核对。"""
import logging

from flask import Blueprint, jsonify, request, g

from db import get_db
from ai.batch import repo as batch_repo
from ai.sessions import takeover_repo as takeover_repo
from common.rate_limit import RateLimiter

logger = logging.getLogger(__name__)

MAX_PROMPT_CHARS = 20000
READ_PER_MINUTE, READ_PER_DAY = 60, 2000       # 读桶：GET /session 轮询安全
# （前端 3s 轮询 → 20/min；终审 I-1：读/发共桶会让轮询 ~27s 后撞墙、
# ~20 分钟烧光日桶冻结发送）
SEND_PER_MINUTE, SEND_PER_DAY = 10, 200        # 发送桶
IP_PER_MINUTE, IP_PER_DAY = 60, 1000           # IP 桶（固定地板，对齐 kefu）

external_takeover_bp = Blueprint('external_takeover', __name__,
                                 url_prefix='/external/takeover')
_limiter = RateLimiter()

_INVALID = ({'error': '链接无效或已过期'}, 404)


def _client_ip() -> str:
    xff = request.headers.get('X-Forwarded-For', '')
    return xff.split(',')[0].strip() if xff else (request.remote_addr or '')


@external_takeover_bp.after_request
def _no_store(resp):
    resp.headers.setdefault('Cache-Control', 'no-store')
    return resp


def _log_takeover(action: str, target_id: str, target_name: str, description: str):
    """公开蓝图无 g.current_user / g.api_key_info——以令牌属主身份落 oplog
    （operation_log._write_log_row 是显式身份入口；发消息路径频控 10/min，
    一次 users 查询可忽略）。整段 try/except：调用点位于 continue_child
    已提交、worker 已被唤醒之后，oplog 任何一环失败（含前置 users SELECT）
    只留日志，绝不把已成功的接管发送变成 500。"""
    try:
        r = getattr(g, 'takeover', None)
        if not r:
            return
        from common.operation_log import _write_log_row
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT username, role FROM users WHERE id = %s",
                            (r['owner_user_id'],))
                row = cur.fetchone()
        _write_log_row(r['owner_user_id'], row[0] if row else '',
                       (row[1] if row else '') or 'external-takeover',
                       action, 'ai_chat_session', target_id, target_name, description)
    except Exception:
        logger.exception('takeover oplog failed')


def _guard(kind: str):
    """令牌校验 + 限速。失败时直接返回 (body, status)，成功返回 None 并写 g.takeover。
    kind='read'|'send' 分桶（终审 I-1）：GET /session* 走读桶（tkr:），只有
    POST /session/messages 消耗发送预算（tks:）；IP 桶两者共用。"""
    row = takeover_repo.resolve_takeover_token(request.args.get('t'))
    if not row:
        return _INVALID
    if kind == 'send':
        per_minute, per_day = SEND_PER_MINUTE, SEND_PER_DAY
        prefix = 'tks'
    else:
        per_minute, per_day = READ_PER_MINUTE, READ_PER_DAY
        prefix = 'tkr'
    key = f"{prefix}:{row['token_id']}:{_client_ip()}"
    if not _limiter.allow(key, per_minute, per_day):
        return {'error': '请求过于频繁，请稍后再试'}, 429
    if not _limiter.allow(f"tkip:{_client_ip()}", IP_PER_MINUTE, IP_PER_DAY):
        return {'error': '请求过于频繁，请稍后再试'}, 429
    g.takeover = row
    return None


def _readonly_denied() -> dict | None:
    """只读令牌的写侧守卫：resolve 成功且 mode='readonly' 时返回 403 体。
    读侧（GET /session*、大纲）不受影响——只读模式冻结的是输入框/中断，
    会话查看与大纲跳转保留。"""
    r = getattr(g, 'takeover', None)
    if r and (r.get('mode') or 'full') == 'readonly':
        return {'error': {'code': 'READONLY_MODE',
                          'message': '该链接为只读模式，无法接管操作'}}, 403
    return None


def _child_status_fresh() -> str:
    """resolve 时的状态可能陈旧，发送前重读。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT status FROM ai_chat_sessions WHERE id=%s AND batch_id=%s",
                        (g.takeover['session_id'], g.takeover['batch_id']))
            row = cur.fetchone()
    return row[0] if row else ''


@external_takeover_bp.get('/session')
def takeover_session_info():
    denied = _guard('read')
    if denied:
        return denied
    r = g.takeover
    return jsonify({'batchName': r['batch_name'], 'batchSeq': r['batch_seq'],
                    'inputFile': r['batch_input_file'], 'title': r['title'],
                    'childStatus': r['child_status'], 'batchStatus': r['batch_status'],
                    'mode': r.get('mode') or 'full',
                    'expiresAt': r['expires_at'].isoformat()})


@external_takeover_bp.get('/session/messages')
def takeover_messages():
    denied = _guard('read')
    if denied:
        return denied
    r = g.takeover
    # 性能快改批 ④：接管页每 3s 轮询本端点，窗口 500→100 条——多观看者
    # 场景下 500 条全 content 是 payload 线性放大器；repo 默认 limit=500
    # 不动（Open API 子任务消息端点共用，对外契约不变）。
    msgs = batch_repo.get_child_messages(r['session_id'], limit=100)
    return jsonify({
        'childStatus': _child_status_fresh(),
        'messages': [
            {'id': m['id'], 'role': m['role'], 'content': m['content'],
             'createdAt': m['created_at'].isoformat() if m['created_at'] else None}
            for m in msgs['messages']],
        'total': msgs['total'], 'truncated': msgs['truncated'],
    })


@external_takeover_bp.post('/session/messages')
def takeover_send():
    denied = _guard('send')
    if denied:
        return denied
    denied = _readonly_denied()
    if denied:
        return denied
    body = request.get_json(silent=True) or {}
    prompt = body.get('prompt')
    if not isinstance(prompt, str):
        # 公开输入不假设类型：int/list/dict 走类型门 400，而不是 strip() 500
        return {'error': 'prompt required'}, 400
    prompt = prompt.strip()
    if not prompt:
        return {'error': 'prompt required'}, 400
    if len(prompt) > MAX_PROMPT_CHARS:
        return {'error': f'prompt 超过 {MAX_PROMPT_CHARS} 字符上限'}, 400
    status = _child_status_fresh()
    if status in ('pending', 'running'):
        return {'error': {'code': 'TASK_RUNNING',
                          'message': '任务执行中，请外部系统先暂停后再接管'}}, 409
    if status not in ('completed', 'failed', 'cancelled', 'needs_review', 'paused'):
        return _INVALID
    from ai.batch.engine import get_worker
    try:
        batch_repo.continue_child(g.takeover['owner_user_id'], g.takeover['batch_id'],
                                  g.takeover['session_id'], prompt,
                                  repark=(status == 'paused'))
    except ValueError as e:
        return {'error': {'code': 'STATE_CONFLICT', 'message': str(e)}}, 409
    get_worker().notify()
    _log_takeover('ai.batch_takeover_message', g.takeover['session_id'],
                  g.takeover['title'] or '接管会话',
                  f'接管对话 {len(prompt)} 字符（prev_status={status}）')
    return jsonify({'queued': True}), 202


@external_takeover_bp.post('/session/cancel')
def takeover_cancel():
    """接管页中断：执行明显偏差时外部用户可停止当前执行，之后用纠正消息
    续跑（cancelled 在 takeover_send 的放行列表里，同一 OC 会话保留上下文）。
    状态机全权交给 batch_repo.cancel_child（pending/running 置协作式标志由
    worker 收口、paused 同步落 cancelled、终态 ValueError→409），此处不做
    前置状态读——避免先查后改的 TOCTOU 窗口。限速消耗发送桶（写侧动作，
    与消息同预算；人类操作 10/min 足够）。只读令牌 403。"""
    denied = _guard('send')
    if denied:
        return denied
    denied = _readonly_denied()
    if denied:
        return denied
    r = g.takeover
    try:
        landed = batch_repo.cancel_child(r['owner_user_id'], r['batch_id'],
                                         r['session_id'])
    except ValueError as e:
        return {'error': {'code': 'STATE_CONFLICT', 'message': str(e)}}, 409
    if landed is None:
        # resolve 与 cancel 之间批次/会话被删——与无效令牌同一 404 体
        return _INVALID
    from ai.batch.engine import get_worker
    get_worker().notify()
    prev = _child_status_fresh()
    _log_takeover('ai.batch_takeover_cancel', r['session_id'],
                  r['title'] or '接管会话',
                  f'接管中断（post_status={prev or "unknown"}）')
    return jsonify({'queued': True, 'childStatus': prev}), 202

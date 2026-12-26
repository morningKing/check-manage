"""DB layer for ai_chat_batches and their child ai_chat_sessions rows.

Routes are thin; this module owns the SQL.
"""
import uuid
from psycopg2.extras import Json, RealDictCursor

from db import get_db


MAX_FILES_PER_BATCH = 50

# transition_child 的「未传 preview」哨兵：传了 None 表示显式清空，
# 不传表示保持原值（P0 spec §6.1 的 COALESCE 语义由调用方区分）。
_PREVIEW_UNSET = object()

# 批次终态（cancel/计数落定后重算用；'paused' 是非终态中间态）
BATCH_TERMINAL_STATUSES = ('completed', 'partial', 'failed')


def recompute_batch_status_tx(cur, batch_id: str, conn=None,
                              session_id: str | None = None) -> dict:
    """在同一事务/游标里重算批次状态并取回（status + 回调字段）。
    transition_child 用；引擎的 _recompute_batch_status（带回调通知）保持独立。

    P1：批次落终态时在同一事务里追加 batch.status 事件并把回调投入
    delivery outbox（spec §7.1/§7.4）——进程崩溃也不会丢回调。"""
    cur.execute("SELECT done, failed, total FROM ai_chat_batches WHERE id=%s",
                (batch_id,))
    row = cur.fetchone()
    if not row:
        return {}
    done, failed, total = row
    cur.execute(
        "SELECT count(*) FROM ai_chat_sessions WHERE batch_id=%s AND status='paused'",
        (batch_id,))
    paused = cur.fetchone()[0]
    if done + failed == 0 and paused == 0:
        status = 'pending'
    elif done + failed < total and paused > 0:
        status = 'paused'
    elif done + failed < total:
        status = 'running'
    elif failed == total:
        status = 'failed'
    elif done == total:
        status = 'completed'
    else:
        status = 'partial'
    cur.execute(
        "UPDATE ai_chat_batches SET status=%s, "
        "completed_at = CASE WHEN %s = total THEN now() ELSE NULL END "
        "WHERE id=%s RETURNING status, done, failed, total, "
        "callback_url, callback_secret",
        (status, done + failed, batch_id))
    out = dict(zip(('status', 'done', 'failed', 'total',
                    'callback_url', 'callback_secret'), cur.fetchone()))
    if out.get('status') in BATCH_TERMINAL_STATUSES and conn is not None:
        from utils import batch_events as _be
        from utils import delivery_outbox as _outbox
        eid = _be.append_event(
            batch_id, 'batch.status', aggregate_type='batch',
            aggregate_id=batch_id,
            payload={'status': out['status'], 'done': out['done'],
                     'failed': out['failed'], 'total': out['total']},
            conn=conn)
        if out.get('callback_url') and _outbox.outbox_enabled():
            _outbox.enqueue(
                batch_id, target_url=out['callback_url'],
                payload={'event': 'ai_batch_completed', 'batchId': batch_id,
                         'status': out['status'], 'total': out['total'],
                         'done': out['done'], 'failed': out['failed']},
                secret=out.get('callback_secret') or '', event_id=eid,
                conn=conn)
            # H7 回修（10 号 §3.2）：effect 与 outbox 入队同事务登记——
            # conn 传入时 SAVEPOINT 隔离、随外层一起提交/回滚，外层回滚
            # 不再留下孤儿 planned effect
            if session_id:
                from utils import execution_effect as _eff
                _eff.record_effect(session_id, 'callback', f'outbox:{eid}',
                                   batch_id=batch_id, request=eid, conn=conn)
    return out


def transition_child(session_id: str, new_status: str, *, generation: int,
                     error_message: str | None = None,
                     last_message_preview=_PREVIEW_UNSET,
                     gate_status: str | None = None,
                     gate_error: str | None = None,
                     expect_cancel: bool | None = False,
                     expect_pause: bool | None = False,
                     expect_repark: bool | None = False,
                     count: str | None = None,
                     turn_status: str | None = None,
                     fencing_token: int) -> dict | None:
    """P0 CAS 终态转移（ai-harness-p0 spec §6.1）——终态写入的唯一入口。

    WHERE 带 status='running' + execution_generation + cancel/pause/repark
    标志期望；rowcount=0 即写回过期（stale worker / 已被并发收口），返回
    None，调用方不得改状态、计数或消息。rowcount=1 时在同一事务内完成三件
    事再提交：批次计数 +1（count='done'/'failed'）→ 批次状态重算 → active
    turn 收口，消灭「计数已加、状态未写」的中间态。

    `generation` 是 claim 时捕获的 execution_generation；不匹配即 0 行。
    expect_cancel/expect_pause/expect_repark 三态：False=要求未置位
    （done/failed/paused）、True=要求已置位（cancelled / 接管轮 repark）、
    None=不关心（cancel 优先语义下，取消收口不应再被并存的 pause 标志
    挡住；expect_repark=None 供不想被接管标志影响的常规路径显式表态）。
    SET 恒清 continue_repark=false：接管收口（try_repark_transition）在此
    消费掉标志，其余路径本就不该带标志——防御性默认清除，对既有路径无害。
    `fencing_token` **必填**（M6，10 号 §3.3）：worker 路径传 claim 时捕获
    的 token（旧 token 写 0 行）；对账/重定向等"无 claim 权威"路径传决策
    查询里刚读出的当前值（自洽）。不再提供"未传则现读自比"的恒真兜底。
    返回 {'id','batch_id','batch_status','done','failed','total',
    'callback_url','callback_secret'}（batch 字段在 batch_id 为空时缺省）。
    """
    preview = None if last_message_preview is _PREVIEW_UNSET \
        else last_message_preview
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                """
                UPDATE ai_chat_sessions
                   SET status = %s,
                       continue_repark = false,
                       active_turn_id = NULL,
                       error_message = %s,
                       last_message_preview = COALESCE(%s, last_message_preview),
                       gate_status = COALESCE(%s, gate_status),
                       gate_error = %s,
                       gate_checked_at = CASE WHEN %s IS NULL
                                              THEN gate_checked_at ELSE now() END
                 WHERE id = %s
                   AND status = 'running'
                   AND execution_generation = %s
                   AND (%s IS NULL OR cancel_requested = %s)
                   AND (%s IS NULL OR pause_requested = %s)
                   AND (%s IS NULL OR continue_repark = %s)
                   AND fencing_token = %s
                RETURNING id, batch_id
                """,
                (new_status, error_message, preview, gate_status, gate_error,
                 gate_status, session_id, generation,
                 expect_cancel, bool(expect_cancel),
                 expect_pause, bool(expect_pause),
                 expect_repark, bool(expect_repark),
                 int(fencing_token)),
            )
            row = cur.fetchone()
            if not row:
                conn.rollback()
                return None
            sid, batch_id = row[0], row[1]
            if batch_id and count == 'done':
                cur.execute("UPDATE ai_chat_batches SET done = done + 1 "
                            "WHERE id = %s", (batch_id,))
            elif batch_id and count == 'failed':
                cur.execute("UPDATE ai_chat_batches SET failed = failed + 1 "
                            "WHERE id = %s", (batch_id,))
            batch = recompute_batch_status_tx(cur, batch_id, conn=conn,
                                              session_id=sid) \
                if batch_id else {}
            # P1：child.status 事件与状态写入同事务（spec §7.1）
            if batch_id:
                from utils import batch_events as _be
                _be.append_event(batch_id, 'child.status',
                                 aggregate_type='child', aggregate_id=sid,
                                 execution_generation=generation,
                                 payload={'status': new_status,
                                          'gateStatus': gate_status},
                                 conn=conn)
            if turn_status:
                cur.execute(
                    "UPDATE ai_chat_turns SET status = %s, finished_at = NOW(), "
                    "last_event_at = NOW() "
                    "WHERE session_id = %s "
                    "  AND status IN ('accepted','running','recovering')",
                    (turn_status, session_id),
                )
        conn.commit()
    out = {'id': sid, 'batch_id': batch_id}
    out.update(batch or {})
    return out


def read_child_control_state(session_id: str) -> dict | None:
    """读子会话当前控制态（status/两标志/generation/fencing_token）。transition
    返回 None 时由调用方据此决定按 cancel/pause 落终态还是忽略（spec §6.1 表）。
    fencing_token 一并带出：重定向落终态时原样回传（自洽写回，M6）。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, cancel_requested, pause_requested, "
                "execution_generation, fencing_token FROM ai_chat_sessions "
                "WHERE id = %s",
                (session_id,),
            )
            row = cur.fetchone()
    if not row:
        return None
    return {'status': row[0], 'cancel_requested': row[1],
            'pause_requested': row[2], 'execution_generation': row[3],
            'fencing_token': row[4]}


def get_max_files_per_batch() -> int:
    """批任务子会话个数上限（可配置）。

    每个输入文件对应一个子会话，上限存于 ai_settings.max_batch_sessions，
    管理员在 AI 配置页调整。读取失败、未配置或非法值回落到默认
    MAX_FILES_PER_BATCH；最小 1。
    """
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute('SELECT max_batch_sessions FROM ai_settings WHERE id = 1')
            row = cur.fetchone()
        val = int(row[0]) if row and row[0] is not None else MAX_FILES_PER_BATCH
    except Exception:
        return MAX_FILES_PER_BATCH
    return max(1, val)


MAX_SUBAGENT_REUSE = 10


def validate_subagent_reuse(value) -> list:
    """校验批级子代理会话复用名单：agent 名字符串数组（去重、剥空白）。

    空/None 合法（= 不启用）。接受逗号分隔字符串容错。非法抛 ValueError
    （路由回 400）。"""
    if value in (None, []):
        return []
    if isinstance(value, str):
        value = value.split(',')
    if not isinstance(value, list):
        raise ValueError('subagent_reuse 必须是 agent 名数组')
    names = []
    for v in value:
        if not isinstance(v, str) or not v.strip():
            raise ValueError('subagent_reuse 的每项必须是非空 agent 名')
        name = v.strip()
        if len(name) > 200:
            raise ValueError('subagent_reuse 的 agent 名过长（>200）')
        if name not in names:
            names.append(name)
    if len(names) > MAX_SUBAGENT_REUSE:
        raise ValueError(f'subagent_reuse 最多 {MAX_SUBAGENT_REUSE} 个 agent')
    return names


MAX_BATCH_CONCURRENCY = 100
MIN_BATCH_PRIORITY = 0
MAX_BATCH_PRIORITY = 100


def validate_priority(value) -> int:
    """校验批任务优先级：0（默认）~100（最高），数值越大越优先。

    同优先级按创建时间（created_at）+ batch_seq FIFO。None/未传视为 0，
    方便 PATCH 显式清回默认值；bool 是 int 子类，先排除。
    """
    if value is None:
        return 0
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError(f'priority 必须是 {MIN_BATCH_PRIORITY}-{MAX_BATCH_PRIORITY} 的整数')
    if not MIN_BATCH_PRIORITY <= value <= MAX_BATCH_PRIORITY:
        raise ValueError(f'priority 必须是 {MIN_BATCH_PRIORITY}-{MAX_BATCH_PRIORITY} 的整数')
    return value


def validate_max_concurrency(value) -> int | None:
    """校验批级并发上限（新建/编辑对话框入口，2026-10-27）：落
    ai_execution_budgets(scope_type='batch').max_concurrency，调度 claim
    前现读（concurrency_blocked_batches）。None/缺省 = 不限（跟随全局并发
    AI_BATCH_CONCURRENCY）。bool 是 int 子类，先排除（True→1 静默放行太隐晦）。"""
    if value is None:
        return None
    if isinstance(value, bool) or not isinstance(value, int):
        raise ValueError('max_concurrency 必须是 1-100 的整数')
    if not 1 <= value <= MAX_BATCH_CONCURRENCY:
        raise ValueError(f'max_concurrency 必须是 1-{MAX_BATCH_CONCURRENCY} 的整数')
    return value


MAX_BATCH_MODELS = 10


def validate_models(value) -> list | None:
    """校验批多模型列表（多模型分配，2026-10-27）：模型名字符串数组，去空/
    去重保序；空/None 合法（= 单模型批，走既有 model 字段）。≥2 个才轮询
    分配进子会话 model 列。非法抛 ValueError（路由回 400）。"""
    if value in (None, []):
        return None
    if not isinstance(value, list):
        raise ValueError('models 必须是模型名数组')
    names = []
    for v in value:
        if not isinstance(v, str) or not v.strip():
            raise ValueError('models 的每项必须是非空模型名')
        name = v.strip()
        if len(name) > 200:
            raise ValueError('models 的模型名过长（>200）')
        if name not in names:
            names.append(name)
    if len(names) > MAX_BATCH_MODELS:
        raise ValueError(f'models 最多 {MAX_BATCH_MODELS} 个模型')
    return names


def assign_child_models(cur, batch_id: str, models: list | None,
                        seqs: list[int]) -> None:
    """多模型轮询分配（写后调用方自行 commit）：对指定 batch_seq 的子会话
    把 models[seq % len(models)] 写入 ai_chat_sessions.model。models 有效
    长度 <2 时反向清 NULL——派发按「子会话 model 优先，批级回退」，NULL 即
    跟随批级。编辑改模型列表时只重写 pending 子会话（seqs 由调用方圈定），
    运行中/已完成子会话的历史归属不变。"""
    if models and len(models) >= 2:
        for seq in seqs:
            cur.execute(
                "UPDATE ai_chat_sessions SET model = %s "
                "WHERE batch_id = %s AND batch_seq = %s",
                (models[seq % len(models)], batch_id, seq))
    else:
        for seq in seqs:
            cur.execute(
                "UPDATE ai_chat_sessions SET model = NULL "
                "WHERE batch_id = %s AND batch_seq = %s", (batch_id, seq))


def create_batch(user_id: str, *, name: str, prompt: str,
                 template_id: str | None, files: list[dict],
                 scan_task_id: str | None = None,
                 agent: str | None = None,
                 model: str | None = None,
                 provision_repo: str | None = None,
                 provision_ref: str | None = None,
                 action_checks: list | None = None,
                 gate_policy_id: str | None = None,
                 gate_retry: bool | None = None,
                 api_key_id: str | None = None,
                 callback_url: str | None = None,
                 callback_secret: str | None = None,
                 subagent_reuse: list | None = None,
                 models: list | None = None,
                 priority: int = 0) -> dict:
    """Atomically insert a batch + N child sessions.

    `files` is a list of {name, path} dicts where `path` is workspace-relative
    (under batch-staging/...). Each entry may also carry an optional `recordId`
    key: the source record id, stamped into `source_record_id` for scan tasks.
    `scan_task_id` is an optional param linking the batch and its child sessions
    to a scan task (stamped on both the batch row and every child session row —
    the batch-level copy lets the AI 助手 sidebar group scan-task batches apart
    from user-created ones without joining to sessions).
    `agent` is an optional OpenCode agent name to use for this batch.
    `model` is an optional "<providerID>/<modelID>" to run this batch with;
    empty falls back to the global OPENCODE_MODEL / the agent's default.
    `api_key_id` stamps the source API key (open API callers) that created this
    batch; None for UI/scan-task created batches.
    `callback_url`/`callback_secret`: when set, batch_engine POSTs an
    HMAC-signed completion notification to `callback_url` once the batch reaches
    a terminal status, instead of requiring the caller to poll. Configured by
    both internal UI and the Open API.
    `priority`: 批任务调度优先级 0-100（默认 0，越大越优先；同优先级按
    created_at、batch_seq 先进先出）。
    Returns {batch, sessions}.
    """
    priority = validate_priority(priority)
    # 门禁策略引用（spec §8.2）：存在且 enabled 才放行；路由层有同款预检，
    # 这里兜底（开放 API/定时扫描等直达 create_batch 的路径同样拦住）。
    # OC2 双栈（阶段四）：整批子会话钉同一栈（灰度开关，默认 'v1' 行为不变）
    from utils.runtime.registry import default_kind as _oc2_default_kind
    _oc_kind = _oc2_default_kind()
    if gate_policy_id:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT enabled FROM gate_policies WHERE id = %s",
                            (gate_policy_id,))
                row = cur.fetchone()
        if row is None:
            raise ValueError('引用的门禁策略不存在')
        if not row[0]:
            raise ValueError('引用的门禁策略已停用')
    # 0 文件合法:空批壳,后续 append 填充
    max_files = get_max_files_per_batch()
    if len(files) > max_files:
        raise ValueError(f"max {max_files} files per batch")

    batch_id = str(uuid.uuid4())
    # 多模型分配（2026-10-27）：批行存 models 全量列表，model 列保留首模型
    # （兼容既有读者）；≥2 个时子会话按 batch_seq 轮询写 model 列
    if not model and models:
        model = models[0]
    effective_models = models if (models and len(models) >= 2) else None
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "INSERT INTO ai_chat_batches "
                "  (id, user_id, name, prompt, template_id, total, status, agent, model, "
                "   provision_repo, provision_ref, api_key_id, callback_url, callback_secret, "
                "   scan_task_id, action_checks, gate_policy_id, gate_retry, subagent_reuse, models, priority) "
                "VALUES (%s, %s, %s, %s, %s, %s, 'pending', %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                (batch_id, user_id, name, prompt, template_id, len(files), agent, model,
                 provision_repo, provision_ref, api_key_id, callback_url, callback_secret,
                 scan_task_id,
                 Json(action_checks) if action_checks else None,
                 gate_policy_id,
                 gate_retry,
                 Json(subagent_reuse) if subagent_reuse else None,
                 Json(models) if models else None,
                 priority),
            )
            batch = dict(cur.fetchone())
            # callback_secret 永不回显（HMAC 密钥只写不读；与 Open API 出参同口径）
            batch.pop('callback_secret', None)

            sessions = []
            for seq, f in enumerate(files):
                sid = str(uuid.uuid4())
                cur.execute(
                    "INSERT INTO ai_chat_sessions "
                    "  (id, user_id, status, batch_id, batch_seq, batch_input_file, "
                    "   scan_task_id, source_record_id, model, oc_runtime) "
                    "VALUES (%s, %s, 'pending', %s, %s, %s, %s, %s, %s, %s) RETURNING *",
                    (sid, user_id, batch_id, seq, f['path'],
                     scan_task_id, f.get('recordId'),
                     effective_models[seq % len(effective_models)] if effective_models else None,
                     _oc_kind),
                )
                sessions.append(dict(cur.fetchone()))
        conn.commit()
    return {'batch': batch, 'sessions': sessions}


def list_batches(user_id: str, *, page: int, page_size: int,
                 api_key_id: str | None = None) -> dict:
    """列出批任务。

    `api_key_id` 非 None 时**再**按来源密钥圈一层 —— 对外 API 要求严格按密钥隔离。
    传 None 时行为与加这个参数之前完全一致，故 UI / 扫描任务 / 行操作等既有调用点无需改动。
    """
    offset = (page - 1) * page_size
    scope = "WHERE user_id = %s"
    base = [user_id]
    if api_key_id is not None:
        scope += " AND api_key_id = %s"
        base.append(api_key_id)
    # cancelled / paused 计数：failed 里混着 cancelled（取消也计入 failed 聚合），
    # UI 需要「继续运行」按钮的显隐判据 —— cancelled/paused 都可被 resume。
    cancelled_sub = ("(SELECT count(*) FROM ai_chat_sessions s "
                     " WHERE s.batch_id = ai_chat_batches.id AND s.status = 'cancelled')")
    paused_sub = ("(SELECT count(*) FROM ai_chat_sessions s "
                  " WHERE s.batch_id = ai_chat_batches.id AND s.status = 'paused')")
    # 批并发上限（2026-10-27）：随列表下发——编辑对话框从列表行预填，缺了
    # 会把已设上限回显成空、无辜保存即清除
    mc_sub = ("(SELECT b.max_concurrency FROM ai_execution_budgets b "
              " WHERE b.scope_type = 'batch' AND b.scope_id = ai_chat_batches.id"
              "   AND b.enabled)")
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                f"SELECT *, {cancelled_sub} AS cancelled, {paused_sub} AS paused, "
                f"{mc_sub} AS max_concurrency "
                f"FROM ai_chat_batches {scope} "
                "ORDER BY created_at DESC LIMIT %s OFFSET %s",
                (*base, page_size, offset),
            )
            items = [dict(r) for r in cur.fetchall()]
            for _item in items:
                _item.pop('callback_secret', None)
            cur.execute(f"SELECT count(*) AS n FROM ai_chat_batches {scope}", tuple(base))
            total = cur.fetchone()['n']
    return {'items': items, 'total': total, 'page': page, 'pageSize': page_size}


def get_batch_detail(user_id: str, batch_id: str, *,
                     api_key_id: str | None = None,
                     with_sessions: bool = True) -> dict | None:
    """批行 + 子会话列表。`with_sessions=False` 只取批行（`sessions` 恒为空列表）。

    对外查询减压批 ②（2026-12-16）：对外详情接口 `GET /v1/ai-batches/{id}` 只用
    批行（子会话另由 get_children_progress 取），却在这里把全部子会话行查出来
    （每行还带两个门禁子查询）后直接丢弃。外部高频轮询下这是白查的一遍，故给出
    跳过通路；内部路由与各变更操作的默认行为逐字节不变。
    """
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            sql = (
                "SELECT *, "
                "  (SELECT count(*) FROM ai_chat_sessions s "
                "   WHERE s.batch_id = ai_chat_batches.id AND s.status='cancelled') AS cancelled, "
                "  (SELECT count(*) FROM ai_chat_sessions s "
                "   WHERE s.batch_id = ai_chat_batches.id AND s.status='paused') AS paused, "
                "  (SELECT b.max_concurrency FROM ai_execution_budgets b "
                "   WHERE b.scope_type='batch' AND b.scope_id = ai_chat_batches.id "
                "     AND b.enabled) AS max_concurrency "
                "FROM ai_chat_batches WHERE id=%s AND user_id=%s"
            )
            params = [batch_id, user_id]
            if api_key_id is not None:
                sql += " AND api_key_id = %s"
                params.append(api_key_id)
            cur.execute(sql, tuple(params))
            batch = cur.fetchone()
            if not batch:
                return None
            batch = dict(batch)
            batch.pop('callback_secret', None)
            if not with_sessions:
                return {'batch': batch, 'sessions': []}
            cur.execute(
                "SELECT id, status, batch_seq, batch_input_file, workspace_path, "
                "       opencode_session_id, error_message, last_message_preview, model, "
                "       (SELECT count(*) FROM action_expectations e "
                "        WHERE e.scope_id = ai_chat_sessions.id "
                "          AND e.last_status = 'failed') AS gate_failed, "
                "       (SELECT count(*) FROM action_expectations e "
                "        WHERE e.scope_id = ai_chat_sessions.id "
                "          AND e.last_status = 'passed') AS gate_passed "
                "FROM ai_chat_sessions "
                "WHERE batch_id=%s AND deleted_at IS NULL ORDER BY batch_seq",
                (batch_id,),
            )
            sessions = [dict(r) for r in cur.fetchall()]
    return {'batch': batch, 'sessions': sessions}


def delete_batch(user_id: str, batch_id: str, *,
                 api_key_id: str | None = None) -> bool:
    """Returns True if deleted, False if not found.

    Callers MUST run per-session workspace cleanup BEFORE invoking this for
    children that have a workspace_path. See routes for the orchestration.

    `api_key_id` non-None additionally scopes the delete to that source key.
    """
    sql = "DELETE FROM ai_chat_batches WHERE id=%s AND user_id=%s"
    params = [batch_id, user_id]
    if api_key_id is not None:
        sql += " AND api_key_id = %s"
        params.append(api_key_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            deleted = cur.rowcount > 0
            # 批没了，并发上限预算行一并清（scope 唯一索引按 batch_id 定位；
            # 残留虽无害——无 running 会话永不阻塞——但会越积越多）
            if deleted:
                cur.execute("DELETE FROM ai_execution_budgets WHERE scope_type='batch' AND scope_id=%s", (batch_id,))
        conn.commit()
    return deleted


def cancel_batch(user_id: str, batch_id: str, *,
                 api_key_id: str | None = None) -> dict | None:
    """Request cancellation of every pending/running child of a batch.

    Pending children are converted to 'cancelled' on the worker's next
    dispatch tick without ever running (batch_engine._cancel_pending_requests);
    running children are cooperatively aborted mid-poll
    (batch_engine.BatchWorker._await_finished). This function only flips the
    cancel_requested flag — it does not itself touch status/counters, since
    the worker owns every status transition (touching it here too would race
    the worker's own claim/poll cycle).

    Raises ValueError if the batch is already terminal (nothing to cancel).
    Returns updated batch detail, or None if not found / not owned.

    取消不是终局：resume_batch 可以把 cancelled 子任务恢复继续执行。
    对已暂停（paused）的子任务直接落成 cancelled（它们不在 worker 的轮询里，
    只能在路由层同步翻状态），并计入 failed 聚合。
    """
    sql = "SELECT status FROM ai_chat_batches WHERE id=%s AND user_id=%s"
    params = [batch_id, user_id]
    if api_key_id is not None:
        sql += " AND api_key_id = %s"
        params.append(api_key_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
            if not row:
                return None
            if row[0] in ('completed', 'partial', 'failed'):
                raise ValueError('批任务已结束，无法取消')
            cur.execute(
                "UPDATE ai_chat_sessions SET cancel_requested = true "
                "WHERE batch_id = %s AND status IN ('pending', 'running')",
                (batch_id,),
            )
            # 已暂停的子任务不在 worker 的任何扫描路径里（不 claim、不轮询），
            # 中断要在这里同步落成 cancelled。
            cur.execute(
                "UPDATE ai_chat_sessions SET status = 'cancelled', "
                "  error_message = '已被调用方取消' "
                "WHERE batch_id = %s AND status = 'paused'",
                (batch_id,),
            )
            paused_n = cur.rowcount
            if paused_n:
                cur.execute(
                    "UPDATE ai_chat_batches SET failed = failed + %s WHERE id = %s",
                    (paused_n, batch_id),
                )
        conn.commit()
    if paused_n:
        _recompute_batch_status_for(batch_id)
    return get_batch_detail(user_id, batch_id, api_key_id=api_key_id)


def pause_batch(user_id: str, batch_id: str, *,
                api_key_id: str | None = None) -> dict | None:
    """暂停整批仍在排队/运行中的子任务（cancel_requested 的姊妹机制）：

    对 pending/running 的子任务置 pause_requested=true；worker 在下一个调度
    tick（排队的）或轮询周期（运行中的，先 abort OpenCode 回合）把它们落到
    非终态 'paused' —— 不占 failed 计数。之后 resume_batch 可以从原 OpenCode
    会话/工作区续跑（与 cancelled 的 resume 共用同一条路）。

    批次状态立即置 'paused'（给界面即时反馈）；子任务逐个翻成 paused 后，
    _recompute_batch_status 的 paused 计数规则会保持这个状态。

    Raises ValueError if the batch is already terminal or has nothing to pause.
    Returns updated batch detail, or None if not found / not owned.
    """
    sql = "SELECT status FROM ai_chat_batches WHERE id=%s AND user_id=%s"
    params = [batch_id, user_id]
    if api_key_id is not None:
        sql += " AND api_key_id = %s"
        params.append(api_key_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            row = cur.fetchone()
            if not row:
                return None
            if row[0] in ('completed', 'partial', 'failed'):
                raise ValueError('批任务已结束，无法暂停')
            cur.execute(
                "UPDATE ai_chat_sessions SET pause_requested = true "
                "WHERE batch_id = %s AND status IN ('pending', 'running')",
                (batch_id,),
            )
            if cur.rowcount == 0:
                raise ValueError('批任务没有排队或运行中的子任务，无需暂停')
            cur.execute("UPDATE ai_chat_batches SET status = 'paused' WHERE id = %s",
                        (batch_id,))
        conn.commit()
    return get_batch_detail(user_id, batch_id, api_key_id=api_key_id)


# resume_batch 给"停止前已经开跑过"的子任务注入的续跑提示词。措辞要点：
# 明确这是从中断处继续（不是重新开始），并让它先核对工作区/上下文现状。
RESUME_CONTINUE_PROMPT = (
    '上一轮执行被中断。请先查看工作区现状与已有对话上下文，'
    '从中断处继续完成原任务；已完成的部分不要重做，最终给出完整结果。'
)


def resume_batch(user_id: str, batch_id: str, *,
                 api_key_id: str | None = None) -> dict | None:
    """把已停止（cancelled）/已暂停（paused）的子任务恢复为 pending 继续执行——
    「停止后在原来的工作上继续」：

      - 停止/暂停前已开跑（opencode_session_id 非空）：置 continue_prompt，worker
        走 continue 模式，在原 OpenCode 会话/原工作区上续跑，保留全部历史；
      - 排队中被停止/暂停（还没开跑）：正常全新执行原任务。

    只动 cancelled/paused 子任务；failed 的仍走 reset_failed_to_pending（重试）。
    计数回滚只针对 cancelled（paused 从未计入 failed）。重算批次状态
    （paused/terminal → running），调用方负责唤醒 worker。

    Returns updated batch detail, or None if not found / not owned.
    Raises ValueError if the batch has nothing resumable.
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            sql = "SELECT id FROM ai_chat_batches WHERE id=%s AND user_id=%s"
            params = [batch_id, user_id]
            if api_key_id is not None:
                sql += " AND api_key_id = %s"
                params.append(api_key_id)
            cur.execute(sql, tuple(params))
            if not cur.fetchone():
                return None
            # 回滚量要先数：UPDATE 会把行翻成 pending，之后按状态数不到了。
            cur.execute(
                "SELECT count(*) FROM ai_chat_sessions "
                "WHERE batch_id = %s AND status = 'cancelled'",
                (batch_id,),
            )
            cancelled_n = cur.fetchone()[0]
            cur.execute(
                "UPDATE ai_chat_sessions "
                "SET status='pending', error_message=NULL, cancel_requested=false, "
                "    pause_requested=false, execution_generation = execution_generation + 1, "
                "    continue_prompt = CASE WHEN opencode_session_id IS NOT NULL "
                "                           THEN %s ELSE NULL END "
                "WHERE batch_id = %s AND status IN ('cancelled', 'paused')",
                (RESUME_CONTINUE_PROMPT, batch_id),
            )
            count = cur.rowcount
            # 竞态矩阵（P0 §12）：cancel_batch 只对 pending 行置标志，worker
            # 未及 pre-claim 时会留下「pending 且 cancel_requested=true」——
            # resume 必须一并清除，否则该行被 claim 后立即取消（僵死组合）。
            # 放在 count 捕获之后：rowcount 属于上一条 UPDATE
            cur.execute(
                "UPDATE ai_chat_sessions SET cancel_requested = false, "
                "    pause_requested = false "
                "WHERE batch_id = %s AND status = 'pending' "
                "  AND (cancel_requested OR pause_requested)",
                (batch_id,),
            )
            if count and cancelled_n:
                cur.execute(
                    "UPDATE ai_chat_batches SET failed = failed - %s WHERE id = %s",
                    (cancelled_n, batch_id),
                )
        conn.commit()
    if not count:
        raise ValueError('该批次没有已暂停或已中断的子任务，无需继续')
    _recompute_batch_status_for(batch_id)
    return get_batch_detail(user_id, batch_id, api_key_id=api_key_id)


def cancel_child(user_id: str, batch_id: str, session_id: str) -> dict | None:
    """Request cancellation of a single child session within a batch.

    - paused：同步 CAS 落成 'cancelled' 并计入 failed 聚合（F5：paused 子任务
      不在 worker 的任何扫描路径里，只置 flag 永远无人消费——必须在这里落终态）；
    - pending：worker 下个调度 tick 直接落 cancelled（不占并发槽位）；
    - running：worker 协作式打断（cancel_requested → 轮询发现 → abort）。

    条件 UPDATE 替代旧的先查后改（P0 spec §6.2：TOCTOU 修复）；终态判断以
    UPDATE 后回读为准。Returns the updated session dict, or None if not
    found/not owned. Raises ValueError if the child is already terminal.
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            # paused → cancelled：CAS（仅 paused 行可命中），同事务计数+重算
            cur.execute(
                "UPDATE ai_chat_sessions s SET status = 'cancelled', "
                "  error_message = '已被调用方取消', cancel_requested = false, "
                "  active_turn_id = NULL "
                "FROM ai_chat_batches b "
                "WHERE s.batch_id = b.id AND s.id = %s AND s.batch_id = %s "
                "  AND b.user_id = %s AND s.status = 'paused' "
                "RETURNING s.id",
                (session_id, batch_id, user_id),
            )
            landed = cur.fetchone()
            if landed:
                cur.execute("UPDATE ai_chat_batches SET failed = failed + 1 "
                            "WHERE id = %s", (batch_id,))
                # conn+sid 入参：终态事件/outbox/effect 与取消同事务（H7）
                recompute_batch_status_tx(cur, batch_id, conn=conn,
                                          session_id=session_id)
            else:
                cur.execute(
                    "UPDATE ai_chat_sessions s SET cancel_requested = true "
                    "FROM ai_chat_batches b "
                    "WHERE s.batch_id = b.id AND s.id = %s AND s.batch_id = %s "
                    "  AND b.user_id = %s AND s.status IN ('pending', 'running') "
                    "RETURNING s.id",
                    (session_id, batch_id, user_id),
                )
                if not cur.fetchone():
                    # 没命中：要么不存在（Not owned/找不到），要么已终态。
                    cur.execute(
                        "SELECT s.status FROM ai_chat_sessions s "
                        "JOIN ai_chat_batches b ON s.batch_id = b.id "
                        "WHERE s.id = %s AND s.batch_id = %s AND b.user_id = %s",
                        (session_id, batch_id, user_id),
                    )
                    row = cur.fetchone()
                    if not row:
                        conn.rollback()
                        return None
                    conn.rollback()
                    raise ValueError(f'子任务已结束（{row[0]}），无法取消')
        conn.commit()
    return get_child_session(user_id, batch_id, session_id)


def get_child_session(user_id: str, batch_id: str, session_id: str) -> dict | None:
    """Get a single child session within a batch."""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT s.id, s.status, s.error_message, s.cancel_requested "
                "FROM ai_chat_sessions s "
                "JOIN ai_chat_batches b ON s.batch_id = b.id "
                "WHERE s.id = %s AND s.batch_id = %s AND b.user_id = %s",
                (session_id, batch_id, user_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            return {'id': row[0], 'status': row[1], 'error_message': row[2],
                    'cancel_requested': row[3]}


def append_to_batch(user_id: str, batch_id: str, files: list[dict], *,
                    api_key_id: str | None = None) -> dict | None:
    """Append N child sessions to an existing batch (any status). seq continues
    from max+1, total += N, status recomputed (-> running). Returns
    {batch, sessions} or None if the batch isn't found / not owned.

    `api_key_id` non-None additionally scopes the append to that source key, so
    the external API can't grow a batch that a different key (or the UI) created.
    """
    if not files:
        raise ValueError("at least one file required")
    # OC2 双栈：append 子会话沿用创建时的灰度开关（与 create_batch 同口径）
    from utils.runtime.registry import default_kind as _oc2_default_kind
    _oc_kind = _oc2_default_kind()
    sql = "SELECT total FROM ai_chat_batches WHERE id=%s AND user_id=%s"
    params = [batch_id, user_id]
    if api_key_id is not None:
        sql += " AND api_key_id = %s"
        params.append(api_key_id)
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # 行锁串行化同一批次的并发 append（F6）：MAX(batch_seq)+1 只在
            # 持有批次行锁的事务里执行，两个并发 append 不再算出同一个序号；
            # UNIQUE(batch_id, batch_seq)（P0 迁移）作为最后防线。
            cur.execute("SELECT id, total FROM ai_chat_batches "
                        "WHERE id=%s AND user_id=%s FOR UPDATE",
                        (batch_id, user_id))
            row = cur.fetchone()
            if not row:
                return None
            total_now = row['total']
            if api_key_id is not None:
                cur.execute("SELECT 1 FROM ai_chat_batches WHERE id=%s AND api_key_id=%s",
                            (batch_id, api_key_id))
                if not cur.fetchone():
                    return None
            max_files = get_max_files_per_batch()
            if total_now + len(files) > max_files:
                raise ValueError(f"max {max_files} files per batch")
            cur.execute("SELECT COALESCE(MAX(batch_seq), -1) AS m "
                        "FROM ai_chat_sessions WHERE batch_id=%s", (batch_id,))
            start = cur.fetchone()['m'] + 1
            # 多模型批追加的子会话同样轮询分配（序号接续全批 seq，分布不断档）
            cur.execute("SELECT models FROM ai_chat_batches WHERE id=%s", (batch_id,))
            _bmodels = cur.fetchone()['models']
            bmodels = _bmodels if (_bmodels and len(_bmodels) >= 2) else None
            sessions = []
            for i, f in enumerate(files):
                sid = str(uuid.uuid4())
                seq = start + i
                cur.execute(
                    "INSERT INTO ai_chat_sessions "
                    "  (id, user_id, status, batch_id, batch_seq, batch_input_file, model, oc_runtime) "
                    "VALUES (%s, %s, 'pending', %s, %s, %s, %s, %s) RETURNING *",
                    (sid, user_id, batch_id, seq, f['path'],
                     bmodels[seq % len(bmodels)] if bmodels else None,
                     _oc_kind),
                )
                sessions.append(dict(cur.fetchone()))
            cur.execute("UPDATE ai_chat_batches SET total = total + %s WHERE id=%s",
                        (len(files), batch_id))
        conn.commit()
    _recompute_batch_status_for(batch_id)
    return get_batch_detail(user_id, batch_id, api_key_id=api_key_id)


def _recompute_batch_status_for(batch_id: str) -> None:
    """Local SQL equivalent of batch_engine._recompute_batch_status to avoid
    circular imports (batch_engine imports batch_repo).

    与引擎侧同一条 paused 规则：还有 paused 子任务且未全部终态 → 'paused'。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT done, failed, total, "
                "       (SELECT count(*) FROM ai_chat_sessions s "
                "         WHERE s.batch_id = ai_chat_batches.id "
                "           AND s.status = 'paused') "
                "FROM ai_chat_batches WHERE id=%s", (batch_id,))
            row = cur.fetchone()
            if not row:
                return
            done, failed, total, paused = row
            terminal = done + failed
            if terminal == 0 and paused == 0:
                status = 'pending'
            elif terminal < total and paused > 0:
                status = 'paused'
            elif terminal < total:
                status = 'running'
            elif failed == total:
                status = 'failed'
            elif done == total:
                status = 'completed'
            else:
                status = 'partial'
            cur.execute("UPDATE ai_chat_batches SET status=%s, "
                        "completed_at = CASE WHEN %s = total THEN now() ELSE NULL END "
                        "WHERE id=%s", (status, terminal, batch_id))
        conn.commit()


def reexecute_child(user_id: str, batch_id: str, session_id: str) -> dict | None:
    """Re-run a single TERMINAL (completed/failed) batch child from scratch:
    delete its old messages, reset it to pending with a cleared OpenCode session,
    roll back the batch counter, recompute status (-> running). Returns updated
    detail, or None if the child isn't found / not owned. Raises ValueError if the
    child is not in a terminal state."""
    with get_db() as conn:
        with conn.cursor() as cur:
            # M1（复核报告 §3）：与 continue_child 同款 FOR UPDATE + 条件
            # UPDATE + 预读状态计数回滚，消灭 check-then-act 窗口
            cur.execute(
                "SELECT s.status FROM ai_chat_sessions s "
                "JOIN ai_chat_batches b ON s.batch_id = b.id "
                "WHERE s.id = %s AND s.batch_id = %s AND b.user_id = %s",
                (session_id, batch_id, user_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            prev_status = row[0]
            if prev_status not in ('completed', 'failed', 'cancelled', 'needs_review'):
                raise ValueError('only completed/failed/cancelled/needs_review children can be re-executed')
            cur.execute("DELETE FROM ai_chat_messages WHERE session_id = %s", (session_id,))
            # 重新执行=全新一轮（2026-09-29）：清上一轮的变更登记/子代理
            # （含子代理消息）/工具调用账本/门禁期望——工具调用面板与终态
            # 核对都从零开始；期望由 worker 派发时按批定义重新登记。
            # 工作区清空重建由路由层 reset_session_workspace 完成。
            cur.execute("DELETE FROM ai_chat_session_files WHERE session_id = %s",
                        (session_id,))
            cur.execute(
                "DELETE FROM ai_chat_subtask_messages WHERE subtask_id IN "
                "  (SELECT id FROM ai_chat_subtasks WHERE root_session_id = %s)",
                (session_id,))
            cur.execute("DELETE FROM ai_chat_subtasks WHERE root_session_id = %s",
                        (session_id,))
            cur.execute("DELETE FROM agent_tool_calls WHERE root_session_id = %s",
                        (session_id,))
            cur.execute(
                "DELETE FROM action_expectations "
                "WHERE scope_type = 'session' AND scope_id = %s", (session_id,))
            # 复用锚点同步清除（2026-09-29）：重新执行=全新一轮，子代理会话
            # 也应从新开始——pin 保留会让新轮委派注入旧子会话（带着上一轮
            # 全部历史的上下文），模型可能直接复用旧结论而非真正重跑。
            cur.execute("DELETE FROM ai_subagent_pins WHERE root_session_id = %s",
                        (session_id,))
            cur.execute(
                "UPDATE ai_chat_sessions SET status='pending', opencode_session_id=NULL, "
                "  last_message_preview=NULL, error_message=NULL, cancel_requested=false, "
                "  pause_requested=false, gate_status=NULL, gate_error=NULL, "
                "  retry_count=0, continue_prompt=NULL, active_turn_id=NULL, "
                "  execution_generation = execution_generation + 1 "
                "WHERE id = %s AND status = %s",
                (session_id, prev_status),
            )
            if cur.rowcount != 1:
                conn.rollback()
                raise ValueError('子任务状态已变化，请刷新后重试')
            if prev_status == 'completed':
                cur.execute("UPDATE ai_chat_batches SET done = done - 1 WHERE id = %s", (batch_id,))
            else:
                # 'failed' 与 'cancelled' 都记在 failed 计数里（见
                # batch_engine._cancel_pending_requests / _mark_cancelled）。
                cur.execute("UPDATE ai_chat_batches SET failed = failed - 1 WHERE id = %s", (batch_id,))
        conn.commit()
    _recompute_batch_status_for(batch_id)
    return get_batch_detail(user_id, batch_id)


def continue_child(user_id: str, batch_id: str, session_id: str,
                   prompt: str, repark: bool = False,
                   files: list[dict] | None = None) -> dict | None:
    """Continue a TERMINAL (completed/failed) batch child with a new prompt,
    preserving conversation history and reusing the existing OpenCode session.

    `repark=True` 开启接管通道（spec D3）：PAUSED 子任务也准入——置
    continue_prompt 与 continue_repark=true 回 pending，不占 done/failed
    计数（paused 从未计入）；worker 完成后经 try_repark_transition 把控制
    权交还外部系统。repark=False 时 paused 子任务被拒绝：接管中的会话只能
    经接管通道续跑。

    `files`（2026-11-20 继续对话带附件）：本轮的暂存附件列表，形态同
    input_files（[{"name","path"}]，path 为 /uploads 暂存区相对路径）。
    与 continue_prompt 同生命周期——落 continue_files JSONB，worker 在
    continue 轮复制进既有工作区 uploads/ 后与 prompt 一同清空。传 None 或
    省略 = 纯文本续跑，且顺带清掉上一轮残留的 continue_files。

    Unlike reexecute_child: does NOT delete messages, does NOT null out
    opencode_session_id. Sets continue_prompt so the worker can pick it up
    and send the new prompt to the existing OpenCode session.

    Returns updated detail, or None if child not found / not owned.
    Raises ValueError if child is not in a terminal state (or paused without
    repark=True).
    """
    continue_files_param = Json(files) if files else None
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT s.status FROM ai_chat_sessions s "
                "JOIN ai_chat_batches b ON s.batch_id = b.id "
                "WHERE s.id = %s AND s.batch_id = %s AND b.user_id = %s",
                (session_id, batch_id, user_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            # N1 修复（复核报告 §4.1）：计数回滚必须用「更新前」状态——
            # UPDATE RETURNING 返回的是更新后的 'pending'，用它判定会把
            # completed 子任务的 done-1 错做成 failed-1（failed 静默变负、
            # 批次终态算成 partial）。
            # 并发安全不用 FOR UPDATE（会与 claim_guard 的 FOR KEY SHARE
            # 测试基建互锁死等），靠 UPDATE 谓词 CAS 兜底：预读与 UPDATE
            # 之间状态若被并发改变，UPDATE 0 行 → 回滚报 409，计数绝不
            # 拿错状态回滚。
            prev_status = row[0]
            if prev_status == 'paused':
                # 接管通道（spec D3）：仅 repark=True 准入。paused 不占
                # done/failed 计数——无需回滚。置 continue_repark=true 让
                # worker 据此在完成时把控制权交还外部系统。
                if not repark:
                    raise ValueError('paused 子任务须经接管通道（repark）续跑')
                cur.execute(
                    "UPDATE ai_chat_sessions SET status='pending', "
                    "  continue_prompt=%s, continue_files=%s, error_message=NULL, "
                    "  cancel_requested=false, pause_requested=false, "
                    "  continue_repark=true, "
                    "  execution_generation = execution_generation + 1 "
                    "WHERE id = %s AND status = 'paused'",
                    (prompt, continue_files_param, session_id))
                if cur.rowcount != 1:
                    conn.rollback()
                    raise ValueError('子任务状态已变化，请刷新后重试')
            else:
                if prev_status not in ('completed', 'failed', 'cancelled', 'needs_review'):
                    raise ValueError('only completed/failed/cancelled/needs_review children can be continued')
                cur.execute(
                    "UPDATE ai_chat_sessions SET status='pending', "
                    "  continue_prompt=%s, continue_files=%s, error_message=NULL, "
                    "  cancel_requested=false, pause_requested=false, "
                    "  continue_repark=false, "
                    "  execution_generation = execution_generation + 1 "
                    "WHERE id = %s AND status = %s",
                    (prompt, continue_files_param, session_id, prev_status),
                )
                if cur.rowcount != 1:
                    conn.rollback()
                    raise ValueError('子任务状态已变化，请刷新后重试')
                if prev_status == 'completed':
                    cur.execute("UPDATE ai_chat_batches SET done = done - 1 WHERE id = %s", (batch_id,))
                else:
                    # 'failed' 与 'cancelled' 都记在 failed 计数里。
                    cur.execute("UPDATE ai_chat_batches SET failed = failed - 1 WHERE id = %s", (batch_id,))
        conn.commit()
    _recompute_batch_status_for(batch_id)
    return get_batch_detail(user_id, batch_id)


def resume_child(user_id: str, batch_id: str, session_id: str) -> dict | None:
    """Resume a single PAUSED batch child in place ("continue this one"):
    back to pending, and if it had already started (opencode_session_id set)
    inject RESUME_CONTINUE_PROMPT so the worker continues the existing
    OpenCode session/workspace instead of restarting from scratch.

    Other paused/cancelled children stay parked — unlike resume_batch, this
    never touches them. Paused children occupy no done/failed counter, so no
    counter rollback is needed. Raises ValueError if the child isn't paused.

    SET 恒清 continue_repark（spec D3）：接管轮可能被协作暂停回 paused 且带
    残留标志——不清的话 worker 会在完成后误走接管收口重停。
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            # M1（复核报告 §3）：FOR UPDATE + 条件 UPDATE，消灭 check-then-act 窗口
            cur.execute(
                "SELECT s.status FROM ai_chat_sessions s "
                "JOIN ai_chat_batches b ON s.batch_id = b.id "
                "WHERE s.id = %s AND s.batch_id = %s AND b.user_id = %s",
                (session_id, batch_id, user_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            if row[0] != 'paused':
                raise ValueError('只有已暂停的子任务可以单独继续')
            cur.execute(
                "UPDATE ai_chat_sessions SET status='pending', error_message=NULL, "
                "  cancel_requested=false, pause_requested=false, continue_repark=false, "
                "  execution_generation = execution_generation + 1, "
                "  continue_prompt = CASE WHEN opencode_session_id IS NOT NULL "
                "                        THEN %s ELSE NULL END "
                "WHERE id = %s AND status = 'paused'",
                (RESUME_CONTINUE_PROMPT, session_id),
            )
            if cur.rowcount != 1:
                conn.rollback()
                raise ValueError('子任务状态已变化，请刷新后重试')
        conn.commit()
    _recompute_batch_status_for(batch_id)
    return get_batch_detail(user_id, batch_id)


def try_repark_transition(session_id: str, *, generation: int,
                          fencing_token: int) -> dict | None:
    """接管续跑收口（spec D3）：continue_repark=true 的 running 子会话回
    paused，不动 done/failed 计数，把控制权交还外部系统。CAS 未命中返回
    None——含「本就不是接管轮」，调用方（batch_engine）据此回落常规终态
    路径，无需预读标志（check-then-act 免除）。"""
    return transition_child(session_id, 'paused', generation=generation,
                            expect_pause=None, expect_repark=True,
                            turn_status='paused', fencing_token=fencing_token)


_UNSET = object()


def update_batch_config(user_id: str, batch_id: str, *,
                        agent: str | None, model: str | None,
                        provision_repo: str | None = None,
                        provision_ref: str | None = None,
                        action_checks= _UNSET,
                        gate_policy_id= _UNSET,
                        gate_retry= _UNSET,
                        subagent_reuse= _UNSET,
                        name= _UNSET,
                        prompt= _UNSET,
                        models= _UNSET,
                        priority= _UNSET,
                        api_key_id: str | None = None,
                        callback_url= _UNSET,
                        callback_secret= _UNSET) -> dict | None:
    """Update a batch's agent/model/provision repo/callback (owner-only). The
    agent/model/provision fields are full-replace: omitted defaults are written
    as None — callers must resend them to keep existing values. Returns updated
    detail, or None if not found / not owned. Takes effect on the next run the
    worker claims (retry / reexecute / pending), since the worker reads these
    fresh per run via _fetch_batch_context.

    `api_key_id` non-None additionally scopes the update to that source key.

    `callback_url`/`callback_secret`（完成回调）：显式传入才更新，未传保留原值。
    Open API PATCH 总是显式传两个字段（省略=清空），保持其整体替换契约；内部
    UI 传 callback_url 但省略 callback_secret 表示保留已有密钥。显式把
    callback_url 清为 None 时同时清空 callback_secret，避免残留无效密钥。

    `name`/`prompt`（编辑对话框，2026-09-29）为 _UNSET 哨兵语义：显式传入才
    更新，未传保持原值；prompt 对未执行子任务生效（worker 派发实时读）。

    `gate_policy_id`（门禁策略引用，spec §8.2）同哨兵语义：显式传入才更新，
    `None` 合法 = 解绑；引用不存在/已停用抛 ValueError。

    `priority`（批任务调度优先级）同哨兵语义：显式传入才更新，None = 归 0；
    调整后对仍未认领的 pending 子会话下一个调度 tick 即生效。
    """
    # 归属预检：action_checks/gate_retry 的子更新与主更新同口径——api_key_id
    # 非 None 时必须命中该密钥名下的批次，否则什么也不写（防跨密钥越权改门禁）。
    scope_sql = "SELECT id FROM ai_chat_batches WHERE id = %s AND user_id = %s"
    scope_params = [batch_id, user_id]
    if api_key_id is not None:
        scope_sql += " AND api_key_id = %s"
        scope_params.append(api_key_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(scope_sql, tuple(scope_params))
            if not cur.fetchone():
                return None
    if priority is not _UNSET:
        priority = validate_priority(priority)
    if action_checks is not _UNSET:
        # 动作门禁期望(编辑入口,设计 §5.2 入口 A):显式传入才更新,
        # 未传保持原值——既有调用方(旧 UI/开放 API)不受影响。
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ai_chat_batches SET action_checks = %s "
                    "WHERE id = %s AND user_id = %s",
                    (Json(action_checks) if action_checks else None,
                     batch_id, user_id),
                )
            conn.commit()
    if gate_policy_id is not _UNSET:
        # 门禁策略引用（spec §8.2）：显式传入才更新（哨兵语义同 action_checks，
        # 既有调用方不受影响）；None 合法 = 解绑。换策略/解绑后路由层会用
        # 合并集同步期望——见 routes/ai_chat_batches.update_config。
        if gate_policy_id:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT enabled FROM gate_policies WHERE id = %s",
                                (gate_policy_id,))
                    prow = cur.fetchone()
            if prow is None:
                raise ValueError('引用的门禁策略不存在')
            if not prow[0]:
                raise ValueError('引用的门禁策略已停用')
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ai_chat_batches SET gate_policy_id = %s "
                    "WHERE id = %s AND user_id = %s",
                    (gate_policy_id, batch_id, user_id),
                )
            conn.commit()
    if gate_retry is not _UNSET:
        # 修正开关(设计 §5.4):批级覆盖;None=清除覆盖,跟随全局环境变量
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ai_chat_batches SET gate_retry = %s "
                    "WHERE id = %s AND user_id = %s",
                    (gate_retry, batch_id, user_id),
                )
            conn.commit()
    if subagent_reuse is not _UNSET:
        # 子代理会话复用名单:显式传入才更新,未传保持原值(与 action_checks 同语义)
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "UPDATE ai_chat_batches SET subagent_reuse = %s "
                    "WHERE id = %s AND user_id = %s",
                    (Json(subagent_reuse) if subagent_reuse else None,
                     batch_id, user_id),
                )
            conn.commit()
    if name is not _UNSET or prompt is not _UNSET:
        # 名称/提示词(编辑对话框,2026-09-29):显式传入才更新。提示词对
        # 「待运行 / 重试 / 重新执行」的子任务生效——worker 派发时经
        # _fetch_batch_context 实时读 batch.prompt;运行中/已完成的子任务
        # 不受影响。name/prompt 不允许清空(校验在路由层,这里再兜底跳过空值)。
        sets, params = [], []
        if name is not _UNSET and (name or '').strip():
            sets.append("name = %s")
            params.append(name.strip())
        if prompt is not _UNSET and (prompt or '').strip():
            sets.append("prompt = %s")
            params.append(prompt.strip())
        if sets:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute(
                        f"UPDATE ai_chat_batches SET {', '.join(sets)} "
                        "WHERE id = %s AND user_id = %s",
                        (*params, batch_id, user_id),
                    )
                conn.commit()

    # 回调字段哨兵语义：未传保留既有值；显式清空 URL 同时清空密钥。
    # 单独读取当前回调/优先级列（不改动上面的归属预检查询）；预检已确认归属。
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT callback_url, callback_secret, priority FROM ai_chat_batches "
                "WHERE id = %s AND user_id = %s",
                (batch_id, user_id),
            )
            cb_row = cur.fetchone()
    cur_callback_url = cb_row[0] if cb_row else None
    cur_callback_secret = cb_row[1] if cb_row else None
    cur_priority = cb_row[2] if cb_row and len(cb_row) > 2 else 0
    if callback_url is _UNSET:
        effective_callback_url = cur_callback_url
    else:
        effective_callback_url = callback_url
    if callback_url is not _UNSET and callback_url is None:
        effective_callback_secret = None
    elif callback_secret is _UNSET:
        effective_callback_secret = cur_callback_secret
    else:
        effective_callback_secret = callback_secret
    effective_priority = cur_priority if priority is _UNSET else priority

    sql = ("UPDATE ai_chat_batches SET agent = %s, model = %s, "
           "  provision_repo = %s, provision_ref = %s, "
           "  callback_url = %s, callback_secret = %s, priority = %s "
           "WHERE id = %s AND user_id = %s")
    params = [agent, model, provision_repo, provision_ref,
             effective_callback_url, effective_callback_secret,
             effective_priority, batch_id, user_id]
    if api_key_id is not None:
        sql += " AND api_key_id = %s"
        params.append(api_key_id)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(sql, tuple(params))
            updated = cur.rowcount > 0
            # 多模型列表（2026-10-27）：哨兵语义，显式传入才更新。批行写
            # models 全量 + model=首模型（上面主 UPDATE 的 model 来自调用方，
            # 放在其后覆盖保证两者一致）。pending 子会话按 batch_seq 轮询
            # 重分配到新列表；运行中/已完成的子会话历史归属不变；<2 个反向
            # 清 NULL（派发回退批级 model）。
            if updated and models is not _UNSET:
                cur.execute(
                    "UPDATE ai_chat_batches SET models = %s WHERE id = %s",
                    (Json(models) if models else None, batch_id))
                # model 列只在列表非空时对齐首模型；models 清空时保留主
                # UPDATE 写入的 model（回到单模型语义由调用方的 model 定）
                if models:
                    cur.execute(
                        "UPDATE ai_chat_batches SET model = %s WHERE id = %s",
                        (models[0], batch_id))
                if models and len(models) >= 2:
                    cur.execute(
                        "SELECT batch_seq FROM ai_chat_sessions "
                        "WHERE batch_id = %s AND status = 'pending' ORDER BY batch_seq",
                        (batch_id,))
                    assign_child_models(cur, batch_id, models,
                                        [r[0] for r in cur.fetchall()])
                else:
                    cur.execute(
                        "UPDATE ai_chat_sessions SET model = NULL "
                        "WHERE batch_id = %s AND status = 'pending'",
                        (batch_id,))
        conn.commit()
    if not updated:
        return None
    return get_batch_detail(user_id, batch_id)


def reset_failed_to_pending(user_id: str, batch_id: str, *,
                            api_key_id: str | None = None) -> int:
    """任务级「重试失败」：failed/needs_review 子任务全部重排为 pending，
    返回重排个数。同时回滚 batch.failed 计数并重算批次状态。

    2026-09-29 起与子会话「重新执行」同语义（全新一轮，不再原地半新半旧）：
    事务前先清空并重建每个目标子会话的工作区（上一轮残留文件会污染新一轮；
    uploads 由 reset_session_workspace 备份-恢复保留，staged 输入与 .opencode
    布置由 worker 派发时重新恢复），任一工作区重置失败即整体放弃、不动库
    （fail-closed，与 reexecute 路由同序）。事务内清上一轮的 消息/变更登记/
    子代理（含子代理消息）/工具调用账本/门禁期望/子代理复用锚点，并把
    opencode_session_id / retry_count / continue_prompt / gate 状态等执行态
    一并归零——新轮由派发路径全新建立。`api_key_id` non-None 额外把重置
    限定到该来源 key。
    """
    owner_scope = "SELECT id FROM ai_chat_batches WHERE user_id=%s"
    owner_params = [batch_id, user_id]
    if api_key_id is not None:
        owner_scope += " AND api_key_id = %s"
        owner_params.append(api_key_id)
    target_pred = ("batch_id=%s AND status IN ('failed','needs_review') "
                   f"AND batch_id IN ({owner_scope})")
    # 预读目标集只服务工作区重置；库内真集以事务内状态谓词为准，两者因并发
    # 有出入时多清的工作区无害（该子任务要么已被并发重排走全新派发路径）。
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, workspace_path FROM ai_chat_sessions "
                f"WHERE {target_pred}", tuple(owner_params))
            targets = cur.fetchall()
    # 工作区清空重建（fs 先于库，失败即放弃——与 reexecute 路由同序）
    from utils.workspace import reset_session_workspace
    for _sid, ws_path in targets:
        if ws_path:
            reset_session_workspace(ws_path)
    with get_db() as conn:
        with conn.cursor() as cur:
            # 上一轮关联行清零（语句顺序与 reexecute_child 一致，且必须排在
            # UPDATE 之前——状态翻转后谓词就匹配不到了）。
            cur.execute(
                f"DELETE FROM ai_chat_messages WHERE session_id IN "
                f"(SELECT id FROM ai_chat_sessions WHERE {target_pred})",
                tuple(owner_params))
            cur.execute(
                f"DELETE FROM ai_chat_session_files WHERE session_id IN "
                f"(SELECT id FROM ai_chat_sessions WHERE {target_pred})",
                tuple(owner_params))
            cur.execute(
                f"DELETE FROM ai_chat_subtask_messages WHERE subtask_id IN "
                f"(SELECT id FROM ai_chat_subtasks WHERE root_session_id IN "
                f"(SELECT id FROM ai_chat_sessions WHERE {target_pred}))",
                tuple(owner_params))
            cur.execute(
                f"DELETE FROM ai_chat_subtasks WHERE root_session_id IN "
                f"(SELECT id FROM ai_chat_sessions WHERE {target_pred})",
                tuple(owner_params))
            cur.execute(
                f"DELETE FROM agent_tool_calls WHERE root_session_id IN "
                f"(SELECT id FROM ai_chat_sessions WHERE {target_pred})",
                tuple(owner_params))
            cur.execute(
                f"DELETE FROM action_expectations WHERE scope_type='session' "
                f"AND scope_id IN "
                f"(SELECT id FROM ai_chat_sessions WHERE {target_pred})",
                tuple(owner_params))
            cur.execute(
                f"DELETE FROM ai_subagent_pins WHERE root_session_id IN "
                f"(SELECT id FROM ai_chat_sessions WHERE {target_pred})",
                tuple(owner_params))
            cur.execute(
                "UPDATE ai_chat_sessions "
                "SET status='pending', opencode_session_id=NULL, "
                "    last_message_preview=NULL, error_message=NULL, "
                "    cancel_requested=false, pause_requested=false, "
                "    gate_status=NULL, gate_error=NULL, retry_count=0, "
                "    continue_prompt=NULL, active_turn_id=NULL, "
                "    execution_generation = execution_generation + 1 "
                f"WHERE {target_pred}",
                tuple(owner_params),
            )
            count = cur.rowcount
            # 回滚 failed 计数（被重试的子任务此前计在 failed 里）+ F7：批次
            # 状态走统一重算（含 paused 规则），不再内联 CASE 硬算——有 paused
            # 子任务时旧写法会把本应 'paused' 的批次错写成 'pending'。
            if count:
                cur.execute("UPDATE ai_chat_batches SET failed = failed - %s "
                            "WHERE id = %s", (count, batch_id))
                recompute_batch_status_tx(cur, batch_id, conn=conn)
            conn.commit()
    return count


def _pending_queue_ahead_map(rows: list[dict]) -> dict:
    """批量取 pending 子任务的 queueAheadCount（best-effort；失败返回空 dict）。"""
    pending_ids = [r.get('id') for r in rows
                   if r.get('status') == 'pending' and r.get('id')]
    if not pending_ids:
        return {}
    try:
        from utils.batch_queue import queue_ahead_counts
        return queue_ahead_counts(pending_ids)
    except Exception:  # noqa: BLE001 —— 排队位置计算失败不影响主响应
        return {}


def get_batch_results(batch_id: str) -> list[dict]:
    """按 batch_seq 顺序返回每个子任务的结果。

    `output` **只在子任务 status == 'completed' 时返回**，其余状态一律 None。
    这是对外契约的一部分（见 docs/user-guide/integration/ai-batch-api.md 4.5/9.2），
    也是一道必须的安全门：batch_engine._run_one 会以 PROGRESS_PERSIST_SEC 为周期
    在会话**运行期间**反复调 _persist_conversation 落库（为了让界面能实时看到
    对话），所以 running 的子任务、以及跑到一半超时被标 failed 的子任务，
    ai_chat_messages 里都已经躺着**半截 AI 文本**。不设这道门，集成方会按文档
    推荐的「终态后取结果」流程拿到被截断的输出并写进下游业务系统。

    `output` 取该子会话**最后一条 assistant 消息**里全部 text 片段的拼接，
    而不是 ai_chat_sessions.last_message_preview —— 后者存的是
    batch_engine._preview_from() 取的第一行，读它会让调用方拿到被截断的输出。
    「最后一条」按 `ai_chat_messages.seq`（自增，插入即定序）排序，不用
    `created_at` —— batch_engine._persist_conversation 在同一事务里循环插入
    多条 assistant 行，PG 的 now()/DEFAULT NOW() 在同一事务内是事务级常量，
    同一事务插入的所有行 created_at 完全相同，排序不确定。

    `name` 取 batch_input_file 的 basename：该列存的是工作区相对路径
    （batch-staging/<userId>/<uploadId>/<文件名>），直接返回会泄漏内部 userId。
    """
    sql = """
        SELECT s.id, s.batch_input_file, s.status, s.error_message,
               (SELECT m.content FROM ai_chat_messages m
                 WHERE m.session_id = s.id AND m.role = 'assistant'
                 ORDER BY m.seq DESC LIMIT 1) AS content
          FROM ai_chat_sessions s
         WHERE s.batch_id = %s AND s.deleted_at IS NULL
         ORDER BY s.batch_seq
    """
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(sql, (batch_id,))
            rows = [dict(r) for r in cur.fetchall()]

    ahead_map = _pending_queue_ahead_map(rows)
    results = []
    for r in rows:
        raw = r.get('batch_input_file') or ''
        name = raw.replace('\\', '/').rsplit('/', 1)[-1]
        completed = r['status'] == 'completed'
        pending = r['status'] == 'pending'
        results.append({
            'name': name,
            'status': r['status'],
            'output': _text_from_content(r.get('content')) if completed else None,
            'error': r.get('error_message'),
            'usage': get_session_usage(r['id']),
            'queueAheadCount': ahead_map.get(r['id']) if pending else None,
        })
    return results


def get_session_usage(session_id: str) -> dict | None:
    """Aggregate one session's per-message `meta` (durationMs/tokensInput/
    tokensOutput/cost — stamped by batch_engine._persist_conversation via
    utils.ai_message_meta.meta_from_info/public_meta, one row per OpenCode
    assistant message) into a single usage summary for the external API.

    Same combination rule as ai_message_meta.aggregate_metas (tokensInput
    takes the max, not the sum — OpenCode resends the growing context on
    every message, so summing would double-count; tokensOutput/cost/
    durationMs sum since each message is genuinely separate model output).
    We can't reuse aggregate_metas directly: it needs the `_created`/
    `_completed` timestamps to compute a true start→finish span, but
    `public_meta` strips those before persisting (by design — they're not
    part of the documented per-message shape), so `durationMs` here is a sum
    of each message's own already-computed duration instead of a span.

    Returns None when the session has no usable meta yet (still pending/
    running, or every turn ended before a measurable finish).
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT meta FROM ai_chat_messages "
                "WHERE session_id = %s AND role = 'assistant' AND meta IS NOT NULL",
                (session_id,),
            )
            metas = [r[0] for r in cur.fetchall()]
    if not metas:
        return None
    return {
        'durationMs': sum(m.get('durationMs') or 0 for m in metas),
        'tokensInput': max(m.get('tokensInput') or 0 for m in metas),
        'tokensOutput': sum(m.get('tokensOutput') or 0 for m in metas),
        'cost': round(sum(m.get('cost') or 0 for m in metas), 6),
    }


def _plain_number(value) -> int | float:
    """numeric 聚合结果 → JSON 友好数：整数值回 int（与旧的逐个累加同型），否则 float。"""
    value = float(value)
    return int(value) if value.is_integer() else value


def get_batch_usage(batch_id: str) -> dict | None:
    """Batch-level usage: sum each child's own get_session_usage() across the
    whole batch. Unlike within one session, children are independent
    OpenCode contexts (separate files/prompts), so tokensInput sums here
    too — there's no shared growing context to dedupe via max().

    Returns None when no child has usable meta yet (batch still pending).

    对外查询减压批 ②（2026-12-16）：原先先查子任务 id、再对每个子任务各跑一次
    get_session_usage()——1 + N 条查询、各借一次池连接；对外列表接口对每一行
    都调它，一页 20 个批次就是上百条。现在一条 SQL 聚合，口径与逐个累加一致：
    会话内 tokensInput 取 MAX、其余求和，再跨会话全部求和。与旧实现的一处差别
    是容错而非口径：某条 meta 不是 JSON 对象时，旧实现会抛 AttributeError
    （整个接口 500），现在按「该条无用量」处理。
    """
    with get_db() as conn:
        with conn.cursor() as cur:
            # F8：与 get_batch_detail 同口径——软删的子任务不进对外 usage。
            cur.execute(
                "WITH per_session AS ("
                "  SELECT session_id,"
                "         SUM(COALESCE((meta->>'durationMs')::numeric, 0)) AS dur,"
                "         MAX(COALESCE((meta->>'tokensInput')::numeric, 0)) AS tin,"
                "         SUM(COALESCE((meta->>'tokensOutput')::numeric, 0)) AS tout,"
                "         SUM(COALESCE((meta->>'cost')::numeric, 0)) AS cost"
                "  FROM ai_chat_messages"
                "  WHERE role = 'assistant' AND meta IS NOT NULL"
                "    AND session_id IN (SELECT id FROM ai_chat_sessions"
                "                       WHERE batch_id = %s AND deleted_at IS NULL)"
                "  GROUP BY session_id) "
                "SELECT COUNT(*), SUM(dur), SUM(tin), SUM(tout), SUM(cost) FROM per_session",
                (batch_id,))
            sessions, dur, tin, tout, cost = cur.fetchone()
    if not sessions:
        return None
    return {
        'durationMs': _plain_number(dur),
        'tokensInput': _plain_number(tin),
        'tokensOutput': _plain_number(tout),
        'cost': round(float(cost), 6),
    }


def _text_from_content(content) -> str | None:
    """把 ai_chat_messages.content（typed parts 数组）里的 text 片段拼成纯文本。

    工具调用等非 text 片段一律丢弃 —— 对外只承诺「AI 的最终回复文本」，
    不暴露 OpenCode 的消息结构与 MCP 工具名。
    """
    if not content or not isinstance(content, list):
        return None
    texts = [p.get('text') for p in content
             if isinstance(p, dict) and p.get('type') == 'text' and p.get('text')]
    return '\n'.join(texts) if texts else None


MAX_CHILD_MESSAGES = 500


def get_child_messages(session_id: str,
                       limit: int = MAX_CHILD_MESSAGES) -> dict:
    """某个子任务的对话（只读）。

    按 `seq` 排序。有界：取最近 limit 条后再反转为升序，让调用方拿到自然阅读顺序。
    与 admin_get_child_messages 不同：不做 batch_id 校验（调用方已通过 get_batch_detail
    校验过归属）。
    """
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT count(*) AS n FROM ai_chat_messages WHERE session_id = %s",
                        (session_id,))
            total = cur.fetchone()['n']
            cur.execute(
                "SELECT id, role, content, created_at FROM ai_chat_messages "
                " WHERE session_id = %s ORDER BY seq DESC LIMIT %s",
                (session_id, limit))
            rows = [dict(r) for r in cur.fetchall()]
    rows.reverse()
    return {'messages': rows, 'truncated': total > len(rows), 'total': total}


# ---------------------------------------------------------------------------
# 管理员作用域（跨用户）—— 只读
#
# 与上面那些函数的语义**相反**：这里刻意不按归属用户过滤。之所以另起函数而不是把
# 既有函数的 user_id 改成可空，是因为那样一次手滑（忘传参数）会从"报错"变成
# "返回全部用户的数据"——这类默认值是安全事故的常见来源。写路径不设这种函数：
# 重试走 admin_get_batch_owner 拿到归属用户后，复用既有的按归属过滤的写函数。
# ---------------------------------------------------------------------------

MAX_ADMIN_MESSAGES = 500

_ADMIN_SELECT = """
    SELECT b.*, u.username AS owner_username,
           CASE WHEN b.api_key_id IS NULL THEN 'ui' ELSE 'api' END AS source
      FROM ai_chat_batches b
      JOIN users u ON u.id = b.user_id
"""


def _admin_filters(status, owner_keyword, source, name_keyword):
    """把筛选条件编成 (where_sql, params)。空条件不产生任何谓词。"""
    where, params = [], []
    if status:
        where.append("b.status = %s")
        params.append(status)
    if owner_keyword:
        where.append("u.username ILIKE %s")
        params.append(f'%{owner_keyword}%')
    if source == 'ui':
        where.append("b.api_key_id IS NULL")
    elif source == 'api':
        where.append("b.api_key_id IS NOT NULL")
    if name_keyword:
        where.append("b.name ILIKE %s")
        params.append(f'%{name_keyword}%')
    return (' WHERE ' + ' AND '.join(where)) if where else '', params


def admin_list_batches(*, page: int, page_size: int,
                       status: str | None = None,
                       owner_keyword: str | None = None,
                       source: str | None = None,
                       name_keyword: str | None = None) -> dict:
    """跨全部用户列出批任务，附归属用户名与来源。"""
    where, params = _admin_filters(status, owner_keyword, source, name_keyword)
    offset = (page - 1) * page_size
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                _ADMIN_SELECT + where + " ORDER BY b.created_at DESC LIMIT %s OFFSET %s",
                (*params, page_size, offset))
            items = [dict(r) for r in cur.fetchall()]
            cur.execute(
                "SELECT count(*) AS n FROM ai_chat_batches b "
                "JOIN users u ON u.id = b.user_id" + where, tuple(params))
            total = cur.fetchone()['n']
    return {'items': items, 'total': total, 'page': page, 'pageSize': page_size}


def admin_get_batch_detail(batch_id: str, *,
                           sessions_page: int = 1,
                           sessions_page_size: int | None = None) -> dict | None:
    """跨用户取批任务详情 + 子任务清单。

    sessions_page_size=None（默认）→ 全量子任务，既有调用方（重试流取批名等）
    行为不变；给定则按 batch_seq 稳定排序做 LIMIT/OFFSET 切片——管理页详情
    的子任务分页（2026-11-23，生产大批一次全吐是页面卡顿根因）。两种模式都
    返回 sessions_total（未删除子任务总数，排除软删行，与可见口径一致）。"""
    page = max(1, int(sessions_page))
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            # 按 id 取单行：SQL 全字面量内联（Mimosa 对「常量拼接 WHERE」形态
            # 会拦），字段与 _ADMIN_SELECT 保持一致，改动需两处同改。
            cur.execute(
                "SELECT b.*, u.username AS owner_username,"
                "       CASE WHEN b.api_key_id IS NULL THEN 'ui' ELSE 'api' END AS source"
                "  FROM ai_chat_batches b"
                "  JOIN users u ON u.id = b.user_id"
                " WHERE b.id = %s",
                (batch_id,))
            batch = cur.fetchone()
            if not batch:
                return None
            cur.execute(
                "SELECT count(*) AS n FROM ai_chat_sessions "
                " WHERE batch_id = %s AND deleted_at IS NULL", (batch_id,))
            sessions_total = cur.fetchone()['n']
            if sessions_page_size is None:
                cur.execute(
                    "SELECT id, status, batch_seq, batch_input_file, error_message, "
                    "       last_message_preview, gate_status, gate_error "
                    "  FROM ai_chat_sessions "
                    "  WHERE batch_id = %s AND deleted_at IS NULL ORDER BY batch_seq",
                    (batch_id,))
            else:
                size = max(1, int(sessions_page_size))
                cur.execute(
                    "SELECT id, status, batch_seq, batch_input_file, error_message, "
                    "       last_message_preview, gate_status, gate_error "
                    "  FROM ai_chat_sessions "
                    "  WHERE batch_id = %s AND deleted_at IS NULL "
                    "  ORDER BY batch_seq LIMIT %s OFFSET %s",
                    (batch_id, size, (page - 1) * size))
            sessions = [dict(r) for r in cur.fetchall()]
    return {'batch': dict(batch), 'sessions': sessions,
            'sessions_total': sessions_total}


def admin_soft_delete_child(batch_id: str, sid: str) -> dict | None:
    """管理员软删除子任务:置 deleted_at(数据保留),前台批次详情/侧栏不再
    显示;同步按未删除子任务重算 total/done/failed 并刷新批次状态。

    仅终态(completed/failed/cancelled)子任务可删——运行/待运行与 worker
    冲突,需先取消。返回 {'seq','status','deletedAt'};
    子任务不存在返回 None;非终态/已删除抛 ValueError。"""
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT status, batch_seq, deleted_at FROM ai_chat_sessions "
                "WHERE id = %s AND batch_id = %s",
                (sid, batch_id),
            )
            row = cur.fetchone()
            if not row:
                return None
            if row['deleted_at'] is not None:
                raise ValueError('该子任务已删除')
            if row['status'] not in ('completed', 'failed', 'cancelled'):
                raise ValueError('仅已完成/失败/已取消的子任务可删除;'
                                 '运行中或待运行的请先取消')
            cur.execute(
                "UPDATE ai_chat_sessions SET deleted_at = now() "
                "WHERE id = %s AND batch_id = %s RETURNING deleted_at",
                (sid, batch_id),
            )
            deleted_at = cur.fetchone()['deleted_at']
            # 计数以“未删除”子任务为准重算,避免侧栏计数与可见行数不一致;
            # cancelled 与既有聚合约定一致计入 failed 侧(见 _mark_cancelled)
            cur.execute(
                "SELECT count(*) AS total, "
                "       count(*) FILTER (WHERE status = 'completed') AS done, "
                "       count(*) FILTER (WHERE status IN ('failed','cancelled')) AS failed "
                "  FROM ai_chat_sessions "
                " WHERE batch_id = %s AND deleted_at IS NULL",
                (batch_id,),
            )
            counts = cur.fetchone()
            cur.execute(
                "UPDATE ai_chat_batches SET total = %s, done = %s, failed = %s "
                "WHERE id = %s",
                (counts['total'], counts['done'], counts['failed'], batch_id),
            )
        conn.commit()
    from utils.batch_engine import _recompute_batch_status
    # H7④（12 号 §4.1）：admin 软删重算有刚转移的 sid 可锚定——真触发
    # 终态回调时 effect 落在该子会话上，不靠 tiebreaker 兜底
    _recompute_batch_status(batch_id, anchor_sid=sid)
    return {'seq': row['batch_seq'], 'status': row['status'],
            'deletedAt': deleted_at.isoformat() if deleted_at else None}


def admin_soft_delete_children(batch_id: str, sids: list) -> dict | None:
    """管理员批量软删除子任务（2026-12-15）：同一事务、全有或全无。

    语义与单条 admin_soft_delete_child 一致（仅终态 completed/failed/cancelled
    可删、置 deleted_at、数据保留、计数按未删除子任务重算），区别是入参里只要
    有一个非终态 / 已删除 / 不存在 / 别批的子任务就整批拒绝（ValueError），
    一行都不动。重复 sid 去重后按一次处理。

    返回 {'deleted': [{'sessionId','seq','status'}...]}（按入参顺序）；
    批任务不存在返回 None。"""
    if not isinstance(sids, (list, tuple)):
        raise ValueError('sessionIds 必须是数组')
    if not sids:
        raise ValueError('sessionIds 必填（非空子任务 id 数组）')
    if any(not isinstance(s, str) or not s.strip() for s in sids):
        raise ValueError('sessionIds 只能包含非空字符串')
    ordered = list(dict.fromkeys(s.strip() for s in sids))
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id FROM ai_chat_batches WHERE id = %s", (batch_id,))
            if not cur.fetchone():
                return None
            cur.execute(
                "SELECT id, status, batch_seq, deleted_at FROM ai_chat_sessions "
                " WHERE batch_id = %s AND id IN %s FOR UPDATE",
                (batch_id, tuple(ordered)),
            )
            rows = {r['id']: r for r in cur.fetchall()}
            for sid in ordered:
                row = rows.get(sid)
                if row is None:
                    raise ValueError(f'子任务不存在: {sid}')
                if row['deleted_at'] is not None:
                    raise ValueError(f'该子任务已删除: {sid}')
                if row['status'] not in ('completed', 'failed', 'cancelled'):
                    raise ValueError('仅已完成/失败/已取消的子任务可删除;'
                                     '运行中或待运行的请先取消')
            cur.execute(
                "UPDATE ai_chat_sessions SET deleted_at = now() "
                " WHERE batch_id = %s AND id IN %s AND deleted_at IS NULL",
                (batch_id, tuple(ordered)),
            )
            if cur.rowcount != len(ordered):
                raise ValueError('子任务状态已变化，请刷新后重试')
            # 计数以“未删除”子任务为准重算一次（同单条删除口径：cancelled 计 failed 侧）
            cur.execute(
                "SELECT count(*) AS total, "
                "       count(*) FILTER (WHERE status = 'completed') AS done, "
                "       count(*) FILTER (WHERE status IN ('failed','cancelled')) AS failed "
                "  FROM ai_chat_sessions "
                " WHERE batch_id = %s AND deleted_at IS NULL",
                (batch_id,),
            )
            counts = cur.fetchone()
            cur.execute(
                "UPDATE ai_chat_batches SET total = %s, done = %s, failed = %s "
                "WHERE id = %s",
                (counts['total'], counts['done'], counts['failed'], batch_id),
            )
        conn.commit()
    from utils.batch_engine import _recompute_batch_status
    # 同单条删除：以最后一个子会话为锚点重算批次状态（H7④ 效果账本归因）
    _recompute_batch_status(batch_id, anchor_sid=ordered[-1])
    return {'deleted': [
        {'sessionId': sid, 'seq': rows[sid]['batch_seq'], 'status': rows[sid]['status']}
        for sid in ordered
    ]}


def force_stop_batch(batch_id: str, *, operator: str,
                     api_key_id: str | None = None) -> dict:
    """P1 §6.4 `force_stop`（缺口补齐 4）：drain 超时后的管理员强制通道。

    对全部非终态子会话：fencing_token += 1（使旧执行体的写回全部失效）、
    尽力 abort 其 OpenCode 回合、pending/running → cancelled（计入 failed）、
    paused → cancelled；attempt 收口为 stopped；批次置 failed。
    与 cancel_batch 的区别：不等 worker 协作收口，立即落终态。"""
    import logging as _logging
    _log = _logging.getLogger(__name__)
    stopped = {'cancelled': 0, 'ocAborted': 0}
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_chat_sessions "
                "   SET fencing_token = fencing_token + 1, "
                "       status = 'cancelled', cancel_requested = false, "
                "       pause_requested = false, active_turn_id = NULL, "
                "       error_message = '已被管理员强制停止' "
                " WHERE batch_id = %s AND status IN ('pending', 'running', 'paused') "
                " RETURNING id, opencode_session_id, status",
                (batch_id,))
            rows = cur.fetchall()
            stopped['cancelled'] = len(rows)
            cur.execute(
                "UPDATE ai_chat_batches SET failed = failed + %s "
                "WHERE id = %s", (len(rows), batch_id))
            # attempt 收口（P1：终态子任务不留 running attempt）
            for r in rows:
                cur.execute(
                    "UPDATE ai_execution_attempts a SET status = 'stopped', "
                    "  finished_at = NOW() FROM ai_chat_sessions s "
                    " WHERE a.session_id = s.id AND s.id = %s "
                    "   AND a.status IN ('running', 'recovering')", (r[0],))
        conn.commit()
    # OpenCode abort（best-effort，会话可能已不存在）
    from utils.opencode_client import OpenCodeClient as _OCClient
    from config import OPENCODE_BASE_URL as _OC_URL
    client = _OCClient(_OC_URL)
    for r in rows:
        oc = r[1]
        if oc:
            try:
                client.abort_session(oc)
                stopped['ocAborted'] += 1
            except Exception:
                pass
    from utils.execution_audit import finish_latest_running
    for r in rows:
        try:
            finish_latest_running(r[0], 'stopped', error_code='FORCE_STOPPED')
        except Exception:
            pass
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_batches SET status='failed', "
                    "  completed_at=COALESCE(completed_at, NOW()) "
                    "WHERE id=%s", (batch_id,))
        conn.commit()
    from utils.operation_log import log_operation
    log_operation('update', 'ai_chat_batch', batch_id, batch_id,
                  f'管理员强制停止（{operator}）：取消 {stopped["cancelled"]} 个子任务')
    _log.warning('force_stop batch=%s by=%s cancelled=%s', batch_id, operator,
                 stopped['cancelled'])
    return {'cancelled': stopped['cancelled'], **stopped}


def admin_get_batch_owner(batch_id: str) -> str | None:
    """该批任务的归属用户 id。写路径专用：拿到它之后复用按归属过滤的写函数，
    这样系统里永远不存在"不按归属过滤的写"。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("SELECT user_id FROM ai_chat_batches WHERE id = %s", (batch_id,))
            row = cur.fetchone()
    return row[0] if row else None


def admin_get_child_session(batch_id: str, session_id: str) -> dict | None:
    """跨用户取单个子任务的关键列。校验 session 属于该 batch。

    轻量单行查询：返回 {id, status, workspace_path, ownerUserId} 或 None。
    workspace_path 可能为 NULL（子会话归档/清理后）；调用方据此区分
    files 端点返空数组 vs preview/download/import 返 400 NO_WORKSPACE。
    ownerUserId 来自 JOIN ai_chat_batches，用于导入归属（uploaded_by=owner）。

    不复用 admin_get_batch_detail（拉整批 sessions 的 N+1 重调用）；本场景是单 session 操作。
    """
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT s.id, s.status, s.workspace_path, s.opencode_session_id, "
                "       b.user_id AS \"ownerUserId\" "
                "  FROM ai_chat_sessions s "
                "  JOIN ai_chat_batches b ON b.id = s.batch_id "
                " WHERE s.id = %s AND s.batch_id = %s",
                (session_id, batch_id),
            )
            row = cur.fetchone()
    return dict(row) if row else None


def admin_get_child_messages(batch_id: str, session_id: str,
                             limit: int = MAX_ADMIN_MESSAGES) -> dict | None:
    """某个子任务的对话（只读）。session 不属于该 batch 时返回 None。

    按 `seq` 而非 `created_at` 排序：worker 批量持久化时同事务内 now() 是常量，
    多条消息的 created_at 相同，按它排序取不出确定顺序（`ai_chat_messages.seq`
    这一列正是为此新增的）。

    有界：取**最近** limit 条后再反转为升序，让调用方拿到的始终是自然阅读顺序。
    子会话持久化的是完整对话含工具调用，长 agent 运行可能数百条、体积可观。
    """
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute(
                "SELECT 1 FROM ai_chat_sessions WHERE id = %s AND batch_id = %s",
                (session_id, batch_id))
            if not cur.fetchone():
                return None
            cur.execute("SELECT count(*) AS n FROM ai_chat_messages WHERE session_id = %s",
                        (session_id,))
            total = cur.fetchone()['n']
            cur.execute(
                "SELECT id, role, content, created_at, meta FROM ai_chat_messages "
                " WHERE session_id = %s ORDER BY seq DESC LIMIT %s",
                (session_id, limit))
            rows = [dict(r) for r in cur.fetchall()]
    rows.reverse()
    return {'messages': rows, 'truncated': total > len(rows), 'total': total}


def get_batch_progress_ext(batch_id: str) -> dict:
    """P1 §8.3 对外状态扩展字段：generation / queueWaitMs / runningMs /
    lastProgressAt。全部 best-effort——任一失败返回空 dict，不进对外主契约。"""
    import datetime as _dt
    try:
        with get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT max(execution_generation), max(last_active_at) "
                    "FROM ai_chat_sessions WHERE batch_id = %s", (batch_id,))
                gen, last_progress = cur.fetchone()
                cur.execute(
                    "SELECT b.created_at, "
                    "       min(s.created_at) FILTER (WHERE s.status IN "
                    "         ('running','completed','failed','cancelled','partial')) "
                    "FROM ai_chat_batches b LEFT JOIN ai_chat_sessions s "
                    "  ON s.batch_id = b.id "
                    "WHERE b.id = %s GROUP BY b.created_at", (batch_id,))
                created_at, first_started = cur.fetchone()
                cur.execute("SELECT completed_at FROM ai_chat_batches "
                            "WHERE id = %s", (batch_id,))
                completed_at = (cur.fetchone() or [None])[0]
                out = {'generation': gen}
                # P1-A1：批次级事件游标（事件流增量拉取的起点）与 paused
                # （任一子会话处于 paused 即视为批次可恢复暂停）。
                cur.execute("SELECT COALESCE(MAX(event_seq), 0) "
                            "FROM ai_batch_events WHERE batch_id = %s", (batch_id,))
                out['eventCursor'] = cur.fetchone()[0]
                cur.execute("SELECT EXISTS(SELECT 1 FROM ai_chat_sessions "
                            "WHERE batch_id = %s AND status = 'paused')", (batch_id,))
                out['paused'] = cur.fetchone()[0]
        if created_at and first_started:
            out['queueWaitMs'] = int(
                (first_started - created_at).total_seconds() * 1000)
        if first_started:
            end_at = completed_at or _dt.datetime.now(_dt.timezone.utc)
            if completed_at is None and first_started.tzinfo is None:
                end_at = _dt.datetime.now()
            out['runningMs'] = int(abs(
                (end_at - first_started).total_seconds() * 1000))
        if last_progress is not None:
            out['lastProgressAt'] = (last_progress.isoformat()
                                     if hasattr(last_progress, 'isoformat')
                                     else str(last_progress))
        return out
    except Exception:
        return {}


def get_children_progress(batch_id: str) -> list[dict]:
    """P1-A1：per-child 结构化状态（attempt/retryable/error/lastProgressAt）。
    best-effort，失败返回空列表。pending 子任务附带 queueAheadCount（前面还有多少个
    当前可被 worker 认领的 pending 任务，按认领顺序计算；非 pending 为 null）。"""
    try:
        from psycopg2.extras import RealDictCursor
        with get_db() as conn:
            with conn.cursor(cursor_factory=RealDictCursor) as cur:
                cur.execute(
                    "SELECT id, batch_seq, batch_input_file, status, "
                    "execution_generation, retry_count, error_message, "
                    "gate_status, gate_error, last_active_at "
                    "FROM ai_chat_sessions WHERE batch_id = %s "
                    "AND deleted_at IS NULL ORDER BY batch_seq", (batch_id,))
                rows = [dict(r) for r in cur.fetchall()]
        ahead_map = _pending_queue_ahead_map(rows)
        out = []
        for r in rows:
            terminal = r['status'] in ('completed', 'failed', 'cancelled', 'needs_review')
            pending = r['status'] == 'pending'
            out.append({
                'childId': r['id'],
                'seq': r['batch_seq'],
                'name': (r['batch_input_file'] or '').replace('\\', '/').rsplit('/', 1)[-1] if r['batch_input_file'] else None,
                'status': r['status'],
                'attempt': (r['execution_generation'] or 0) + 1,
                'retryCount': r['retry_count'] or 0,
                'retryable': not terminal,
                'lastProgressAt': r['last_active_at'].isoformat() if r.get('last_active_at') else None,
                'queueAheadCount': ahead_map.get(r['id']) if pending else None,
                # 评审跟进（2026-11-01）：核对不过的子会话以 completed 收口、
                # error_message 为 NULL——children 增量携带 gateStatus/gateError
                # （命名对齐 child.status 事件流），恢复门禁失败外部可见性。
                'gateStatus': r.get('gate_status'),
                'gateError': r.get('gate_error'),
                'error': {
                    'code': 'GATE_INCONCLUSIVE' if r.get('gate_status') == 'inconclusive' else None,
                    'message': r.get('error_message'),
                    'retryable': r['status'] in ('failed', 'needs_review'),
                },
            })
        return out
    except Exception:
        return []


# ---------------------------------------------------------------------------
# 对外查询缓存的复核指纹（对外查询减压批 ③，2026-12-16；消费方 utils/openapi_cache）
#
# 终态批次的缓存响应过期后，用两条走索引的小查询取一份「指纹」；指纹与缓存时
# 一致就续用旧响应，不再做全量聚合。指纹相等 **不等于** 响应必然没变——它的职责
# 是拦住所有会改批行 / 子任务状态的路径（worker 推进、界面上的重试 / 重执行 /
# 取消 / 追加 / 软删），漏网的只有不碰这些列的旁路（门禁重算改 gate_status、
# 迟到的 usage meta），由缓存层的续用上限兜底。
#
# 调用约定：指纹必须在**读响应体之前**取。反过来的话，「体已旧、指纹已新」的
# 条目会被复核判成未变而一直续用下去。
# ---------------------------------------------------------------------------

def _iso_ts(value) -> str | None:
    return value.isoformat() if value is not None else None


def get_batch_children_summary(batch_id: str):
    """子任务汇总一行（走 idx_ai_chat_sessions_batch）：
    (未删除子任务数, 其中非终态数, 最近活动时间, 最大执行代数)。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*),"
                "       count(*) FILTER (WHERE status IN ('pending','running','paused')),"
                "       max(last_active_at), max(execution_generation) "
                "FROM ai_chat_sessions WHERE batch_id = %s AND deleted_at IS NULL",
                (batch_id,))
            return cur.fetchone()


def batch_stamp(batch5, children_summary):
    """详情指纹：批行 5 列 + 子任务汇总，全部归一成可比较的基础类型。

    `batch5` = (status, completed_at, total, done, failed)，`children_summary` =
    get_batch_children_summary() 的返回值。视图在缓存未命中时用同一函数拼指纹，
    复核时用 get_batch_stamp() 现取——两边同形才可比。
    """
    return (batch5[0], _iso_ts(batch5[1]), batch5[2], batch5[3], batch5[4],
            children_summary[0], children_summary[1],
            _iso_ts(children_summary[2]), children_summary[3])


def get_batch_stamp(user_id: str, batch_id: str, api_key_id: str):
    """详情缓存复核时现取指纹；批次对该密钥不可见（被删）时返回 None。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT status, completed_at, total, done, failed FROM ai_chat_batches "
                "WHERE id = %s AND user_id = %s AND api_key_id = %s",
                (batch_id, user_id, api_key_id))
            batch5 = cur.fetchone()
    if not batch5:
        return None
    return batch_stamp(batch5, get_batch_children_summary(batch_id))


def batch_row_stamp(batch_id, status, completed_at, total, done, failed):
    """列表页内单个批行的指纹（6 元组，全部基础类型）。"""
    return (batch_id, status, _iso_ts(completed_at), total, done, failed)


def get_key_batch_summary(user_id: str, api_key_id: str):
    """本密钥名下 (批次数, 最新创建时间)。列表按 created_at 倒序分页，这两个数
    都没变 ⟹ 没有新增也没有删除 ⟹ 任何一页的成员都不可能变。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT count(*), max(created_at) FROM ai_chat_batches "
                "WHERE user_id = %s AND api_key_id = %s",
                (user_id, api_key_id))
            return cur.fetchone()


def batch_list_stamp(rows, summary):
    """列表指纹：(页内各批行指纹按 id 排序, 批次数, 最新创建时间)。"""
    return (tuple(sorted(rows)), summary[0], _iso_ts(summary[1]))


def get_batch_rows_stamp(user_id: str, api_key_id: str, batch_ids):
    """按 id 现取页内各批行的指纹；有批次已被删（行数对不上）返回 None。"""
    batch_ids = list(batch_ids)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, status, completed_at, total, done, failed FROM ai_chat_batches "
                "WHERE user_id = %s AND api_key_id = %s AND id = ANY(%s)",
                (user_id, api_key_id, batch_ids))
            rows = cur.fetchall()
    if len(rows) != len(set(batch_ids)):
        return None
    return [batch_row_stamp(*row) for row in rows]

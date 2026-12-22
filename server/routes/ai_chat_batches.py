"""REST endpoints for AI chat batch tasks (CRUD + staging upload).

Worker engine lives in utils.batch_engine; this module only owns the HTTP edge.
"""
import uuid
from pathlib import Path

import psycopg2.pool

from flask import Blueprint, current_app, g, jsonify, request
from utils.filename import safe_filename

from auth import login_required, login_required_sse
from utils.workspace import (batch_staging_dir, batch_workspace_root,
                             cleanup_batch_workspaces, validate_staged_files,
                             WorkspacePathError)
from utils import agent_ledger
from utils.sse_guard import acquire_sse_slot, ping_frame
from utils.batch_repo import (
    append_to_batch,
    get_max_files_per_batch,
    cancel_batch,
    cancel_child,
    continue_child,
    create_batch,
    validate_subagent_reuse,
    validate_max_concurrency,
    validate_models,
    validate_priority,
    _UNSET,
    delete_batch,
    get_batch_detail,
    list_batches,
    pause_batch,
    reexecute_child,
    reset_failed_to_pending,
    resume_batch,
    resume_child,
    update_batch_config,
)


ai_chat_batches_bp = Blueprint('ai_chat_batches', __name__,
                               url_prefix='/ai/chat/batches')


def _child_state_error(e: ValueError):
    """P0 §7.3：子任务 CAS-miss（持旧 generation 写回 0 行）→ 结构化
    VERSION_CONFLICT；其余（非终态等前置校验）保留纯文本 409 兼容旧消费方。"""
    if '状态已变化' in str(e):
        return {'error': {'code': 'VERSION_CONFLICT', 'message': str(e),
                          'retryable': True, 'operation': 'child_transition'}}
    return {'error': str(e)}


def _active_turn_exists(session_id: str) -> bool:
    try:
        from db import get_db as _gdb
        with _gdb() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT 1 FROM ai_chat_turns WHERE session_id = %s "
                    "  AND status IN ('accepted','running','recovering') LIMIT 1",
                    (session_id,))
                return cur.fetchone() is not None
    except Exception:
        return False

# stop=1 的 drain 等待上限（H2：超时必须 409 保留任务，不得继续删除）
DRAIN_TIMEOUT_SEC = 10


@ai_chat_batches_bp.post('/staging/upload')
@login_required
def staging_upload():
    f = request.files.get('file')
    upload_session_id = (request.form.get('upload_session_id') or '').strip()
    if not f or not upload_session_id:
        return jsonify({'error': 'file and upload_session_id required'}), 400

    filename = safe_filename(f.filename or '')  # preserves Unicode (e.g. 中文) names

    workspace_root = current_app.config.get('AI_CHAT_WORKSPACE_ROOT') \
        or batch_workspace_root()
    try:
        staging = batch_staging_dir(workspace_root,
                                    g.current_user['userId'],
                                    upload_session_id)
    except WorkspacePathError as e:
        return jsonify({'error': str(e)}), 400

    dest = staging / filename
    f.save(str(dest))

    rel = dest.relative_to(workspace_root).as_posix()
    return jsonify({'name': filename, 'path': rel}), 201


def _clean_opt_text(value) -> str | None:
    text = (value if isinstance(value, str)
            else ('' if value is None else str(value))).strip()
    return text or None


def _validate_callback_url(url: str | None) -> str | None:
    """内部批任务完成回调 URL 校验：空合法，非空必须是 http(s) URL。"""
    if url and not (url.startswith('http://') or url.startswith('https://')):
        return 'callback_url 必须是 http:// 或 https:// 开头的 URL'
    return None


@ai_chat_batches_bp.post('')
@login_required
def create():
    body = request.get_json(silent=True) or {}
    name = (body.get('name') or '').strip()
    prompt = (body.get('prompt') or '').strip()
    template_id = body.get('template_id')
    files = body.get('files') or []
    if not name or not prompt:
        return jsonify({'error': 'name and prompt required'}), 400
    if not isinstance(files, list) or not files:
        return jsonify({'error': 'at least one file required'}), 400
    max_files = get_max_files_per_batch()
    if len(files) > max_files:
        return jsonify({'error': f'每个批任务最多 {max_files} 个子会话（文件）'}), 400
    for f in files:
        if not isinstance(f, dict) or not f.get('path') or not f.get('name'):
            return jsonify({'error': 'each file must have {name, path}'}), 400
    # Path containment: a hostile client used to be able to hand the worker an
    # absolute path or batch-staging/<other-user>/... and have it copied into
    # its own workspace (same check the external API always had).
    path_err = validate_staged_files(files, g.current_user['userId'])
    if path_err:
        return jsonify({'error': path_err}), 400

    # 批任务完成 Webhook（可选）：进入终态时主动 POST 通知；与对外 API 同语义
    callback_url = _clean_opt_text(body.get('callback_url'))
    callback_secret = _clean_opt_text(body.get('callback_secret'))
    url_err = _validate_callback_url(callback_url)
    if url_err:
        return jsonify({'error': url_err}), 400

    agent = (body.get('agent') or '').strip() or None
    model = (body.get('model') or '').strip() or None
    provision_repo = (body.get('provision_repo') or '').strip() or None
    provision_ref = (body.get('provision_ref') or '').strip() or None
    # 入口 A(设计 §5.2):批定义上的动作门禁期望;正则可编译性等在此校验,
    # 非法直接 400,不带病入库。
    try:
        action_checks = agent_ledger.validate_checks(body.get('action_checks'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    # 子代理会话复用名单（空/未传 = 不启用）
    try:
        subagent_reuse = validate_subagent_reuse(body.get('subagent_reuse'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    # 批任务优先级（2026-12-22）：0-100，越大越优先；同优先级按创建时间 FIFO
    try:
        priority = validate_priority(body.get('priority'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    # 批并发上限（2026-10-27）：None/缺省=不限；落 ai_execution_budgets，
    # 引擎 claim 前现读（concurrency_blocked_batches）
    try:
        max_concurrency = validate_max_concurrency(body.get('max_concurrency'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    # 多模型列表（2026-10-27）：与 model 单值是两个独立入口——未传 models
    # 即旧行为（批行 models 列 NULL，派发走 model）；≥2 个时子会话按
    # batch_seq 轮询分配（见 batch_repo.create_batch）
    try:
        models = validate_models(body.get('models'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    # 引用门禁策略（spec §8.2）：存在且 enabled 才放行（失效引用 400）；
    # create_batch 内有同款兜底校验（开放 API/定时扫描直达路径）。
    gate_policy_id = body.get('gatePolicyId') or None
    if gate_policy_id:
        from db import get_db as _get_db
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT enabled FROM gate_policies WHERE id=%s",
                            (gate_policy_id,))
                prow = cur.fetchone()
        if prow is None:
            return jsonify({'error': '引用的门禁策略不存在'}), 400
        if not prow[0]:
            return jsonify({'error': '引用的门禁策略已停用'}), 400
    # Open API 绑定（2026-12-05）：MCP/界面创建的批任务可显式绑定当前用户名下
    # 的启用中密钥；绑定后该批任务即进入该密钥作用域，可用 /v1/ai-batches 查询
    # /结果/取消/追加。密钥必须属于当前用户——否则等于把批任务塞进别人的密钥。
    api_key_id = (body.get('api_key_id') or '').strip() or None
    if api_key_id:
        from db import get_db as _get_db
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute(
                    "SELECT owner_user_id, is_active FROM api_keys WHERE id = %s",
                    (api_key_id,))
                krow = cur.fetchone()
        if krow is None:
            return jsonify({'error': 'API 密钥不存在'}), 400
        if krow[0] != g.current_user['userId']:
            return jsonify({'error': '只能绑定自己的 API 密钥'}), 403
        if not krow[1]:
            return jsonify({'error': 'API 密钥已停用'}), 400
    result = create_batch(g.current_user['userId'],
                          name=name, prompt=prompt,
                          template_id=template_id, files=files,
                          agent=agent, model=model,
                          provision_repo=provision_repo, provision_ref=provision_ref,
                          action_checks=action_checks or None,
                          gate_policy_id=gate_policy_id,
                          gate_retry=bool(body.get('gate_retry')),
                          subagent_reuse=subagent_reuse or None,
                          models=models,
                          api_key_id=api_key_id,
                          callback_url=callback_url,
                          callback_secret=callback_secret,
                          priority=priority)
    # 并发上限在 notify 之前落库：worker 被唤醒后的首个 claim tick 就会读
    # 预算表，晚落会让首批子任务超上限被认领。create_batch 的 RETURNING 行
    # 不含预算子查询——落完重拉 detail，保证创建响应回显真实生效值
    if max_concurrency is not None:
        from utils.execution_budget import upsert_batch_concurrency
        upsert_batch_concurrency(result['batch']['id'], max_concurrency)
        result = get_batch_detail(g.current_user['userId'], result['batch']['id'])
    # Wake the worker so it picks up the new pending sessions immediately.
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result), 201


@ai_chat_batches_bp.get('')
@login_required
def list_():
    page = int(request.args.get('page', 1))
    page_size = min(int(request.args.get('pageSize', 20)), 100)
    result = list_batches(g.current_user['userId'],
                          page=page, page_size=page_size)
    # 可配置的子会话个数上限随列表下发：新建/追加对话框的客户端预检用
    # （/ai/settings 是管理员接口，普通用户读不到自己的可用上限）
    result['maxSessions'] = get_max_files_per_batch()
    return jsonify(result)


@ai_chat_batches_bp.get('/<batch_id>')
@login_required
def detail(batch_id):
    body = get_batch_detail(g.current_user['userId'], batch_id)
    if not body:
        return jsonify({'error': 'not found'}), 404
    return jsonify(body)


def _authorize_child(batch_id: str, sid: str) -> str | None:
    """批任务归属 + 子会话归属校验;通过返回子会话的 oc_session_id,否则 None。"""
    from db import get_db as _get_db
    user_id = g.current_user['userId']
    if not get_batch_detail(user_id, batch_id):
        return None
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT opencode_session_id FROM ai_chat_sessions "
                "WHERE id = %s AND batch_id = %s",
                (sid, batch_id),
            )
            row = cur.fetchone()
    return row[0] if row else None


@ai_chat_batches_bp.get('/<batch_id>/children/<sid>/tool-calls')
@login_required
def child_tool_calls(batch_id, sid):
    """动作账本查询(设计 §5.2 编写辅助):该子会话及其子代理树实际发生的
    工具调用,按时间序;写正则时从这里取材。"""
    oc_sid = _authorize_child(batch_id, sid)
    if oc_sid is None:
        return jsonify({'error': 'not found'}), 404
    from db import get_db as _get_db
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM ai_chat_subtasks WHERE root_session_id = %s",
                (sid,),
            )
            ids = [oc_sid] + [r[0] for r in cur.fetchall()]
            cur.execute(
                """
                SELECT oc_session_id, subtask_id, tool, args_text, state, occurred_at
                FROM agent_tool_calls
                WHERE oc_session_id = ANY(%s)
                ORDER BY occurred_at, id
                """,
                (ids,),
            )
            calls = [
                {'ocSessionId': r[0], 'subtaskId': r[1], 'tool': r[2],
                 'args': (r[3] or '')[:2000], 'state': r[4],
                 'occurredAt': r[5].isoformat() if r[5] else None}
                for r in cur.fetchall()
            ]
    return jsonify({'calls': calls})


@ai_chat_batches_bp.post('/<batch_id>/children/<sid>/gate/dry-run')
@login_required
def gate_dry_run(batch_id, sid):
    """试跑核对(设计 §5.2 编写辅助):保存期望前按 tree 作用域对现有账本
    跑一次匹配,返回命中数与样例,验证正则写得对不对。"""
    oc_sid = _authorize_child(batch_id, sid)
    if oc_sid is None:
        return jsonify({'error': 'not found'}), 404
    body = request.get_json(silent=True) or {}
    # spec §10：verifier 条目「无法预演」要显式标注——不假装跑过证据匹配
    if (body.get('check_type') or '').strip() == 'verifier':
        return jsonify({'supported': False,
                        'note': 'verifier 类型需真实会话由判官核对,无法预演'})
    tool = (body.get('tool') or '').strip()
    pattern = (body.get('args_pattern') or '').strip()
    require_state = (body.get('require_state') or 'completed').strip()
    if not tool or not pattern:
        return jsonify({'error': 'tool and args_pattern required'}), 400
    # 12 号 §7-5：dry-run 与登记/核对同一 PG 口径——Python re 放行但 PG 拒绝
    # 的方言此前会在这里过审、执行时 `args_text ~ %s` 抛 InvalidRegularExpression → 500
    try:
        agent_ledger.validate_pg_regex(pattern)
    except ValueError as e:
        return jsonify({'error': f'args_pattern {e}'}), 400
    return jsonify(agent_ledger.count_tree_tool_calls(
        sid, tool, pattern, require_state))


@ai_chat_batches_bp.post('/action-checks/extract')
@login_required
def extract_action_checks():
    """AI 自动提炼(设计 §5.2,入口 A/B 的预填器):分析任务文本 + Agent +
    Skill 步骤,产出门禁期望建议。只产出建议,登记仍走创建/模板保存的人工确认。"""
    body = request.get_json(silent=True) or {}
    task_text = (body.get('task_text') or '').strip()
    if not task_text:
        return jsonify({'error': 'task_text required'}), 400
    from utils.action_check_extractor import extract_action_checks
    try:
        checks = extract_action_checks(task_text,
                                       agent=body.get('agent'),
                                       skills=body.get('skills'))
    except RuntimeError as e:
        return jsonify({'error': str(e)}), 502
    except ValueError as e:
        return jsonify({'error': f'提炼结果未通过校验: {e}'}), 502
    return jsonify({'checks': checks})


@ai_chat_batches_bp.post('/<batch_id>/action-checks/attach')
@login_required
def attach_action_checks(batch_id):
    """入口 D(设计 §5.2):对批任务下指定子会话补挂期望(运行中/排队中均可,
    终态核对时生效)。管理员专用;批量补挂逐会话登记,幂等。"""
    user_id = g.current_user['userId']
    if g.current_user.get('role') != 'admin':
        return jsonify({'error': 'admin only'}), 403
    if not get_batch_detail(user_id, batch_id):
        return jsonify({'error': 'not found'}), 404
    body = request.get_json(silent=True) or {}
    session_ids = body.get('session_ids') or []
    try:
        checks = agent_ledger.validate_checks(body.get('checks'))
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if not session_ids or not checks:
        return jsonify({'error': 'session_ids and checks required'}), 400
    from db import get_db as _get_db
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id FROM ai_chat_sessions "
                "WHERE batch_id = %s AND id = ANY(%s)",
                (batch_id, session_ids),
            )
            valid = [r[0] for r in cur.fetchall()]
    registered = 0
    for sid in valid:
        registered += agent_ledger.register_session_expectations(
            sid, checks, source='batch')
    return jsonify({'registered': registered, 'sessions': len(valid)})


@ai_chat_batches_bp.patch('/<batch_id>')
@login_required
def update_config(batch_id):
    body = request.get_json(silent=True) or {}
    agent = (body.get('agent') or '').strip() or None
    model = (body.get('model') or '').strip() or None
    provision_repo = (body.get('provision_repo') or '').strip() or None
    provision_ref = (body.get('provision_ref') or '').strip() or None
    # 编辑动作门禁(设计 §5.2 入口 A)/修正开关(设计 §5.4):显式传入才更新,
    # 未传保持原值。action_checks 必须落 ai_chat_batches.action_checks 列——
    # 编辑对话框重开时的预填就读这一列;只写 action_expectations 行而不落列,
    # 保存后再打开设置门禁就"消失"了。先校验再落库,校验失败不半更新。
    checks = None
    patch_kwargs = {}
    # 完成回调字段（显式键哨兵语义；未传保留原值，兼容旧调用方与已有回调）
    if 'callback_url' in body or 'callbackUrl' in body:
        raw_cb = (body.get('callback_url') if 'callback_url' in body
                  else body.get('callbackUrl'))
        cb_url = _clean_opt_text(raw_cb)
        url_err = _validate_callback_url(cb_url)
        if url_err:
            return jsonify({'error': url_err}), 400
        patch_kwargs['callback_url'] = cb_url
    if 'callback_secret' in body or 'callbackSecret' in body:
        raw_cb_secret = (body.get('callback_secret') if 'callback_secret' in body
                         else body.get('callbackSecret'))
        patch_kwargs['callback_secret'] = _clean_opt_text(raw_cb_secret)
    if 'action_checks' in body:
        try:
            checks = agent_ledger.validate_checks(body.get('action_checks'))
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        patch_kwargs['action_checks'] = checks or None
    if 'gate_retry' in body:
        patch_kwargs['gate_retry'] = bool(body.get('gate_retry'))
    # 引用门禁策略（spec §8.2）：哨兵语义——显式传入才更新，`null`=解绑；
    # 引用不存在/已停用 400（update_batch_config 内有同款兜底校验）。
    if 'gatePolicyId' in body:
        gp = body.get('gatePolicyId') or None
        if gp:
            from db import get_db as _get_db
            with _get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT enabled FROM gate_policies WHERE id=%s",
                                (gp,))
                    prow = cur.fetchone()
            if prow is None:
                return jsonify({'error': '引用的门禁策略不存在'}), 400
            if not prow[0]:
                return jsonify({'error': '引用的门禁策略已停用'}), 400
        patch_kwargs['gate_policy_id'] = gp
    if 'subagent_reuse' in body:
        try:
            patch_kwargs['subagent_reuse'] = validate_subagent_reuse(
                body.get('subagent_reuse'))
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
    # 批任务优先级（2026-12-22）：显式键哨兵语义，未传保持原值；null=归 0；
    # 仅影响仍在排队的子任务，下一个调度 tick 即按新优先级认领。
    if 'priority' in body:
        try:
            patch_kwargs['priority'] = validate_priority(body.get('priority'))
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
    # 批并发上限（2026-10-27）：显式键哨兵语义，null=清除上限；先校验再
    # 落库（不半更新）。不进 patch_kwargs——它不落 ai_chat_batches 行，
    # update_batch_config 也没有这个参数，写入走预算表窄更新
    max_concurrency = None
    max_concurrency_set = 'max_concurrency' in body
    if max_concurrency_set:
        try:
            max_concurrency = validate_max_concurrency(body.get('max_concurrency'))
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
    # 多模型列表（2026-10-27）：显式键哨兵，null=回到单模型（清列表+pending
    # 子会话分配）。服务层会把批行 model 列同步为首模型；这里再把主 UPDATE
    # 用的 model 参数对齐，避免中间态不一致
    models_set = 'models' in body
    models = None
    if models_set:
        try:
            models = validate_models(body.get('models'))
        except ValueError as e:
            return jsonify({'error': str(e)}), 400
        if not model and models:
            model = models[0]
    # 名称/提示词（编辑对话框，2026-09-29）：显式传入才更新，非空校验与
    # 创建口径一致（name ≤200 字符）；prompt 对待运行/重试/重执行子任务
    # 生效（worker 派发实时读 batch.prompt），运行中/已完成的不受影响。
    if 'name' in body:
        name = (body.get('name') or '').strip()
        if not name:
            return jsonify({'error': 'name 不能为空'}), 400
        if len(name) > 200:
            return jsonify({'error': 'name 最长 200 字符'}), 400
        patch_kwargs['name'] = name
    if 'prompt' in body:
        prompt = (body.get('prompt') or '').strip()
        if not prompt:
            return jsonify({'error': 'prompt 不能为空'}), 400
        patch_kwargs['prompt'] = prompt
    result = update_batch_config(g.current_user['userId'], batch_id, agent=agent, model=model,
                                 provision_repo=provision_repo, provision_ref=provision_ref,
                                 models=models if models_set else _UNSET,
                                 **patch_kwargs)
    if result is None:
        return jsonify({'error': 'not found'}), 404
    # 并发上限走预算表窄更新（只动并发列，保住同行可能已有的 token/cost/
    # 时长预算）；引擎下轮 claim 即生效。update_batch_config 返回的 detail
    # 快照生成于本次写入之前——重拉一次，否则响应带旧值、前端列表行被
    # 旧值替换，编辑对话框重开就回显旧上限（E2E 实证）
    if max_concurrency_set:
        from utils.execution_budget import upsert_batch_concurrency
        upsert_batch_concurrency(batch_id, max_concurrency)
        result = get_batch_detail(g.current_user['userId'], batch_id)
    # 未终态子任务同步替换期望,已终态子任务的历史核对结果保持原样。
    # 换策略/解绑（spec §8.2）同样要同步：同步集是「策略 ∪ 批（模板兜底）」
    # 合并集，在 UPDATE 落列之后现查（gate_policy_id 已是最新值）——合并
    # 事实源在 gate_policy_repo.merged_action_checks，与 worker 派发共用。
    if 'action_checks' in body or 'gatePolicyId' in body:
        from utils.gate_policy_repo import merged_action_checks
        agent_ledger.sync_batch_expectations(
            batch_id, merged_action_checks(batch_id))
    return jsonify(result)


@ai_chat_batches_bp.delete('/<batch_id>')
@login_required
def remove(batch_id):
    """Delete a batch. P0 spec 10.4: a non-terminal batch (pending/running/
    paused) cannot be deleted directly — the caller must pass stop=1 to run
    "stop then delete", which cancels every child first and waits (bounded)
    for running children to land before tearing workspaces down."""
    user_id = g.current_user['userId']
    body = get_batch_detail(user_id, batch_id)
    if not body:
        return jsonify({'error': 'not found'}), 404
    status = body['batch']['status']
    stop_first = request.args.get('stop', '').lower() in ('1', 'true') \
        or bool((request.get_json(silent=True) or {}).get('stop'))
    if status not in ('completed', 'partial', 'failed'):
        if not stop_first:
            return jsonify({'error': {
                'code': 'BATCH_NOT_TERMINAL',
                'message': '运行中的批任务不能直接删除，请先停止任务',
                'retryable': False,
                'operation': 'delete_batch',
            }}), 409
        try:
            cancel_batch(user_id, batch_id)
        except ValueError:
            pass  # became terminal concurrently
        from utils.batch_engine import get_worker
        get_worker().notify()
        # Bounded drain（P0 spec §7.2 / H2 修复）：超时不得继续删除——与对外
        # API 语义一致，返回 409 并保留任务与工作区（消灭幽灵执行）。
        import time as _time
        deadline = _time.time() + DRAIN_TIMEOUT_SEC
        drained = False
        while _time.time() < deadline:
            d = get_batch_detail(user_id, batch_id)
            if not d or not any(s['status'] == 'running' for s in d['sessions']):
                drained = True
                break
            _time.sleep(0.3)
        if not drained:
            return jsonify({'error': {
                'code': 'BATCH_DRAIN_TIMEOUT',
                'message': '等待运行中子任务停止超时，批任务与工作区已保留，请稍后重试',
                'retryable': True,
                'operation': 'delete_batch',
            }}), 409
        body = get_batch_detail(user_id, batch_id) or body
    # Tear down per-child workspaces before DB cascade
    workspace_root = current_app.config.get('AI_CHAT_WORKSPACE_ROOT') \
        or batch_workspace_root()
    # cleanup_batch_workspaces sweeps both the unified and the legacy root
    cleanup_batch_workspaces(workspace_root, user_id, body['sessions'])
    delete_batch(user_id, batch_id)
    return '', 204


@ai_chat_batches_bp.post('/<batch_id>/cancel')
@login_required
def cancel(batch_id):
    """中断整个批次：排队中的子任务直接取消，运行中的协作式中断，已暂停的
    同步落成 cancelled。中断不是终局 —— /resume 可把 cancelled 子任务在原
    工作上继续执行。"""
    try:
        result = cancel_batch(g.current_user['userId'], batch_id)
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    if result is None:
        return jsonify({'error': 'not found'}), 404
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result)


@ai_chat_batches_bp.post('/<batch_id>/pause')
@login_required
def pause(batch_id):
    """暂停整批排队/运行中的子任务：运行中的回合被协作式 abort 后落在非终态
    'paused'（不占 failed 计数）。之后 /resume 从原 OpenCode 会话续跑。与
    /cancel（中断）的区别：暂停是"温和的停"，语义上是执行中的歇脚。"""
    try:
        result = pause_batch(g.current_user['userId'], batch_id)
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    if result is None:
        return jsonify({'error': 'not found'}), 404
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result)


@ai_chat_batches_bp.post('/<batch_id>/resume')
@login_required
def resume(batch_id):
    """继续执行已暂停/已中断的批任务：paused/cancelled 子任务恢复为 pending——
    已开跑过的在原 OpenCode 会话/工作区上续跑（保留历史），排队中被停的正常
    执行。与 retry-failed（重试 failed）互补，各自动各自的状态集合。"""
    try:
        result = resume_batch(g.current_user['userId'], batch_id)
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    if result is None:
        return jsonify({'error': 'not found'}), 404
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result)


@ai_chat_batches_bp.post('/<batch_id>/retry-failed')
@login_required
def retry_failed(batch_id):
    # 2026-09-29 起与「重新执行」同语义（全新一轮）：reset_failed_to_pending
    # 内部先清工作区再走重排事务，任一工作区重置失败即整体放弃（库未动）。
    try:
        count = reset_failed_to_pending(g.current_user['userId'], batch_id)
    except Exception as e:
        return jsonify({'error': f'工作区重置失败: {e}'}), 500
    if count:
        from utils.batch_engine import get_worker
        get_worker().notify()
    return jsonify({'retried': count})


@ai_chat_batches_bp.post('/<batch_id>/sessions/<session_id>/cancel')
@login_required
def cancel_single_child(batch_id, session_id):
    """Cancel a single child session within a batch."""
    try:
        result = cancel_child(g.current_user['userId'], batch_id, session_id)
    except ValueError as e:
        return jsonify({'error': str(e)}), 409
    if result is None:
        return jsonify({'error': 'not found'}), 404
    # Notify worker to pick up the cancellation
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result)


@ai_chat_batches_bp.post('/<batch_id>/append')
@login_required
def append(batch_id):
    body = request.get_json(silent=True) or {}
    files = body.get('files') or []
    if not isinstance(files, list) or not files:
        return jsonify({'error': 'at least one file required'}), 400
    for f in files:
        if not isinstance(f, dict) or not f.get('path') or not f.get('name'):
            return jsonify({'error': 'each file must have {name, path}'}), 400
    path_err = validate_staged_files(files, g.current_user['userId'])
    if path_err:
        return jsonify({'error': path_err}), 400
    try:
        result = append_to_batch(g.current_user['userId'], batch_id, files)
    except ValueError as e:
        return jsonify({'error': str(e)}), 400
    if result is None:
        return jsonify({'error': 'not found'}), 404
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result)


@ai_chat_batches_bp.post('/<batch_id>/sessions/<session_id>/resume')
@login_required
def resume_single_child(batch_id, session_id):
    """Continue one PAUSED child in place (from where it stopped). Unlike the
    batch-level /resume, other paused/cancelled children stay untouched."""
    try:
        result = resume_child(g.current_user['userId'], batch_id, session_id)
    except ValueError as e:
        return jsonify(_child_state_error(e)), 409
    if result is None:
        return jsonify({'error': 'not found'}), 404
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result)


@ai_chat_batches_bp.post('/<batch_id>/sessions/<session_id>/continue')
@login_required
def continue_single_child(batch_id, session_id):
    """人工 continuation（P0 spec §7.1）：在终态（completed/failed/cancelled）
    批子会话上追加一轮对话。非终态 409（worker 独家驱动）；成功 202，worker
    按 continue_prompt 在原 OpenCode 会话上串行续跑。普通发送入口对非终态
    批子会话已收紧为 409 BATCH_SESSION_CONTROLLED，这是它的人工替代通道。"""
    body = request.get_json(silent=True) or {}
    prompt = (body.get('prompt') or '').strip()
    if not prompt:
        return jsonify({'error': 'prompt required'}), 400
    # P0 §7.3：持旧 generation 的 CAS-miss → 结构化 VERSION_CONFLICT（可重试）
    if _active_turn_exists(session_id):
        return jsonify({'error': {
            'code': 'TURN_ALREADY_RUNNING', 'message': '该子会话已有执行中的回合',
            'retryable': False, 'operation': 'continue_child'}}), 409
    try:
        result = continue_child(g.current_user['userId'], batch_id, session_id,
                                prompt)
    except ValueError as e:
        return jsonify(_child_state_error(e)), 409
    if result is None:
        return jsonify({'error': 'not found'}), 404
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result), 202


@ai_chat_batches_bp.post('/<batch_id>/sessions/<session_id>/reexecute')
@login_required
def reexecute(batch_id, session_id):
    # 重新执行=全新一轮（2026-09-29）：先清空并重建会话工作区（上一轮
    # 残留文件会污染新一轮；staged 输入由 worker 派发时的
    # _prepare_workspace 重新恢复，.opencode 技能/预置仓库同样重新布置），
    # 再走重排事务（清消息/变更登记/子代理/账本/门禁期望）。
    from utils.workspace import reset_session_workspace
    from db import get_db as _get_db
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT s.workspace_path FROM ai_chat_sessions s "
                "JOIN ai_chat_batches b ON s.batch_id = b.id "
                "WHERE s.id = %s AND s.batch_id = %s AND b.user_id = %s",
                (session_id, batch_id, g.current_user['userId']),
            )
            row = cur.fetchone()
    if not row:
        return jsonify({'error': 'not found'}), 404
    workspace_path = row[0]
    if workspace_path:
        try:
            reset_session_workspace(workspace_path)
        except Exception as e:
            return jsonify({'error': f'工作区重置失败: {e}'}), 500
    try:
        result = reexecute_child(g.current_user['userId'], batch_id, session_id)
    except ValueError as e:
        return jsonify(_child_state_error(e)), 409
    if result is None:
        return jsonify({'error': 'not found'}), 404
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify(result)

# ---------------------------------------------------------------------------
# P1 事件流 / attempt 链 / 命令平面（spec §7.2/§8.1）
# ---------------------------------------------------------------------------

@ai_chat_batches_bp.post('/<batch_id>/commands')
@login_required
def submit_batch_command(batch_id):
    """统一命令入口（P1 §8.1，缺口补齐 4.3）：内部 UI/脚本经命令表落意图，
    幂等键缺省由 (type, batch, requester) 派生；同步应用（既有 HTTP 语义，
    pause 立即生效——实现取舍见 utils/execution_commands.py docstring）。"""
    from utils import execution_commands
    from utils.batch_repo import (pause_batch, resume_batch, cancel_batch,
                                  reset_failed_to_pending)
    body = request.get_json(silent=True) or {}
    command_type = (body.get('type') or body.get('commandType') or '').strip()
    idem = (request.headers.get('Idempotency-Key') or '').strip()
    if not command_type:
        return jsonify({'error': {'code': 'COMMAND_REJECTED',
                                  'message': 'type 必填（pause/resume/cancel/retry）',
                                  'retryable': False,
                                  'operation': 'submit_command'}}), 400
    user = g.current_user
    if not get_batch_detail(user['userId'], batch_id):
        return jsonify({'error': 'not found'}), 404
    try:
        cmd = execution_commands.submit_command(
            command_type, batch_id=batch_id, requested_by=user['userId'],
            requested_by_kind='user', payload=body,
            expected_generation=body.get('expectedGeneration'),
            idempotency_key=idem or None)
    except ValueError as e:
        return jsonify({'error': {'code': 'COMMAND_REJECTED',
                                  'message': str(e), 'retryable': False,
                                  'operation': 'submit_command'}}), 400
    applied, snapshot = True, None
    try:
        if command_type == 'pause':
            dd = pause_batch(user['userId'], batch_id)
            snapshot = dd['batch']['status'] if dd else None
        elif command_type == 'resume':
            dd = resume_batch(user['userId'], batch_id)
            snapshot = dd['batch']['status'] if dd else None
        elif command_type == 'cancel':
            cancel_batch(user['userId'], batch_id)
            snapshot = 'cancel_requested'
        elif command_type in ('retry', 'retry-failed'):
            snapshot = {'retried': reset_failed_to_pending(
                user['userId'], batch_id)}
        else:
            applied = False
    except ValueError as e:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='VERSION_CONFLICT')
        return jsonify({'commandId': cmd['id'], 'duplicate': cmd['duplicate'],
                        'status': 'rejected',
                        'error': {'code': 'VERSION_CONFLICT',
                                  'message': str(e), 'retryable': True}}), 409
    except OSError as e:
        # retry 会先清工作区（fs 先于库，fail-closed）：重置失败时命令未生效，
        # 账本按 rejected 收口，不留悬挂 pending。
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='WORKSPACE_RESET_FAILED')
        return jsonify({'commandId': cmd['id'], 'duplicate': cmd['duplicate'],
                        'status': 'rejected',
                        'error': {'code': 'WORKSPACE_RESET_FAILED',
                                  'message': f'工作区重置失败: {e}',
                                  'retryable': True}}), 500
    if applied:
        execution_commands.finish_command(cmd['id'], 'applied',
                                          result_snapshot={'result': snapshot})
        from utils.batch_engine import get_worker
        get_worker().notify()
    else:
        execution_commands.finish_command(cmd['id'], 'rejected',
                                          error_code='UNSUPPORTED')
    return jsonify({'commandId': cmd['id'], 'duplicate': cmd['duplicate'],
                    'status': 'applied' if applied else 'rejected',
                    'result': snapshot}), (200 if cmd['duplicate'] else 202)


@ai_chat_batches_bp.get('/<batch_id>/commands')
@login_required
def list_batch_commands(batch_id):
    """命令历史（P1 §10，缺口补齐 4.2 数据源）：该批全部命令按时间倒序。"""
    if not get_batch_detail(g.current_user['userId'], batch_id):
        return jsonify({'error': 'not found'}), 404
    from db import get_db
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT id, command_type, requested_by, requested_by_kind, "
                "  status, error_code, result_snapshot, created_at, applied_at "
                "FROM ai_execution_commands WHERE batch_id = %s "
                "ORDER BY created_at DESC LIMIT 100", (batch_id,))
            cols = ['commandId', 'type', 'requestedBy', 'requestedByKind',
                    'status', 'errorCode', 'result', 'createdAt', 'appliedAt']
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        for k in ('createdAt', 'appliedAt'):
            if r.get(k) is not None:
                r[k] = r[k].isoformat()
    return jsonify({'commands': rows})


@ai_chat_batches_bp.get('/<batch_id>/commands/<command_id>')
@login_required
def batch_command_status(batch_id, command_id):
    """命令状态查询（幂等提交后的轮询面）。"""
    from utils import execution_commands
    cmd = execution_commands.get_command(command_id)
    if not cmd or cmd.get('batchId') != batch_id:
        return jsonify({'error': 'not found'}), 404
    return jsonify({'commandId': cmd['id'], 'type': cmd['commandType'],
                    'status': cmd['status'],
                    'result': cmd.get('resultSnapshot')})

@ai_chat_batches_bp.post('/<batch_id>/force-stop')
@login_required
def force_stop(batch_id):
    """P1 §6.4 `force_stop`（缺口补齐 4）：drain 超时后的管理员强制通道。
    立即取消全部非终态子任务（fencing+1 使旧执行体失效），批次落 failed。"""
    from utils.batch_repo import force_stop_batch
    from utils import execution_commands
    user = g.current_user
    if user.get('role') != 'admin':
        return jsonify({'error': {'code': 'FORBIDDEN',
                                  'message': '仅管理员可强制停止',
                                  'retryable': False,
                                  'operation': 'force_stop'}}), 403
    body = request.get_json(silent=True) or {}
    idem = (request.headers.get('Idempotency-Key') or '').strip()
    try:
        cmd = execution_commands.submit_command(
            'force_stop', batch_id=batch_id, requested_by=user['userId'],
            requested_by_kind='user', payload=body,
            idempotency_key=idem or None)
    except ValueError as e:
        return jsonify({'error': {'code': 'COMMAND_REJECTED',
                                  'message': str(e), 'retryable': False,
                                  'operation': 'force_stop'}}), 400
    result = force_stop_batch(batch_id, operator=user['userId'])
    execution_commands.finish_command(cmd['id'], 'applied',
                                      result_snapshot=result)
    from utils.batch_engine import get_worker
    get_worker().notify()
    return jsonify({'commandId': cmd['id'], 'duplicate': cmd['duplicate'],
                    **result})


@ai_chat_batches_bp.get('/<batch_id>/events')
@login_required
def batch_events_page(batch_id):
    """事件分页（管理/排障用）：与对外 /v1/ai-batches/<id>/events 同一事实源。"""
    from utils import batch_events
    body = get_batch_detail(g.current_user['userId'], batch_id)
    if not body:
        return jsonify({'error': 'not found'}), 404
    try:
        after_seq = max(0, int(request.args.get('afterSeq', 0)))
        limit = min(max(1, int(request.args.get('limit', 100))), 500)
    except (TypeError, ValueError):
        return jsonify({'error': 'afterSeq 与 limit 必须是整数'}), 400
    # P1 §7.3（缺口补齐）：游标过旧（保留期裁剪后）→ CURSOR_EXPIRED，与对外一致
    from db import get_db as _gdb
    with _gdb() as _conn:
        with _conn.cursor() as _cur:
            _cur.execute("SELECT min(event_seq) FROM ai_batch_events "
                         "WHERE batch_id = %s", (batch_id,))
            _row = _cur.fetchone()
    min_seq = _row[0] if _row and _row[0] is not None else None
    if after_seq > 0 and min_seq is not None and after_seq < min_seq - 1:
        return jsonify({'error': {
            'code': 'CURSOR_EXPIRED',
            'message': f'afterSeq 过旧：保留期内的最早事件为 {min_seq}，请从该位置重新拉取',
            'retryable': True, 'earliestSeq': min_seq}}), 410
    rows = batch_events.read_events(batch_id, after_seq=after_seq, limit=limit)
    return jsonify({'batchId': batch_id, 'events': rows,
                    'nextAfterSeq': rows[-1]['event_seq'] if rows else after_seq,
                    'hasMore': len(rows) >= limit})


@ai_chat_batches_bp.get('/<batch_id>/attempts')
@login_required
def batch_attempts(batch_id):
    """attempt 链（P1 §8.1）：批下全部子任务的执行尝试 + 租约/心跳/恢复原因。"""
    from db import get_db as _get_db
    if not get_batch_detail(g.current_user['userId'], batch_id):
        return jsonify({'error': 'not found'}), 404
    with _get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "SELECT a.id, a.session_id, a.attempt_no, a.parent_attempt_id, "
                "a.operation, a.status, a.error_code, a.recovery_reason, "
                "a.lease_owner, a.lease_until, a.heartbeat_at, a.fencing_token, "
                "a.started_at, a.finished_at "
                "FROM ai_execution_attempts a "
                "JOIN ai_chat_sessions s ON s.id = a.session_id "
                "WHERE s.batch_id = %s "
                "ORDER BY s.batch_seq, a.attempt_no", (batch_id,))
            cols = [d[0] for d in cur.description]
            rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        for k in ('lease_until', 'heartbeat_at', 'started_at', 'finished_at'):
            if r.get(k) is not None:
                r[k] = r[k].isoformat()
    return jsonify({'batchId': batch_id, 'attempts': rows})


@ai_chat_batches_bp.get('/events')
@login_required_sse
def batch_events_sse():
    """批次事件流 SSE（P1 spec §7.2）。

    - 帧类型：batch_event（带 eventId/eventSeq）/ batch_done / : ping（15s）；
    - 断线重连：Last-Event-ID（或 ?afterSeq=）从该位置补发；
    - 30 分钟硬上限关流；非归属批次静默剔除（login_required_sse + 逐 id 过滤）。
    """
    import json as _json
    import time as _time
    from flask import Response, stream_with_context
    ids = [i.strip() for i in (request.args.get('ids') or '').split(',') if i.strip()][:20]
    if not ids:
        return jsonify({'error': 'ids required'}), 400
    user_id = g.current_user['userId']
    # 连接建立阶段池饥饿 → 503+Retry-After（客户端重连），不 500
    try:
        # 归属过滤一条 IN 查询（2026-10-09）：原先逐 id 调 get_batch_detail——
        # 每次都是「批次行 + 全部子会话行 + gate 子查询」的重量级 detail，
        # ×最多 20 个 id ×每次重连（前端列表轮询曾每 10s 重建连接）。
        from db import get_db as _get_db
        with _get_db() as conn:
            with conn.cursor() as cur:
                cur.execute("SELECT id FROM ai_chat_batches "
                            "WHERE id = ANY(%s) AND user_id = %s",
                            (ids, user_id))
                owned_set = {r[0] for r in cur.fetchall()}
        # 保持请求顺序（tick 循环与游标确定性）；非归属/不存在静默剔除
        owned = [bid for bid in ids if bid in owned_set]
    except psycopg2.pool.PoolError:
        resp = jsonify({'error': 'server busy, retry shortly'})
        resp.headers['Retry-After'] = '5'
        resp.headers['X-Accel-Buffering'] = 'no'
        return resp, 503
    try:
        after = {bid: max(0, int(request.args.get('afterSeq', 0))) for bid in owned}
    except (TypeError, ValueError):
        after = {bid: 0 for bid in owned}
    last_event_id = request.headers.get('Last-Event-ID') or ''

    def _generate_body():
        from utils import batch_events
        yield ': connected\n\n'
        # Last-Event-ID 形如 "<batchId>:<seq>"——重连时按批次恢复游标
        if last_event_id and ':' in last_event_id:
            lbid, _, lseq = last_event_id.rpartition(':')
            if lbid in after:
                try:
                    after[lbid] = max(after[lbid], int(lseq))
                except ValueError:
                    pass
        deadline = _time.time() + 30 * 60
        # 双节拍：事件拾取 1s / ping+终态检查 15s。M11（d5a03473）把整个循环
        # 统一到 15s 盲等压 DB 池，代价是推送拾取时延均值 +7.5s——前端契约是
        # 「SSE 推送先于 10s 列表轮询刷新徽标」（aiChatBatches.subscribeListEvents
        # 防抖 3s + worker 落事件 ~4.5s，留给拾取的窗口 ~1.7s），15s 盲等下该
        # 契约在相位上不可能达成（ui-journeys 用例9 三轮全量 2/3 超窗）。
        # 2026-10-09（9c4736c6）已把单次 tick 瘦身为「一条状态 IN 查询」；此处
        # 事件读再合并成单查询（batch_events.read_events_many，一次借用），1s
        # 节拍的借连接率（1/2s·连接）不高于旧 15s × 逐批读的峰值，拾取时延
        # 回到 ≤1s。终态检查/ping 维持 15s 低频（只为收流，不影响时延契约）。
        event_tick = 1.0
        slow_tick = 15.0
        last_slow = 0.0
        while _time.time() < deadline:
            # 池饥饿降级（压测发现：大量 SSE 同相位 tick 瞬时借满连接池时，
            # 不处理会把 PoolError 抛进生成器直接断流/500）——本轮跳过等下一
            # tick，游标未动故事件不丢；get_db 自身已有 1s 排队等待。
            try:
                rows_all = batch_events.read_events_many(owned, after, limit=400)
                for r in rows_all:
                    bid = r['batch_id']
                    after[bid] = r['event_seq']
                    frame = {'eventId': f"{bid}:{r['event_seq']}",
                             'eventSeq': r['event_seq'],
                             'type': r['event_type'],
                             'data': r.get('payload') or {}}
                    yield (f"id: {bid}:{r['event_seq']}\n"
                           f"event: batch_event\n"
                           f"data: {_json.dumps(frame, ensure_ascii=False)}\n\n")
                # 终态检查：全部批次终态 → batch_done 收流（慢节拍）。一条 IN
                # 查询取 status 列（2026-10-09）：原先逐批调 get_batch_detail
                # 是 DB 池同相位瞬时借满的主源。缺失行（批次已删）按
                # completed 收流，语义与旧代码一致。
                statuses = None
                if _time.time() - last_slow >= slow_tick:
                    last_slow = _time.time()
                    from db import get_db as _gdb
                    with _gdb() as conn:
                        with conn.cursor() as cur:
                            cur.execute("SELECT id, status FROM ai_chat_batches "
                                        "WHERE id = ANY(%s) AND user_id = %s",
                                        (owned, user_id))
                            status_map = dict(cur.fetchall())
                    statuses = [status_map.get(bid, 'completed') for bid in owned]
                    yield ping_frame()
            except psycopg2.pool.PoolError:
                yield ': pool-busy\n\n'
                _time.sleep(slow_tick)
                continue
            if statuses and all(st in ('completed', 'partial', 'failed')
                                for st in statuses):
                done_frame = _json.dumps({'statuses': dict(zip(owned, statuses))})
                yield f"event: batch_done\ndata: {done_frame}\n\n"
                return
            _time.sleep(event_tick)

    # SSE 并发准入：与聊天 SSE 共用线程池预算，满载 503 让浏览器退避重连
    slot = acquire_sse_slot()
    if slot is None:
        return jsonify({'error': {
            'code': 'SSE_CAPACITY',
            'message': '事件流并发已满，请稍后重试',
            'retryable': True,
        }}), 503, {'Retry-After': '3', 'X-Accel-Buffering': 'no'}

    def generate():
        try:
            yield from _generate_body()
        finally:
            slot.release()

    resp = Response(stream_with_context(generate()),
                    mimetype='text/event-stream')
    resp.headers['Cache-Control'] = 'no-cache'
    resp.headers['X-Accel-Buffering'] = 'no'
    resp.call_on_close(slot.release)
    return resp

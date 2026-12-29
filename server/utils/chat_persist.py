"""Server-side persistence of AI chat assistant turns, decoupled from the
browser SSE connection.

A per-session daemon thread subscribes to OpenCode's event stream and persists
the assistant message on `session.idle`, so switching sessions mid-stream no
longer loses tool calls / partial output. The accumulation helpers are also
used by the browser SSE proxy so both share one tested implementation."""
import logging
import secrets
import threading
import time

from db import get_db
from utils.runtime import get_runtime
from utils.ai_message_meta import (
    meta_from_info, aggregate_metas, public_meta)
from utils.json_safe import dumps_jsonb
from utils.notifier import create_notification
from config import AI_CHAT_NOTIFY_MIN_SECONDS

logger = logging.getLogger(__name__)

# Debounce for mid-turn (incremental) persistence: at most one DB upsert this
# often while a turn streams, so switching sessions mid-stream recovers the
# partial answer (incl. tool calls) instead of only the on-idle final snapshot.
INCREMENTAL_PERSIST_INTERVAL = 1.0  # seconds

INACTIVITY_TIMEOUT = 30 * 60  # seconds; read timeout on the event stream. The
# listener exits after this much *silence* on the scoped stream (no bytes). If
# OpenCode emits keepalives the thread may live longer, until a real stream end.

_listeners = {}          # sid -> threading.Thread
_lock = threading.Lock()


def event_session_id(props):
    """OpenCode puts the session id in different nested spots per event type."""
    if not isinstance(props, dict):
        return None
    if props.get('sessionID'):
        return props['sessionID']
    for k in ('part', 'info'):
        v = props.get(k)
        if isinstance(v, dict) and v.get('sessionID'):
            return v['sessionID']
    return None


def _auto_approve_if_bypass(sid, evt, parent_oc_sid, state, directory):
    """bypass 会话的权限询问自动放行（bypass spec 2026-10-31 §1/§2.3）。

    事件时查库读 permission_mode（询问稀有，一次索引查可忽略；保证中途
    翻转对后续询问即时生效，无缓存失同步）。归属与 reply_permission._owned
    同款：父会话自己的询问 + 本会话委派的子代理（state['subtasks'] 已注册
    的 child oc id）的询问都按父会话模式处理。best-effort：任何异常只落
    日志、绝不阻断持久化主循环——失败最坏结果是回落手动权限卡（fail-open），
    不会卡死回合。
    """
    try:
        if not isinstance(evt, dict) or evt.get('event') != 'permission.asked':
            return
        props = (evt.get('data') or {}).get('properties') or {}
        req_id = props.get('id')
        if not req_id:
            return
        evt_sid = event_session_id(props) or props.get('sessionID') or ''
        if evt_sid != parent_oc_sid and evt_sid not in (state.get('subtasks') or {}):
            return
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT permission_mode FROM ai_chat_sessions WHERE id=%s",
                        (sid,))
            row = cur.fetchone()
        if not row or row[0] != 'bypass':
            return
        # OC2 适配：v2 栈的应答端点是会话作用域，须传归属 OC 会话 id
        # （evt_sid 即事件归属会话——父会话或已注册子代理）。
        from utils.runtime import registry as _oc_registry
        _client = _oc_registry.client_for_session(sid)
        if _oc_registry.session_runtime_kind(sid) == 'v2':
            _client.reply_permission(req_id, 'once', directory=directory,
                                     oc_session_id=evt_sid)
        else:
            _client.reply_permission(req_id, 'once', directory=directory)
        logger.info('permission auto-approved (bypass) session=%s request=%s type=%s',
                    sid, req_id, props.get('permission') or 'unknown')
    except Exception as e:
        logger.warning('permission auto-approve skipped session=%s: %s', sid, e)


def new_state():
    """Fresh per-turn accumulator. `subtasks` maps a child OpenCode sessionID
    to its own nested accumulator (see `_new_subtask_scope`), discovered
    recursively during this turn — see the subagent-trace-visibility design
    for why this is safe to scope per-turn: delegating to a subagent is a
    *blocking* tool call from the parent's perspective, so the parent's own
    session.idle cannot fire before every subtask under it has already
    idled/failed. `_tool_sessions_by_msg` maps messageID -> child sessionID
    from tool:'task' parts (the real child session ID). `_pending_subtasks_by_msg`
    maps messageID -> subtask part metadata, waiting for the tool:'task' part
    to arrive (or vice versa)."""
    return {'assistant_msg_ids': set(), 'parts_by_id': {}, 'part_order': [],
            'turn_msg_id': None, 'meta_by_msg': {}, 'subtasks': {},
            '_tool_sessions_by_msg': {}, '_pending_subtasks_by_msg': {}}


def _new_subtask_scope(parent_id, depth, agent, description, prompt=None):
    return {'assistant_msg_ids': set(), 'parts_by_id': {}, 'part_order': [],
            'parent_id': parent_id, 'depth': depth, 'agent': agent,
            'description': description, 'status': 'running', 'error': None,
            'prompt': prompt,
            '_tool_sessions_by_msg': {}, '_pending_subtasks_by_msg': {}}


def _gen_ms_from_windows(wins) -> int:
    """part 生成窗口之和（epoch ms 的 start/end 对）；坏值跳过。"""
    total = 0
    for s, e in (wins or {}).values():
        try:
            total += max(0, int(e) - int(s))
        except (TypeError, ValueError):
            continue
    return total


def _attach_generation_ms(scope, msg_id, meta):
    """把该消息已累积的文本/推理 part 生成窗口写进 meta（token 速度分母）。"""
    wins = (scope.get('_gen_windows_by_msg') or {}).get(msg_id)
    gen = _gen_ms_from_windows(wins)
    if gen > 0:
        meta['generationMs'] = gen
    return meta


MAX_SUBTASK_DEPTH = 5


def apply_event(state, evt, opencode_session_id):
    """Consume one subscribe_events() item ({'event','data'}). Accumulate
    assistant text/tool parts into `state`. Returns 'idle' on session.idle,
    'changed' when an assistant text/tool part was (re)captured, 'subtask'
    when a subtask-scoped event was processed (see `state['subtasks']` for
    which one / what changed — this file's caller inspects the dict, the
    return value only signals "go look"), else None. Events for genuinely
    unrelated sessions are ignored — unchanged from before subtask support."""
    etype = evt.get('event', '')
    props = (evt.get('data') or {}).get('properties') or {}
    ev_sid = event_session_id(props)

    scope, is_subtask = _resolve_scope(state, ev_sid, opencode_session_id)
    scope_sid = ev_sid if is_subtask else opencode_session_id
    if scope is None and etype == 'message.part.updated':
        # For a `subtask`-typed part, `part.sessionID` (which is what
        # event_session_id() reads off `props.part.sessionID` above) is the
        # PartBase standard "owning session" field — equal to the parent/root
        # session, NOT the delegate target. The real child session ID lives
        # in the sibling tool:'task' part's state.metadata.sessionId. This
        # makes `ev_sid` unusable for scope resolution on exactly the event
        # that's supposed to *discover* the subtask. Fall back to resolving
        # by which known scope's own message this part belongs to.
        mid = (props.get('part') or {}).get('messageID')
        scope_sid, scope, is_subtask = _scope_owning_message(state, mid, opencode_session_id)
    if scope is None:
        return None

    if etype == 'message.updated':
        info = props.get('info') or {}
        if info.get('role') == 'assistant' and info.get('id'):
            scope['assistant_msg_ids'].add(info['id'])
            if not is_subtask and state['turn_msg_id'] is None:
                state['turn_msg_id'] = info['id']
            m = meta_from_info(info)
            if m:
                # 先到的 part 窗口可能已累积；message.updated 常晚于 part 事件，
                # 不能覆盖掉 generationMs（token 速度的真实分母）。
                _attach_generation_ms(scope, info['id'], m)
                scope['meta_by_msg'] = scope.get('meta_by_msg') or {}
                scope['meta_by_msg'][info['id']] = m
            if info.get('error'):
                # 出错的 assistant 消息（provider 超时/鉴权失败等）。顶层原先
                # 只有 subtask 分支记录 error —— 顶层出错时本轮既不持久化也
                # 不结束，用户界面上就只是"思考中"消失，什么都没有。现在顶层
                # 也记进 scope['error']，由 _flatten_scope 落成 error part。
                from utils.opencode_parts import format_opencode_error
                scope['error'] = format_opencode_error(info['error'])
                if is_subtask:
                    scope['status'] = 'failed'
                    return 'subtask'
    elif etype == 'message.part.updated':
        part = props.get('part') or {}
        pid = part.get('id')
        if pid and part.get('messageID') in scope['assistant_msg_ids']:
            ptype = part.get('type')
            if ptype in ('text', 'tool', 'reasoning'):
                if ptype in ('text', 'reasoning'):
                    # 生成窗口（token 速度分母）：同一 part 的事件会多次到达并
                    # 不断推后 time.end——按 part id 覆盖保存最后一次窗口，
                    # 聚合时逐 part 求和，工具执行间隙不计入。
                    tm = part.get('time') or {}
                    s, e = tm.get('start'), tm.get('end')
                    if s is not None and e is not None:
                        try:
                            wins = scope.setdefault('_gen_windows_by_msg', {})
                            mmid = part.get('messageID')
                            wins.setdefault(mmid, {})[pid] = (int(s), int(e))
                            mm = (scope.get('meta_by_msg') or {}).get(mmid)
                            if mm is not None:
                                _attach_generation_ms(scope, mmid, mm)
                        except (TypeError, ValueError):
                            pass
                # tool:'task' parts carry the real child session ID in
                # state.metadata.sessionId — extract and store for cross-
                # referencing with subtask parts (which arrive in the same
                # message but as a separate part). Natural-language
                # delegation produces ONLY this tool part (no subtask part),
                # so discovery must also happen from here.
                if ptype == 'tool' and part.get('tool') == 'task':
                    st = part.get('state') or {}
                    child_sid = (st.get('metadata') or {}).get('sessionId')
                    msg_id = part.get('messageID')
                    if child_sid and msg_id:
                        scope['_tool_sessions_by_msg'][msg_id] = child_sid
                        pending = scope.get('_pending_subtasks_by_msg', {}).pop(msg_id, None)
                        if pending:
                            _discover_subtask(state, scope, scope_sid, is_subtask,
                                                pending, child_sid)
                        else:
                            inp = st.get('input') or {}
                            _discover_subtask(
                                state, scope, scope_sid, is_subtask,
                                {'id': pid, 'agent': inp.get('subagent_type'),
                                 'description': inp.get('description')},
                                child_sid, prompt=inp.get('prompt'))
                from utils.opencode_parts import map_part
                mapped = map_part(part)
                if pid not in scope['parts_by_id']:
                    scope['part_order'].append(pid)
                scope['parts_by_id'][pid] = mapped
                return 'subtask' if is_subtask else 'changed'
            if ptype == 'subtask':
                # 占位存**原始 part**，不是已经映射好的 dict——状态在 flatten
                # 时（_flatten_scope）才现查现填，这样子代理跑完之后，父级
                # 下次 flatten 自然会拿到最新状态，不需要反向去更新这一条。
                if pid not in scope['parts_by_id']:
                    scope['part_order'].append(pid)
                scope['parts_by_id'][pid] = {'_subtask_part': part}
                msg_id = part.get('messageID')
                child_sid = scope['_tool_sessions_by_msg'].get(msg_id)
                if child_sid:
                    _discover_subtask(state, scope, scope_sid, is_subtask, part, child_sid)
                else:
                    # tool:'task' part hasn't arrived yet — store as pending.
                    scope['_pending_subtasks_by_msg'][msg_id] = part
                return 'subtask'
    elif etype == 'session.idle':
        if is_subtask:
            if scope['status'] == 'running':
                scope['status'] = 'completed'
            return 'subtask'
        return 'idle'
    elif etype == 'session.error':
        # OpenCode 的回合级错误（properties: {sessionID?, error}，error 与
        # AssistantMessage.error 同构，verified: opencode 1.2.26 二进制内的
        # zod 定义）。之前这个事件类型没有任何分支接住 —— 出错后 session.idle
        # 不一定再来，监听线程就干等到读超时，本轮内容一个字都不落库。
        err = props.get('error')
        if not err:
            return None
        from utils.opencode_parts import format_opencode_error
        scope['error'] = format_opencode_error(err)
        if is_subtask:
            scope['status'] = 'failed'
            return 'subtask'
        return 'error'
    return None


def _resolve_scope(state, ev_sid, opencode_session_id):
    """Which accumulator does this event belong to: the top-level `state`
    itself, a known subtask's nested scope, or neither (unrelated session,
    ignored — matches the pre-subtask behavior exactly)."""
    if not ev_sid or ev_sid == opencode_session_id:
        return state, False
    sub = state['subtasks'].get(ev_sid)
    if sub is not None:
        return sub, True
    return None, False


def _scope_owning_message(state, message_id, opencode_session_id):
    """Fallback scope resolution for message.part.updated events whose part's
    own `sessionID` can't be trusted (subtask-typed parts overload it — see
    apply_event's caller comment). Finds the scope by which known
    accumulator (top-level, or a tracked subtask) already has `message_id`
    in its own `assistant_msg_ids`, and also returns that scope's own
    identifying sessionID (needed by `_discover_subtask`'s `parent_id`
    bookkeeping when the owning scope is itself a subtask)."""
    if not message_id:
        return None, None, False
    if message_id in state['assistant_msg_ids']:
        return opencode_session_id, state, False
    for sid, sub in state.get('subtasks', {}).items():
        if message_id in sub['assistant_msg_ids']:
            return sid, sub, True
    return None, None, False


def _discover_subtask(state, current_scope, current_sid, current_is_subtask, part,
                      child_session_id, prompt=None):
    """A delegation was seen inside `current_scope`'s own messages — register
    its child sessionID for tracking, unless we're already at the depth cap.
    `child_session_id` is the real child session ID extracted from the
    tool:'task' part's state.metadata.sessionId (NOT from
    SubtaskPart.sessionID, which is the parent/owning session). `part` may be
    a real subtask part or a synthetic {'id','agent','description'} derived
    from a bare tool:'task' part (natural-language delegation). `prompt` is
    the delegated task prompt (from the tool input), persisted as the child's
    own user message."""
    sid = child_session_id
    if not sid:
        return
    parent_depth = current_scope['depth'] if current_is_subtask else 0
    if parent_depth + 1 > MAX_SUBTASK_DEPTH:
        return
    # Record the part-id -> child session mapping BEFORE the "already known"
    # guard: when a tool:'task' part discovers the child first and a sibling
    # subtask part arrives later, that subtask part still needs its own id
    # mapped so its placeholder points at the right child.
    if part.get('id'):
        state.setdefault('_subtask_part_id_map', {})[part.get('id')] = sid
    if sid in state['subtasks']:
        sub = state['subtasks'][sid]
        if prompt and not sub.get('prompt'):
            sub['prompt'] = prompt
        if part.get('agent') and not sub.get('agent'):
            sub['agent'] = part['agent']
        if part.get('description') and not sub.get('description'):
            sub['description'] = part['description']
        return
    parent_id = current_sid if current_is_subtask else None
    state['subtasks'][sid] = _new_subtask_scope(
        parent_id, parent_depth + 1, part.get('agent'), part.get('description'),
        prompt=prompt)


def _status_snapshot(state):
    """{子代理 sessionID: 当前状态}，供 flatten 时给 subtask_use 占位填最新值。"""
    return {sid: sub['status'] for sid, sub in state.get('subtasks', {}).items()}


def _flatten_scope(scope, subtask_status, subtask_id_map=None):
    """把一个累加器（顶层 state 本身，或某个子代理的嵌套 scope）的
    part_order/parts_by_id 展开成持久化内容。text 分支保留既有的"空文本
    过滤"（build_content 原有行为，见 Task 2 的行为不变约束）；subtask 分支
    每次都用当前的 `subtask_status` 重新调 map_part，状态不会定型不变。
    `subtask_id_map` 把 subtask part 的 id 映射到正确的子会话 sessionID。"""
    from utils.opencode_parts import map_part
    # /command 路径同一消息里会同时有 subtask part 和 tool:'task' part，都指向
    # 同一个子会话。先收集 subtask part 的占位（agent/description 更准确），
    # tool part 派生的占位在去重时让位——但仍出现在 tool part 自己的位置上。
    subtask_by_child = {}
    for pid in scope['part_order']:
        p = scope['parts_by_id'].get(pid)
        if p and '_subtask_part' in p:
            mapped = map_part(p['_subtask_part'], subtask_status=subtask_status,
                              subtask_id_map=subtask_id_map)
            if mapped:
                subtask_by_child[mapped['subtaskId']] = mapped
    content = []
    seen_subtask_ids = set()
    for pid in scope['part_order']:
        p = scope['parts_by_id'].get(pid)
        if not p:
            continue
        if '_subtask_part' in p:
            mapped = map_part(p['_subtask_part'], subtask_status=subtask_status,
                              subtask_id_map=subtask_id_map)
            if mapped and mapped['subtaskId'] not in seen_subtask_ids:
                seen_subtask_ids.add(mapped['subtaskId'])
                content.append(mapped)
            continue
        if p['type'] == 'text':
            if (p.get('text') or '').strip():
                content.append({'type': 'text', 'text': p['text']})
        elif p['type'] == 'reasoning':
            # OpenCode 有时把一段连续的推理过程拆成很多个短小的 reasoning
            # part（各有自己的 id，每个只有一两个 token），而不是复用同一个
            # id 增量续写——直接一个 part 一个 content 条目，会在前端渲成一
            # 长串「思考完成」气泡。这里把**相邻**的 reasoning part 直接拼进
            # 上一条（不留分隔符，它们本就是同一段话被截断的碎片），只有中间
            # 被别的 part 类型（文本/工具调用）隔开时才算另一段真正独立的思考。
            if (p.get('text') or '').strip():
                if content and content[-1]['type'] == 'reasoning':
                    content[-1]['text'] += p['text']
                else:
                    content.append({'type': 'reasoning', 'text': p['text']})
        elif p['type'] == 'tool_use':
            content.append(p)
        elif p['type'] == 'subtask_use':
            mapped = subtask_by_child.get(p['subtaskId'], p)
            if mapped['subtaskId'] not in seen_subtask_ids:
                seen_subtask_ids.add(mapped['subtaskId'])
                # 'time' 是给账本还原「开子代理」精确时长的旁路键
                # （map_part 透传、extract_from_part_map 消费）——剥掉，
                # 持久化内容与气泡形状保持原样。
                content.append({k: v for k, v in mapped.items() if k != 'time'})
    if scope.get('error'):
        # 出错的回合也要留痕：没有它，半截输出（或空输出）就是这条消息的
        # 全部历史，用户无法分辨"完成了"还是"挂了"。
        content.append({'type': 'error', 'text': scope['error']})
    return content


def build_content(state):
    """Build the persisted assistant content (arrival order). Delegates to
    _flatten_scope so the top-level's own subtask_use stubs (if any) get the
    same "status re-derived fresh at flatten time" treatment as everything
    else — see _flatten_scope's docstring."""
    return _flatten_scope(state, _status_snapshot(state),
                          subtask_id_map=state.get('_subtask_part_id_map'))


def persist_turn(session_id, state):
    """Idempotent upsert of the accumulated assistant message. No-op if the
    content is empty. Keyed on the turn's OpenCode message id so the browser
    SSE proxy and the background listener converge on the same row (no dupes)."""
    content = build_content(state)
    if not content:
        return
    row_id = state.get('turn_msg_id') or ('msg_' + secrets.token_hex(6))
    # with_anchor：落库 meta 带 startedAt（消息自身起始）——性能分解的轮次
    # 窗口以它为起点；本行 created_at 只是落库时刻（批路径在回合结束后）。
    meta = public_meta(aggregate_metas(list(state.get('meta_by_msg', {}).values())),
                       with_anchor=True)
    meta_json = dumps_jsonb(meta) if meta else None
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "INSERT INTO ai_chat_messages (id, session_id, role, content, meta) "
                "VALUES (%s, %s, 'assistant', %s, %s) "
                "ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content, "
                "  meta = COALESCE(EXCLUDED.meta, ai_chat_messages.meta)",
                (row_id, session_id, dumps_jsonb(content), meta_json),
            )
    except Exception as e:
        # Don't break the listener/stream on a DB hiccup — but no longer silent.
        logger.warning('persist_turn DB error session=%s row=%s: %s', session_id, row_id, e)


def persist_subtasks(root_session_id, state):
    """把 state['subtasks'] 里每一个已知子代理的当前内容落库：
    ai_chat_subtasks 一行（首次插入，之后只更新 status/error/completed_at），
    ai_chat_subtask_messages 一行持续更新的 assistant 消息（跟 persist_turn
    对顶层的处理方式一致——单行按 id 幂等 upsert，不是每次都插新行）。
    子代理自己的 content 里如果又有更深一层的占位，同样交给 _flatten_scope
    用当前状态现查现填。Best-effort；不抛异常，不打断调用方的事件循环。"""
    snapshot = _status_snapshot(state)
    subtask_id_map = state.get('_subtask_part_id_map')
    for sid, sub in state.get('subtasks', {}).items():
        try:
            content = _flatten_scope(sub, snapshot, subtask_id_map=subtask_id_map)
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute(
                    "INSERT INTO ai_chat_subtasks "
                    "  (id, root_session_id, parent_subtask_id, agent, description, status, "
                    "   error_message, completed_at) "
                    "VALUES (%s, %s, %s, %s, %s, %s, %s, "
                    "        CASE WHEN %s IN ('completed','failed') THEN now() ELSE NULL END) "
                    "ON CONFLICT (id) DO UPDATE SET "
                    "  status = EXCLUDED.status, error_message = EXCLUDED.error_message, "
                    "  completed_at = COALESCE(ai_chat_subtasks.completed_at, EXCLUDED.completed_at)",
                    (sid, root_session_id, sub['parent_id'], sub['agent'],
                     sub['description'], sub['status'], sub.get('error'), sub['status']),
                )
                if sub.get('prompt'):
                    cur.execute(
                        "INSERT INTO ai_chat_subtask_messages (id, subtask_id, role, content) "
                        "VALUES (%s, %s, 'user', %s) "
                        "ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content",
                        (f'{sid}:u', sid,
                         dumps_jsonb([{'type': 'text', 'text': sub['prompt']}])),
                    )
                if content:
                    # 轮次 meta 与根会话同源（2026-10-12）：子代理推理耗时是
                    # 性能分析「子代理内部推理段」的数据前提。子代理 scope 的
                    # meta_by_msg 在 apply_event 里与顶层同方式累积（:112）。
                    # with_anchor：startedAt=子代理消息自身起始——嵌套分解的
                    # 窗口起点不能用本行 created_at（其为首次落库时刻）。
                    meta = public_meta(aggregate_metas(
                        list((sub.get('meta_by_msg') or {}).values())),
                        with_anchor=True)
                    cur.execute(
                        "INSERT INTO ai_chat_subtask_messages (id, subtask_id, role, content, meta) "
                        "VALUES (%s, %s, 'assistant', %s, %s) "
                        "ON CONFLICT (id) DO UPDATE SET content = EXCLUDED.content, "
                        "  meta = COALESCE(EXCLUDED.meta, ai_chat_subtask_messages.meta)",
                        (f'{sid}:a', sid, dumps_jsonb(content),
                         dumps_jsonb(meta) if meta else None),
                    )
                conn.commit()
        except Exception as e:
            logger.warning('persist_subtasks DB error root=%s subtask=%s: %s',
                           root_session_id, sid, e)


def _synth_message_event(info):
    return {'event': 'message.updated', 'data': {'properties': {'info': info}}}


def _synth_part_event(part):
    return {'event': 'message.part.updated', 'data': {'properties': {'part': part}}}


def _replay_rest_messages(state, msgs, opencode_session_id, min_created_ms=0):
    """Re-synthesize SSE events for REST assistant messages/parts the live
    stream missed, feeding them through apply_event so accumulation, subtask
    discovery and scope routing stay identical. Returns True if anything new
    was captured."""
    changed = False
    for m in msgs:
        info = m.get('info') or {}
        if info.get('role') != 'assistant':
            continue
        created = ((info.get('time') or {}).get('created')) or 0
        if created and created < min_created_ms:
            continue
        ev_sid = event_session_id({'info': info})
        scope, _ = _resolve_scope(state, ev_sid, opencode_session_id)
        if scope is None:
            continue
        if info.get('id') and info.get('id') not in scope['assistant_msg_ids']:
            if apply_event(state, _synth_message_event(info), opencode_session_id):
                changed = True
        for p in m.get('parts') or []:
            pid = p.get('id')
            if not pid or pid in scope['parts_by_id']:
                continue
            if apply_event(state, _synth_part_event(p), opencode_session_id):
                changed = True
    return changed


def _reorder_by_rest(scope, msgs):
    """回放只能按“到达”顺序追加 part_order——竞态下晚到的首条消息的
    part 会排在已流式捕获的后一条消息的 part 后面。REST 消息顺序是
    唯一可靠的真序，回放完按它重排一次。"""
    rest_pos = {}
    pos = 0
    for m in msgs:
        if (m.get('info') or {}).get('role') != 'assistant':
            continue
        for p in m.get('parts') or []:
            if p.get('id'):
                rest_pos[p['id']] = pos
                pos += 1
    if rest_pos:
        scope['part_order'].sort(key=lambda pid: rest_pos.get(pid, 1 << 30))


def backfill_from_rest(state, client, opencode_session_id, directory=''):
    """REST safety net for the turn-start SSE race: `ensure_listener` can only
    subscribe *after* the prompt was dispatched, so events for the turn's
    FIRST assistant message (message.updated + its reasoning/tool parts,
    including the tool:'task' part that discovers the subtask) are frequently
    emitted before the subscription exists and are lost. Called on
    session.idle: re-fetch the parent session's messages (only this turn's —
    assistant messages after the last user message) and replay whatever the
    accumulator is missing; then do the same for every discovered child
    session so subtask traces survive even if all of the child's SSE events
    were missed. Best-effort; never raises into the listener loop."""
    changed = False
    try:
        msgs = client.get_messages(opencode_session_id, directory=directory) or []
    except Exception as e:
        logger.warning('backfill fetch failed oc=%s: %s', opencode_session_id, e)
        return False
    turn_starts = [((m.get('info') or {}).get('time') or {}).get('created') or 0
                   for m in msgs
                   if (m.get('info') or {}).get('role') == 'user']
    min_created = max(turn_starts) if turn_starts else 0
    try:
        changed = _replay_rest_messages(state, msgs, opencode_session_id,
                                        min_created_ms=min_created) or changed
        _reorder_by_rest(state, msgs)
    except Exception as e:
        logger.warning('backfill replay failed oc=%s: %s', opencode_session_id, e)
    for child_sid in list(state.get('subtasks', {}).keys()):
        sub = state['subtasks'][child_sid]
        try:
            child_msgs = client.get_messages(child_sid, directory=directory) or []
        except Exception as e:
            logger.warning('backfill fetch failed child=%s: %s', child_sid, e)
            continue
        try:
            changed = _replay_rest_messages(state, child_msgs,
                                            opencode_session_id) or changed
            _reorder_by_rest(sub, child_msgs)
        except Exception as e:
            logger.warning('backfill replay failed child=%s: %s', child_sid, e)
        if sub['status'] == 'running' and any(
                (m.get('info') or {}).get('role') == 'assistant'
                and (((m.get('info') or {}).get('time') or {}).get('completed'))
                for m in child_msgs):
            sub['status'] = 'completed'
            changed = True
    return changed


def _record_workspace_files(sid, directory):
    """回合收尾把会话工作区的新增/修改文件记进独立表 ai_chat_session_files。
    `directory` 就是工作区路径（ensure_listener 传进来的 sess workspace_path）；
    为空（无工作区）时跳过。Best-effort，不抛异常。"""
    if not directory:
        return
    try:
        from utils.workspace_changes import git_changes, record_session_files
        changes, _truncated, ok = git_changes(directory)
        if ok:
            record_session_files(sid, changes)
    except Exception as e:
        logger.warning('record workspace files failed session=%s: %s', sid, e)


def _maybe_notify_turn_done(sid, turn_start):
    """F9 长任务完成通知：后台监听线程在回合 idle 时调用（即使没有浏览器连接
    也会触发）。仅当回合耗时达到阈值，且为交互型会话（非批任务子会话、非后台
    「轨迹分析」作业）时，给会话所有者写一条站内通知；通知失败不影响主流程。

    通知的 source_collection/source_record_id 指向聊天页：铃铛点击即跳转到
    /ai-chat?session=<sid>。"""
    try:
        if AI_CHAT_NOTIFY_MIN_SECONDS <= 0:
            return
        duration = time.monotonic() - turn_start
        if duration < AI_CHAT_NOTIFY_MIN_SECONDS:
            return
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                'SELECT user_id, title, batch_id FROM ai_chat_sessions WHERE id = %s',
                (sid,),
            )
            row = cur.fetchone()
        if not row:
            return
        user_id, title, batch_id = row[0], row[1], row[2]
        if not user_id or batch_id:
            return                      # 无主会话或批任务子会话
        if title and title.startswith('轨迹分析:'):
            return                      # 后台轨迹分析为系统内部作业，另有界面流转
        secs = int(duration)
        dur_text = f'{secs // 60} 分 {secs % 60} 秒' if secs >= 60 else f'{secs} 秒'
        create_notification(
            user_id,
            'aiChatTurnDone',
            f'AI 助手已完成：{title or "新会话"}',
            f'本轮耗时 {dur_text}，点击查看对话。',
            source_collection='ai-chat',
            source_record_id=sid,
        )
    except Exception as e:
        logger.debug('turn-done notification failed session=%s: %s', sid, e)


def _run_listener(sid, opencode_session_id, event_source, directory='',
                  known_subtasks=None, owner_thread=None):
    """Consume events, persisting the assistant message on session.idle and
    incrementally (time-debounced) while the turn streams, so switching sessions
    mid-stream recovers the partial answer. Returns after the turn's idle (or
    when the source is exhausted/raises).

    One listener per turn, not per session: on idle we persist and RETURN,
    releasing the OpenCode /event subscription instead of holding it open for up
    to 30 min waiting for the next turn. OpenCode adds an internal event listener
    per open /event connection (Node EventEmitter, default cap 10); a long-lived
    listener per idle session piled these up until OpenCode hit "max listeners
    exceeded" and dropped events. The next turn re-creates a fresh listener via
    ensure_listener(). The pre-idle read timeout (INACTIVITY_TIMEOUT) still
    tolerates long silent tool calls *within* a turn. `event_source` is
    injectable for tests.

    `known_subtasks` is an optional list of (childSessionID, status) pairs to
    pre-register into state['subtasks'] before consuming events — used by the
    subtask-compact route: a fresh listener has never "discovered" the reused
    child session (no fresh tool:'task' part will arrive during a compaction
    turn), so without pre-registration the child's compaction-turn events would
    be routed to no scope and silently dropped. Status is seeded from the DB so
    persist_subtasks doesn't rewrite a failed subtask as completed (the idle
    handler only flips 'running')."""
    state = new_state()
    for child_sid, child_status in (known_subtasks or []):
        # depth=1: the pre-registered scope only receives the child's own events
        # for persistence; a delegation discovered *inside* it would register at
        # depth 2 (max-subtask-depth check for exotic nesting is slightly lax
        # here, accepted — normal usage never reaches the cap).
        scope = _new_subtask_scope(None, 1, None, None)
        scope['status'] = child_status or 'completed'
        state['subtasks'][child_sid] = scope
    last_persist = time.monotonic()
    turn_start = time.monotonic()  # F9: 回合起始时刻，用于长任务完成通知阈值
    # Execution audit (Spec §9.2): capture immutable event summaries for the
    # session's running attempt. The attempt id is looked up lazily once —
    # audit writes are best-effort and must never break persistence.
    _audit_attempt = None
    _audit_checked = False

    def _audit_capture(evt):
        nonlocal _audit_attempt, _audit_checked
        try:
            if not _audit_checked:
                _audit_checked = True
                from utils import execution_audit as _ea
                rows = _ea.get_attempts(sid, limit=1)
                _audit_attempt = rows[0]['id'] if rows and rows[0].get(
                    'status') in ('running', 'accepted', 'recovering') else None
            if not _audit_attempt:
                return
            from utils import execution_audit as _ea
            props = ((evt.get('data') or {}).get('properties')) \
                if isinstance(evt, dict) else {}
            info = (props or {}).get('info') or {}
            part = (props or {}).get('part') or {}
            if part and part.get('type') == 'tool':
                st = part.get('state') or {}
                _ea.record_event(
                    _audit_attempt, 'tool.state', session_id=sid,
                    parent_session_id=opencode_session_id,
                    message_id=part.get('messageID'), part_id=part.get('id'),
                    status=st.get('status'),
                    payload={'tool': part.get('tool'), 'title': st.get('title')})
            elif info and info.get('role') == 'assistant' and info.get('id'):
                _ea.record_event(
                    _audit_attempt, 'message.updated', session_id=sid,
                    message_id=info.get('id'))
        except Exception:
            pass  # audit must never break persistence

    def _persist_owned():
        # 所有权检查（15 号回修）：stop_listener 摘除注册表后，仍在途的
        # 过期监听线程不得再持久化——否则 clear/delete 删掉的消息会被
        # 删前已入队的最后一个事件复活（e2e ai-session-core clear 实测）。
        # 直连调用（测试）无 owner_thread，不启用该检查。
        if owner_thread is not None:
            with _lock:
                if _listeners.get(sid) is not owner_thread:
                    logger.info('stale persist listener skipped session=%s', sid)
                    return
        persist_turn(sid, state)
        persist_subtasks(sid, state)

    for evt in event_source:
        sig = apply_event(state, evt, opencode_session_id)
        _audit_capture(evt)
        _auto_approve_if_bypass(sid, evt, opencode_session_id, state, directory)
        if sig == 'subtask':
            # 子代理相关信号可能只改了它自己的内容/状态，也可能是顶层第一次
            # 发现委托——两种情况都要把顶层重新 flatten 一遍：占位气泡的
            # status 现查现填（_flatten_scope），子代理状态变了但顶层没有
            # "新事件"时，只有重新持久化顶层才会带出刷新后的状态。
            _persist_owned()
            continue
        if sig in ('idle', 'error'):
            # error = session.error（回合失败）。idle 之后不一定还有事件，error
            # 之后 OpenCode 也可能不再发 idle —— 两条终止信号都走同一段收尾：
            # REST 回填、持久化（含 error part）、释放订阅。幂等（按消息 id
            # upsert），即使两个信号都到也只会写同一行。
            try:
                from utils.runtime import registry as _oc_registry
                backfill_from_rest(state, _oc_registry.client_for_session(sid),
                                   opencode_session_id, directory=directory)
            except Exception as e:
                logger.warning('backfill failed session=%s: %s', sid, e)
            _persist_owned()
            _record_workspace_files(sid, directory)
            # 动作账本与到位门禁（设计 M2）：回合收敛即落账并核对该会话期望。
            # best-effort 不阻断收尾；不过门只记期望行与日志（交互不阻断回合）。
            try:
                from utils import agent_ledger as _al
                _al.finalize_interactive_turn(sid, opencode_session_id, state,
                                              get_db=get_db)
            except Exception as _e:
                logger.warning('agent ledger finalize failed session=%s: %s',
                               sid, _e)
            logger.debug('persist listener %s->persisted+exit session=%s parts=%d',
                         sig, sid, len(state.get('part_order', [])))
            if sig == 'idle':
                try:
                    from utils.memory_registry import extract_from_turn
                    extract_from_turn(sid, state)
                except Exception as e:
                    logger.warning('memory extract_from_turn failed session=%s: %s', sid, e)
                # F9 长任务完成通知：达到阈值的交互回合，给会话所有者发站内通知。
                _maybe_notify_turn_done(sid, turn_start)
            # Execution audit: the turn converged — close its attempt.
            try:
                from utils import execution_audit as _ea
                if _audit_attempt:
                    # SkillOpt P2：启发式 Skill 调用采集（runtime confirmed 行优先）
                    from utils import skillopt as _sk
                    from utils.execution_audit import get_manifests as _gm
                    _sk.collect_skill_invocations(
                        _audit_attempt, sid, _gm(_audit_attempt),
                        state.get('messages') or [])
                    # SkillOpt 拟合收敛钩子：回合收口即按会话算拟合
                    # （best-effort，无 attempt/异常都不影响主流程）。
                    from utils import skill_fit as _sfit
                    _sfit.compute_for_session(sid)
                    if sig == 'idle':
                        # 采集后立即收口：插件的 session.idle 上报与本地收敛是
                        # 并发路径，不能依赖它先到（否则本轮 heuristic 行留在
                        # outcome NULL，要等下一轮才闭合）。
                        _sk.mark_session_idle(sid)
                    _ea.record_event(
                        _audit_attempt, 'session.idle' if sig == 'idle'
                        else 'session.error', session_id=sid,
                        parent_session_id=opencode_session_id,
                        status='completed' if sig == 'idle' else 'error')
                _ea.finish_latest_running(
                    sid, 'completed' if sig == 'idle' else 'failed',
                    error_code='TURN_ERROR' if sig == 'error' else None)
            except Exception:
                pass
            return
        elif sig == 'changed' and state['turn_msg_id']:
            now = time.monotonic()
            if now - last_persist >= INCREMENTAL_PERSIST_INTERVAL:
                _persist_owned()
                last_persist = now


def _listener_thread(sid, opencode_session_id, directory, known_subtasks=None):
    """Thread target: subscribe to OpenCode events for this session's workspace
    and run the persist loop. Exits on inactivity read-timeout or any error;
    removes itself from the registry so a later turn can start a fresh one.

    事件源统一走 opencode_event_hub：与浏览器聊天 SSE、客服 SSE 共享同一
    工作区的一条 OpenCode /event 订阅；本线程结束（回合 idle/error 或异常）
    时 close 自己的订阅，最后一个订阅者离开会立即取消上游 HTTP 流。"""
    hub_sub = None
    try:
        logger.info('persist listener start session=%s oc=%s', sid, opencode_session_id)
        # OC2 适配：按会话绑定栈订阅（registry fail-closed v1——存量会话
        # 拿到的仍是 V1 client，行为逐字节等价；v2 会话拿到 client_v2，
        # 其 subscribe_events 内部经事件桥吐 V1 形态帧）。
        from utils import opencode_event_hub
        from utils.runtime import registry as _oc_registry
        client = _oc_registry.client_for_session(sid)
        hub_sub = opencode_event_hub.subscribe(client, directory)
        _run_listener(sid, opencode_session_id, hub_sub, directory=directory,
                      known_subtasks=known_subtasks,
                      owner_thread=threading.current_thread())
        logger.info('persist listener stream ended session=%s', sid)
    except Exception:
        # Previously swallowed — the #1 reason a "stuck" session left no trace.
        logger.exception('persist listener crashed session=%s', sid)
    finally:
        if hub_sub is not None:
            hub_sub.close()
        with _lock:
            _listeners.pop(sid, None)


def ensure_listener(sid, opencode_session_id, directory, known_subtasks=None):
    """Start a background persistence listener for `sid` if none is running.
    Called when a turn begins, so persistence happens even with no browser
    connected. `known_subtasks` pre-registers reused child sessions (see
    _run_listener) — needed by the subtask-compact route, where the fresh
    listener would otherwise never discover the child being compacted.
    NOTE: if a listener is already alive it is reused as-is (its own discovery
    state wins); compacting a child it never saw during an active listener's
    lifetime is the one uncovered edge."""
    with _lock:
        existing = _listeners.get(sid)
        if existing and existing.is_alive():
            return
        t = threading.Thread(
            target=_listener_thread,
            args=(sid, opencode_session_id, directory, known_subtasks), daemon=True,
        )
        _listeners[sid] = t
        t.start()


def stop_listener(sid):
    """Drop a session's listener from the registry (on session delete). The
    daemon thread itself exits once its OpenCode stream ends/errors."""
    with _lock:
        _listeners.pop(sid, None)


def has_listener(sid):
    """True if a live background persistence listener owns this session. The SSE
    proxy uses this to AVOID persisting itself — otherwise a browser that opens a
    turn mid-stream captures a different turn_msg_id than the listener and writes
    a duplicate partial row (seen when opening a running batch child)."""
    with _lock:
        t = _listeners.get(sid)
        return bool(t and t.is_alive())


def live_listener_sids():
    """Ids of all sessions with a live persistence listener (i.e. a turn is in
    flight server-side). Feeds the bulk running-states endpoint: one in-memory
    snapshot instead of per-session has_listener() calls."""
    with _lock:
        return {sid for sid, t in _listeners.items() if t.is_alive()}

"""Tests for server/routes/ai_chat.py."""

import json
import sys
import os
import pytest
from unittest.mock import MagicMock, patch
from contextlib import contextmanager

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from auth import create_token

# app 导入必须在模块顶层完成（先于 setup fixture 内的任何 db.get_db 打补丁）：
# 若在 fixture 打完 mock 补丁后才首次 import app，启动迁移会在 MagicMock 游标
# 上跑 2026_09_28_message_search_text 的存量回填 while True 循环——rowcount 是
# 真值 MagicMock、`== 0` 永假 → 收集即死循环挂起（单跑本文件复现，见
# 2026-10-31 终审 followup）。顶层导入命中 conftest sessionstart 引导后的
# 真实 casemanage_test 库，boot 迁移对真库幂等跑一次，之后 fixture 复用
# sys.modules 缓存，不再触发启动逻辑。
from app import app  # noqa: E402


def _make_mock_db(mock_conn):
    @contextmanager
    def fake_get_db():
        yield mock_conn
    return fake_get_db


@pytest.fixture
def setup(mock_conn, mock_cursor, tmp_path):
    fake_db = _make_mock_db(mock_conn)
    fake_client = MagicMock()
    fake_client.create_session.return_value = "oc_sess_42"
    fake_client.register_mcp.return_value = None

    class _RuntimeStub:
        """get_runtime() 的测试替身：交互路径（create_session/send_message/
        sse_events）接线 runtime 门面后不再直构 OpenCodeClient，打桩点从
        routes.ai_chat.OpenCodeClient 相应迁到这里——get_client/subscribe_events
        全部委派 fake_client，既有断言（oc.send_prompt_async / oc.subscribe_events）
        保持有效。"""
        def __init__(self, c):
            self._c = c
        def get_client(self):
            return self._c
        def subscribe_events(self, directory='', read_timeout=None):
            return self._c.subscribe_events(directory=directory,
                                            read_timeout=read_timeout)
        def get_messages(self, opencode_session_id, directory=''):
            return self._c.get_messages(opencode_session_id, directory=directory)

    patches = [
        patch('db.get_db', fake_db),
        patch('db.pool', MagicMock()),
        patch('routes.ai_chat.get_db', fake_db),
        patch('utils.session_token.get_db', fake_db),
        patch('utils.chat_persist.get_db', fake_db),
        patch('routes.ai_chat.OpenCodeClient', return_value=fake_client),
        patch('routes.ai_chat.get_runtime',
              lambda: _RuntimeStub(fake_client)),
        # OC2 阶段二：客户端经 registry 按会话栈路由（fail-closed v1——mock db
        # 查询结果亦兜到 v1），打桩点从 routes.ai_chat 两缝迁到 registry；
        # 旧 patch 保留（导入名仍在，无害）。
        patch('utils.runtime.registry.client_for_session',
              lambda sid: fake_client),
        patch('utils.runtime.registry.client_for_oc_id',
              lambda oc_sid: fake_client),
        patch('utils.runtime.registry.client_for_default',
              lambda: fake_client),
        patch('utils.runtime.registry.runtime_for',
              lambda kind: _RuntimeStub(fake_client)),
        # 撤销/重做编排器（utils/ai_revert）持有独立的 get_db/get_runtime
        # 引用（模块顶层 from-import），必须单独打补丁才能与路由共用同一
        # 套 mock 连接与 fake_client
        patch('utils.ai_revert.get_db', fake_db),
        patch('utils.ai_revert.get_runtime',
              lambda: _RuntimeStub(fake_client)),
        patch('config.AI_WORKSPACE_ROOT', str(tmp_path)),
        patch('routes.ai_chat.AI_WORKSPACE_ROOT', str(tmp_path)),
    ]
    for p in patches:
        p.start()

    # Isolate the global persist-listener registry: a prior send test may leave
    # a listener registered for 'sess_x', which would make has_listener() True
    # and skip the SSE proxy's fallback persist under test here.
    from utils import chat_persist
    chat_persist._listeners.clear()

    app.config['TESTING'] = True
    dev = create_token({'id': 'user-1', 'username': 'dev', 'role': 'developer'})
    guest = create_token({'id': 'user-2', 'username': 'g', 'role': 'guest'})

    yield (
        app.test_client(), mock_cursor, fake_client,
        {'Authorization': f'Bearer {dev}'},
        {'Authorization': f'Bearer {guest}'},
        tmp_path,
    )

    for p in patches:
        p.stop()


def test_create_session_201_writes_config_and_binds_directory(setup):
    import json as _json
    from pathlib import Path
    client, cursor, oc, dev_h, _, ws_root = setup
    resp = client.post('/ai/chat/sessions', json={}, headers=dev_h)
    assert resp.status_code == 201
    body = resp.get_json()
    assert body['id'].startswith('sess_')
    assert body['title'] == '新会话'
    assert 'workspacePath' in body
    # OpenCode session created with directory bound to the workspace
    oc.create_session.assert_called_once()
    assert oc.create_session.call_args.kwargs.get('directory') == body['workspacePath']
    # MCP is wired via opencode.json (with the session token), not an API call
    assert not oc.register_mcp.called
    cfg = _json.loads((Path(body['workspacePath']) / 'opencode.json').read_text(encoding='utf-8'))
    assert 'token=' in cfg['mcp']['check-manage']['url']
    # If an explicit OPENCODE_MODEL is configured, it must show up in the
    # opencode.json; if it's empty (the default), the key is omitted so
    # OpenCode picks from the first connected provider.
    from config import OPENCODE_MODEL
    if OPENCODE_MODEL:
        assert cfg['model'] == OPENCODE_MODEL
    else:
        assert 'model' not in cfg


def test_create_session_guest_403(setup):
    client, *_, guest_h, _ = setup
    resp = client.post('/ai/chat/sessions', json={}, headers=guest_h)
    assert resp.status_code == 403


def test_create_session_pending_token_is_unique_per_row(setup):
    """session_token UNIQUE NOT NULL：插入占位值必须随会话唯一。

    回归：旧实现两处 INSERT 共用 '_pending_' 常量，并发新建会话（或新建与
    自动建会话撞车）第二刀直接 UniqueViolation 500。"""
    client, cursor, oc, dev_h, _, _ = setup
    for _ in range(2):
        assert client.post('/ai/chat/sessions', json={}, headers=dev_h).status_code == 201
    inserts = [c for c in cursor.execute.call_args_list
               if 'INSERT INTO ai_chat_sessions' in str(c.args[0])]
    assert len(inserts) == 2
    tokens = [c.args[1][4] for c in inserts]
    assert all(t != '_pending_' for t in tokens)
    assert len(set(tokens)) == 2


def test_send_message_persists_user_and_calls_opencode(setup):
    client, cursor, oc, dev_h, _, _ = setup
    # Make the session lookup succeed
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': 'hello agent'},
        headers=dev_h,
    )
    assert resp.status_code == 202
    # model is passed explicitly to the OpenCode call. The exact value depends
    # on body.model ∪ OPENCODE_MODEL config; both can be empty (then OpenCode
    # picks its own default). The important contract is that the `model`
    # kwarg is always present so OpenCode receives a deterministic value.
    args, kwargs = oc.send_prompt_async.call_args
    assert args[0] == 'oc_sess_42' and 'hello agent' in args[1]
    assert 'model' in kwargs
    # directory must be the session workspace so the agent's tools run there
    assert kwargs.get('directory') == '/tmp/ws'

    # An INSERT into ai_chat_messages must have happened
    inserts = [c.args[0] for c in cursor.execute.call_args_list]
    assert any("INSERT INTO ai_chat_messages" in s for s in inserts)


def test_send_message_other_users_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None  # not found for this user
    resp = client.post(
        '/ai/chat/sessions/sess_other/messages',
        json={'content': 'hi'},
        headers=dev_h,
    )
    assert resp.status_code == 404


def test_send_message_uses_body_model_when_provided(setup):
    """When the composer dropdown picks a non-default model, that model id
    must flow into the OpenCode call (and override OPENCODE_MODEL)."""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': 'hi', 'model': 'anthropic/claude-3.5-sonnet'},
        headers=dev_h,
    )
    assert resp.status_code == 202
    _, kwargs = oc.send_prompt_async.call_args
    assert kwargs.get('model') == 'anthropic/claude-3.5-sonnet'


def test_list_models_flattens_connected_providers(setup):
    """GET /ai/chat/models returns provider/model pairs for connected providers,
    with the configured default surfaced separately."""
    client, _, oc, dev_h, _, _ = setup
    oc.list_providers.return_value = {
        'all': [
            {'id': 'p1', 'name': 'Provider One',
             'models': {'m1': {'name': 'Model 1', 'limit': {'context': 200000}},
                        'm2': {'name': 'Model 2'}}},
            {'id': 'p2', 'name': 'Provider Two',
             'models': {'mX': {'name': 'X'}}},
            {'id': 'p3', 'name': 'Not Connected',
             'models': {'mZ': {'name': 'Z'}}},  # connected map excludes p3
        ],
        'default': {'p1': 'm1', 'p2': 'mX'},
        'connected': {'p1': True, 'p2': True, 'p3': False},
    }
    resp = client.get('/ai/chat/models', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    ids = [m['id'] for m in body['models']]
    assert 'p1/m1' in ids and 'p1/m2' in ids and 'p2/mX' in ids
    assert 'p3/mZ' not in ids  # not connected
    # labels carry the human-readable form
    p1m1 = next(m for m in body['models'] if m['id'] == 'p1/m1')
    assert p1m1['label'] == 'Provider One / Model 1'
    # context window limit is surfaced for the 上下文水位线; None when the
    # provider doesn't declare one
    assert p1m1['contextLimit'] == 200000
    p1m2 = next(m for m in body['models'] if m['id'] == 'p1/m2')
    assert p1m2['contextLimit'] is None


def test_list_models_surfaces_reasoning_variants(setup):
    """模型档位（/provider 的 variants）必须透传给前端：V1 是 {name: settings}
    映射，V2 是对象/字符串列表；统一成排序后的字符串数组。"""
    client, _, oc, dev_h, _, _ = setup
    oc.list_providers.return_value = {
        'all': [
            {'id': 'p1', 'name': 'Provider One', 'models': {
                'm1': {'name': 'Model 1', 'variants': {
                    'high': {'reasoningEffort': 'high'},
                    'low': {'reasoningEffort': 'low'},
                }},
                'm2': {'name': 'Model 2', 'variants': [{'id': 'max'}, 'minimal']},
                'm3': {'name': 'Model 3'},
            }},
        ],
        'default': {},
        'connected': {'p1': True},
    }
    resp = client.get('/ai/chat/models', headers=dev_h)
    assert resp.status_code == 200
    by_id = {m['id']: m for m in resp.get_json()['models']}
    assert by_id['p1/m1']['variants'] == ['high', 'low']
    assert by_id['p1/m2']['variants'] == ['max', 'minimal']
    assert by_id['p1/m3']['variants'] == []


def test_send_message_passes_body_variant_to_opencode(setup):
    """推理档位必须随消息透传到运行时（OC prompt_async 顶层 variant），
    并在响应里回显，供前端核对。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': 'hi', 'model': 'p1/m1', 'variant': 'high'},
        headers=dev_h,
    )
    assert resp.status_code == 202
    _, kwargs = oc.send_prompt_async.call_args
    assert kwargs.get('variant') == 'high'
    assert kwargs.get('model') == 'p1/m1'
    assert resp.get_json().get('variant') == 'high'


def test_send_message_rejects_malformed_variant(setup):
    """variant 只接受保守字符集，非法值在落库/派发前 400。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': 'hi', 'variant': 'high effort!'},
        headers=dev_h,
    )
    assert resp.status_code == 400
    assert resp.get_json()['code'] == 'VARIANT_INVALID'
    oc.send_prompt_async.assert_not_called()
    inserts = [c.args[0] for c in cursor.execute.call_args_list]
    assert not any('INSERT INTO ai_chat_messages' in s for s in inserts)


def test_get_messages_returns_history(setup):
    client, cursor, oc, dev_h, _, _ = setup
    # owner check：_load_session_for_user 现 SELECT 7 列（…, batch_id, orchestration_run_id）；
    # 第二次 fetchone 是 messages 端点新增的撤销态读取（无撤销态 → None）
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws', None, None),
        None,
    ]
    # history fetch：消息 SELECT 现 7 列（id, role, content, created_at, meta,
    # seq, f.rating——2026-10-30 第一档 Feature A 的 LEFT JOIN 反馈列），
    # 默认分支 ORDER BY seq DESC（最新在前）——mock 按该序返回，rating None
    cursor.fetchall.return_value = [
        ('msg_2', 'assistant', [{'type': 'text', 'text': 'hey'}],  None, None, 2, None),
        ('msg_1', 'user',      [{'type': 'text', 'text': 'hi'}],   None, None, 1, None),
    ]
    resp = client.get('/ai/chat/sessions/sess_x/messages', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body['messages']) == 2
    # 路由按 seq DESC 取数后 reverse 成时间序输出：user 在前
    assert body['messages'][0]['role'] == 'user'
    assert body['messages'][1]['role'] == 'assistant'


def test_loading_session_touches_last_active_and_extends_token(setup):
    """Every route that loads a session also bumps last_active_at and
    extends token_expires_at — keeps MCP token alive + powers the sidebar
    recency sort."""
    client, cursor, oc, dev_h, _, _ = setup
    # 第二次 fetchone 是 messages 端点新增的撤销态读取（无撤销态 → None）
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws'),
        None,
    ]
    cursor.fetchall.return_value = []
    client.get('/ai/chat/sessions/sess_x/messages', headers=dev_h)
    sqls = [c.args[0] for c in cursor.execute.call_args_list]
    assert any('UPDATE ai_chat_sessions' in s
               and 'last_active_at = NOW()' in s
               and 'token_expires_at = NOW()' in s for s in sqls), sqls


def test_unknown_session_does_not_touch(setup):
    """If _load_session_for_user finds no row, no UPDATE should fire."""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    client.get('/ai/chat/sessions/sess_nope/messages', headers=dev_h)
    sqls = [c.args[0] for c in cursor.execute.call_args_list]
    assert not any('UPDATE ai_chat_sessions' in s and 'token_expires_at' in s for s in sqls)


def test_sse_events_maps_real_opencode_vocabulary_and_persists_on_idle(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws', None)

    # Real OpenCode event shapes: data-only frames with {type, properties}.
    oc.subscribe_events.return_value = iter([
        {'event': 'message.updated', 'data': {'type': 'message.updated',
            'properties': {'info': {'id': 'm1', 'role': 'assistant', 'sessionID': 'oc_sess_42'}}}},
        {'event': 'message.part.updated', 'data': {'type': 'message.part.updated',
            'properties': {'part': {'id': 'p1', 'type': 'text', 'text': 'hi',
                                    'messageID': 'm1', 'sessionID': 'oc_sess_42'}}}},
        {'event': 'session.idle', 'data': {'type': 'session.idle',
            'properties': {'sessionID': 'oc_sess_42'}}},
    ])

    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    assert resp.status_code == 200
    assert resp.headers['Content-Type'].startswith('text/event-stream')
    body = b''.join(resp.response).decode('utf-8')
    assert 'event: message.part.updated' in body
    assert 'event: session.idle' in body
    assert '"text": "hi"' in body
    # events must be subscribed scoped to the session's workspace directory
    assert oc.subscribe_events.call_args.kwargs.get('directory') == '/tmp/ws'
    # session.idle persisted the accumulated assistant text
    inserts = [c.args[0] for c in cursor.execute.call_args_list]
    assert any("INSERT INTO ai_chat_messages" in s for s in inserts)


def test_sse_events_persists_tool_parts_on_idle(setup):
    """Tool calls (e.g. query_collection) must be persisted alongside text so the
    rendered result survives a reload — not just the assistant's prose."""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws', None)
    oc.subscribe_events.return_value = iter([
        {'event': 'message.updated', 'data': {'type': 'message.updated',
            'properties': {'info': {'id': 'm1', 'role': 'assistant', 'sessionID': 'oc_sess_42'}}}},
        {'event': 'message.part.updated', 'data': {'type': 'message.part.updated',
            'properties': {'part': {'id': 'p1', 'type': 'text', 'text': '查到 2 条',
                                    'messageID': 'm1', 'sessionID': 'oc_sess_42'}}}},
        {'event': 'message.part.updated', 'data': {'type': 'message.part.updated',
            'properties': {'part': {'id': 'p2', 'type': 'tool', 'tool': 'query_collection',
                                    'messageID': 'm1', 'sessionID': 'oc_sess_42',
                                    'state': {'status': 'completed',
                                              'output': '{"mode":"table","total":2}'}}}}},
        {'event': 'session.idle', 'data': {'type': 'session.idle',
            'properties': {'sessionID': 'oc_sess_42'}}},
    ])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    b''.join(resp.response)  # drain the generator so idle-persistence runs
    persisted = None
    for c in cursor.execute.call_args_list:
        sql = c.args[0]
        if "INSERT INTO ai_chat_messages" in sql and "'assistant'" in sql:
            persisted = json.loads(c.args[1][2])
    assert persisted is not None
    types = [p['type'] for p in persisted]
    assert 'text' in types and 'tool_use' in types
    tool = next(p for p in persisted if p['type'] == 'tool_use')
    assert tool['name'] == 'query_collection'
    assert tool['result'] == '{"mode":"table","total":2}'


def test_sse_events_auth_via_query_token(setup):
    """EventSource can't set headers, so the SSE route accepts ?access_token=."""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    oc.subscribe_events.return_value = iter([])
    jwt = dev_h['Authorization'].split(' ', 1)[1]
    # no Authorization header — token only in the query string
    resp = client.get(f'/ai/chat/sessions/sess_x/events?access_token={jwt}')
    assert resp.status_code == 200
    assert resp.headers['Content-Type'].startswith('text/event-stream')


def test_sse_events_401_without_any_auth(setup):
    client, *_ = setup
    resp = client.get('/ai/chat/sessions/sess_x/events')
    assert resp.status_code == 401


def test_sse_events_filters_other_sessions(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    oc.subscribe_events.return_value = iter([
        {'event': 'message.part.updated', 'data': {'type': 'message.part.updated',
            'properties': {'part': {'id': 'p9', 'type': 'text', 'text': 'OTHER',
                                    'messageID': 'mX', 'sessionID': 'someone_else'}}}},
    ])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    body = b''.join(resp.response).decode('utf-8')
    assert 'OTHER' not in body


def test_sse_events_forwards_permission_ask_from_undiscovered_child(setup):
    """子代理的授权询问可能早于教我们认它的 task part 到达（发现依赖该 part 的
    metadata.sessionId）。它阻塞的是父回合，丢掉就是静默挂死（2026-10-14 实测）
    ——故 permission.* 不受「已发现子代理」闸门约束，必须原样转发；
    真的越界 id 由应答端 fail-closed 兜底。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    ask = {'id': 'per_child', 'sessionID': 'ses_child_not_yet_discovered',
           'permission': 'external_directory', 'patterns': ['C:/Windows/*'],
           'metadata': {'filepath': 'C:/Windows/win.ini'}, 'always': []}
    oc.subscribe_events.return_value = iter([
        {'event': 'permission.asked',
         'data': {'type': 'permission.asked', 'properties': ask}},
    ])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    body = b''.join(resp.response).decode('utf-8')
    assert 'permission.asked' in body and 'per_child' in body


def test_sse_events_forwards_subtask_events_not_just_top_level(setup):
    """A subagent delegation runs under its own OpenCode sessionID, distinct
    from the top-level session's opencode_session_id. The SSE proxy must forward
    subtask events, not just top-level ones. The discovery flow is:
    1) tool:'task' part arrives with state.metadata.sessionId (the real child ID)
    2) subtask part arrives (sessionID is the parent, not the child)
    3) child's own events arrive scoped to the child sessionID
    All must be forwarded."""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws', None)
    oc.subscribe_events.return_value = iter([
        # 1) top-level assistant message announced
        {'event': 'message.updated', 'data': {'type': 'message.updated',
            'properties': {'info': {'id': 'm1', 'role': 'assistant', 'sessionID': 'oc_sess_42'}}}},
        # 2) tool:'task' part arrives with the real child session ID
        {'event': 'message.part.updated', 'data': {'type': 'message.part.updated',
            'properties': {'part': {'id': 'pt1', 'type': 'tool', 'tool': 'task',
                                    'messageID': 'm1', 'sessionID': 'oc_sess_42',
                                    'state': {'status': 'completed',
                                              'metadata': {'sessionId': 'ses_child1'}}}}}},
        # 3) subtask part arrives (sessionID is the parent, child ID already known)
        {'event': 'message.part.updated', 'data': {'type': 'message.part.updated',
            'properties': {'part': {'id': 'p1', 'type': 'subtask', 'messageID': 'm1',
                                    'sessionID': 'oc_sess_42', 'id': 'prt_sub1',
                                    'agent': 'build', 'description': 'x'}}}},
        # 4) the child subagent's own assistant message, scoped to ses_child1
        {'event': 'message.updated', 'data': {'type': 'message.updated',
            'properties': {'info': {'id': 'cm1', 'role': 'assistant', 'sessionID': 'ses_child1'}}}},
    ])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    body = b''.join(resp.response).decode('utf-8')
    # message.updated: top-level (m1) + child (cm1) = 2
    assert body.count('event: message.updated') == 2
    # message.part.updated: tool:'task' (pt1) + subtask (p1) = 2
    assert body.count('event: message.part.updated') == 2
    assert 'ses_child1' in body


def test_sse_events_emits_midturn_snapshot_burst_on_subscribe(setup):
    """OpenCode 事件不回放：中途挂流（批子会话由 worker 驱动、浏览器随时
    打开；或断线重连）会错过本回合的 message.updated，前端门禁随后把该
    消息全部 part 事件丢弃——subagent 委派区块/文本不渲染。订阅起点必须
    按 REST 快照补发一爆发：message.updated（snapshot 标记）注册消息 id，
    随后逐 part 的 message.part.updated 让前端收编流式目标。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active',
                                    '/tmp/ws', None, None)
    # REST 快照：最近一条 assistant 消息进行中（time.completed 缺失）
    oc.get_messages.return_value = [
        {'info': {'id': 'm_prev', 'role': 'assistant', 'sessionID': 'oc_sess_42',
                  'time': {'completed': 1.0}},
         'parts': [{'id': 'old', 'type': 'text', 'text': '上一轮'}]},
        {'info': {'id': 'm1', 'role': 'assistant', 'sessionID': 'oc_sess_42',
                  'time': {}},
         'parts': [
             {'id': 'pt1', 'type': 'tool', 'tool': 'task', 'messageID': 'm1',
              'sessionID': 'oc_sess_42',
              'state': {'status': 'running', 'metadata': {'sessionId': 'ses_child1'}}},
             {'id': 'p1', 'type': 'text', 'messageID': 'm1',
              'sessionID': 'oc_sess_42', 'text': '进行中'},
         ]},
    ]
    oc.subscribe_events.return_value = iter([])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    body = b''.join(resp.response).decode('utf-8')
    # 快照按会话工作区拉取
    assert oc.get_messages.call_args.kwargs.get('directory') == '/tmp/ws'
    # 爆发先于实时流：进行中消息的 message.updated + 两个 part 快照，
    # 全部带 snapshot 标记；已完成消息（m_prev）不进爆发
    assert body.count('event: message.updated') == 1
    assert body.count('event: message.part.updated') == 2
    assert '"snapshot": true' in body
    assert 'm_prev' not in body
    assert 'ses_child1' in body and '"id": "p1"' in body   # part 内容随爆发透传（中文经 json.dumps ASCII 转义）
    # 爆发第一帧是 message.updated（注册消息 id 在 part 之前）
    assert body.index('event: message.updated') < body.index('event: message.part.updated')


def test_sse_events_no_snapshot_burst_when_turn_completed(setup):
    """最近一条 assistant 已完成（有 time.completed）→ 没有进行中的回合，
    不发爆发（完成的回合由持久化历史收敛）。锚点事件（session.hello）之外
    不应有任何 message 事件。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active',
                                    '/tmp/ws', None, None)
    oc.get_messages.return_value = [
        {'info': {'id': 'm1', 'role': 'assistant', 'sessionID': 'oc_sess_42',
                  'time': {'completed': 1.0}},
         'parts': [{'id': 'p1', 'type': 'text', 'messageID': 'm1', 'text': 'done'}]},
    ]
    oc.subscribe_events.return_value = iter([])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    body = b''.join(resp.response).decode('utf-8')
    assert 'event: message.updated' not in body
    assert 'event: message.part.updated' not in body


def test_sse_events_opens_with_session_hello_anchor(setup):
    """订阅起点先发 session.hello 锚点（父会话的 OpenCode sessionID）——
    前端事件归属路由（把子代理事件排除在父会话流式状态之外）的判据，必须
    先于快照爆发与实时事件，消除子代理事件先于委托发现到达的判别竞态。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active',
                                    '/tmp/ws', None, None)
    oc.get_messages.return_value = []
    oc.subscribe_events.return_value = iter([
        {'event': 'message.updated', 'data': {'type': 'message.updated',
            'properties': {'info': {'id': 'm1', 'role': 'assistant',
                                    'sessionID': 'oc_sess_42'}}}},
    ])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    body = b''.join(resp.response).decode('utf-8')
    hello_pos = body.find('event: session.hello')
    assert hello_pos >= 0
    assert '"sessionID": "oc_sess_42"' in body
    assert hello_pos < body.find('event: message.updated')


def test_sse_events_snapshot_burst_skipped_on_rest_failure(setup):
    """REST 快照失败必须静默跳过——爆发是增强不是前提，事件流照常打开。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active',
                                    '/tmp/ws', None, None)
    oc.get_messages.side_effect = RuntimeError('oc down')
    oc.subscribe_events.return_value = iter([
        {'event': 'session.idle', 'data': {'type': 'session.idle',
            'properties': {'sessionID': 'oc_sess_42'}}},
    ])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    assert resp.status_code == 200
    body = b''.join(resp.response).decode('utf-8')
    assert 'snapshot' not in body
    assert 'event: session.idle' in body


def test_sse_events_snapshot_burst_batch_child_no_persist(setup):
    """批子会话（batch_id 非空）同样要拿爆发（worker 驱动、浏览器中途打开
    是主场景）；但爆发喂进 apply_event 产生的 turn_msg_id 不得触发代理端
    持久化——worker 是批子会话唯一持久化写者。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'running',
                                    '/tmp/ws', 'batch-1', None)
    oc.get_messages.return_value = [
        {'info': {'id': 'm1', 'role': 'assistant', 'sessionID': 'oc_sess_42',
                  'time': {}},
         'parts': [{'id': 'p1', 'type': 'text', 'messageID': 'm1',
                    'sessionID': 'oc_sess_42', 'text': '进行中'}]},
    ]
    oc.subscribe_events.return_value = iter([
        {'event': 'session.idle', 'data': {'type': 'session.idle',
            'properties': {'sessionID': 'oc_sess_42'}}},
    ])
    resp = client.get('/ai/chat/sessions/sess_x/events', headers=dev_h)
    body = b''.join(resp.response).decode('utf-8')
    assert '"snapshot": true' in body
    assert 'event: session.idle' in body
    inserts = [c.args[0] for c in cursor.execute.call_args_list]
    assert not any("INSERT INTO ai_chat_messages" in s for s in inserts)


def test_delete_session_cleans_everything(setup):
    """Personal delete: mark 'deleted', kill OpenCode session + workspace."""
    client, cursor, oc, dev_h, _, ws_root = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    target = ws_root / 'user-1' / 'sess_x' / 'uploads'
    target.mkdir(parents=True, exist_ok=True)

    resp = client.delete('/ai/chat/sessions/sess_x', headers=dev_h)
    assert resp.status_code == 200
    oc.delete_session.assert_called_once_with('oc_sess_42')
    assert not (ws_root / 'user-1' / 'sess_x').exists()
    statements = [c.args[0] for c in cursor.execute.call_args_list]
    assert any('UPDATE ai_chat_sessions' in s and 'status' in s for s in statements)


def test_list_sessions_returns_user_sessions(setup):
    """SQL selects (id, title, last_active_at, batch_id, batch_input_file,
    status, group_id, pinned_at, permission_mode, parent_session_id,
    parent_title, forked_from_message_id, historical) so that batch-children
    get synthesized "[批] <file>" titles, forks expose lineage and old
    non-pinned sessions are marked historical for the sidebar archive section.
    The mock row must match that 13-tuple shape (the group query returns
    (id, name, icon, created_at, count) rows)."""
    from datetime import datetime
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchall.side_effect = [
        # sessions: (id, title, last_active_at, batch_id, batch_input_file,
        #            status, group_id, pinned_at, permission_mode,
        #            parent_session_id, parent_title, forked_from_message_id,
        #            historical)
        [('sess_a', '会话A', datetime(2026, 9, 1, 10, 0, 0), None, None,
          'active', None, None, 'ask', None, None, None, False),
         ('sess_b', None, datetime(2026, 9, 1, 9, 0, 0), 'batch-1',
          'uploads/req-A.txt', 'active', None, None, 'ask',
          None, None, None, True)],
        [],  # trace_analysis sessions
        [('g1', '历史会话', 'Folder', datetime(2026, 8, 1, 0, 0, 0), 0)],  # groups
    ]
    resp = client.get('/ai/chat/sessions', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert [s['id'] for s in body['sessions']] == ['sess_a', 'sess_b']
    assert body['sessions'][0]['title'] == '会话A'
    assert body['sessions'][1]['title'] == '[批] req-A.txt'
    assert body['sessions'][0]['status'] == 'active'
    assert body['sessions'][0]['lastActiveAt'] == '2026-09-01T10:00:00'
    assert body['sessions'][0]['permissionMode'] == 'ask'
    assert body['sessions'][0]['historical'] is False
    assert body['sessions'][1]['historical'] is True
    assert body['groups'][0]['name'] == '历史会话'


def test_rename_session_updates_title(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    resp = client.patch('/ai/chat/sessions/sess_x', json={'title': '新标题'}, headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json()['title'] == '新标题'
    assert any('UPDATE ai_chat_sessions SET title' in c.args[0] for c in cursor.execute.call_args_list)


def test_upload_file_saves_into_uploads(setup):
    import io
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsupload'
    ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.post(
        '/ai/chat/sessions/sess_x/files',
        data={'file': (io.BytesIO(b'print(1)'), 'script.py')},
        content_type='multipart/form-data',
        headers=dev_h,
    )
    assert resp.status_code == 201
    body = resp.get_json()
    assert body['path'] == 'uploads/script.py'
    assert (ws / 'uploads' / 'script.py').read_bytes() == b'print(1)'


def test_send_message_inlines_uploaded_text_for_agent(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsinline'
    (ws / 'uploads').mkdir(parents=True, exist_ok=True)
    (ws / 'uploads' / 'a.txt').write_text('SECRET-DATA', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', str(ws))
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': '看看这个文件', 'attachments': ['uploads/a.txt']},
        headers=dev_h,
    )
    assert resp.status_code == 202
    # the prompt sent to the agent must include the inlined file content
    args, kwargs = oc.send_prompt_async.call_args
    assert 'SECRET-DATA' in args[1]
    assert '看看这个文件' in args[1]
    # stored user message keeps a file chip
    inserts = [c.args for c in cursor.execute.call_args_list if 'INSERT INTO ai_chat_messages' in c.args[0]]
    assert any('"type": "file"' in a[1][2] for a in inserts)


def test_send_message_inlines_at_mentioned_file_text(setup):
    """F2: a file referenced as `@uploads/x` in the message text is inlined into
    the agent prompt, while the stored message keeps the raw @path marker (and
    does NOT add a separate file/attachment part)."""
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsmention'
    (ws / 'uploads').mkdir(parents=True, exist_ok=True)
    (ws / 'uploads' / 'data.csv').write_text('id,name\n1,alpha\n', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', str(ws))
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': '帮我分析 @uploads/data.csv 这个文件'},
        headers=dev_h,
    )
    assert resp.status_code == 202
    args, _ = oc.send_prompt_async.call_args
    prompt = args[1]
    assert 'id,name' in prompt and 'alpha' in prompt     # file content inlined
    assert '@uploads/data.csv' in prompt                # marker still present
    # stored user message keeps the @path text but no extra file part
    inserts = [c.args for c in cursor.execute.call_args_list if 'INSERT INTO ai_chat_messages' in c.args[0]]
    stored = inserts[-1][1][2]
    assert '@uploads/data.csv' in stored
    assert '"type": "file"' not in stored


def test_send_message_at_mentioned_binary_gets_tool_pointer(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsmentionbin'
    (ws / 'outputs').mkdir(parents=True, exist_ok=True)
    (ws / 'outputs' / 'r.xlsx').write_bytes(b'\x00\x01\x02\xff\xfe\xfd')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', str(ws))
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': '看看 @outputs/r.xlsx'},
        headers=dev_h,
    )
    assert resp.status_code == 202
    args, _ = oc.send_prompt_async.call_args
    prompt = args[1]
    # binary bytes are not inlined; the agent is pointed at the path instead
    assert 'outputs/r.xlsx' in prompt
    assert '工具读取' in prompt or '工具' in prompt


def test_send_message_at_mention_traversal_is_blocked(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsmentiontrav'
    ws.mkdir(parents=True, exist_ok=True)
    secret = ws_root / 'outside.txt'
    secret.write_text('OUTSIDE-SECRET', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', str(ws))
    try:
        resp = client.post(
            '/ai/chat/sessions/sess_x/messages',
            json={'content': '偷看 @../outside.txt 和 @uploads/missing.csv'},
            headers=dev_h,
        )
        assert resp.status_code == 202
        args, _ = oc.send_prompt_async.call_args
        assert 'OUTSIDE-SECRET' not in args[1]
    finally:
        secret.unlink(missing_ok=True)


def test_send_message_agent_mention_not_inlined_as_file(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsmentionagent'
    ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', str(ws))
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': '@build 帮我构建', 'agentMentions': [{'name': 'build', 'value': '@build'}]},
        headers=dev_h,
    )
    assert resp.status_code == 202
    args, _ = oc.send_prompt_async.call_args
    assert '引用的文件' not in args[1]


def test_list_files_returns_uploads_and_outputs(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wslist'
    (ws / 'uploads').mkdir(parents=True, exist_ok=True)
    (ws / 'outputs').mkdir(parents=True, exist_ok=True)
    (ws / 'uploads' / 'in.txt').write_text('hi', encoding='utf-8')
    (ws / 'outputs' / 'out.py').write_text('print(1)', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/files', headers=dev_h)
    assert resp.status_code == 200
    files = {f['path']: f for f in resp.get_json()['files']}
    assert files['uploads/in.txt']['dir'] == 'uploads'
    assert files['outputs/out.py']['dir'] == 'outputs'


def test_list_files_includes_workspace_root_generated_files(setup):
    """Files the agent writes directly under the workspace root (not into
    outputs/) must still surface — tagged dir='workspace' — while noise files
    (.gitignore, opencode.json, dotfiles) and subdirectories are excluded."""
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsroot'
    (ws / 'uploads').mkdir(parents=True, exist_ok=True)
    (ws / 'outputs').mkdir(parents=True, exist_ok=True)
    # a real generated file at the root (the common agent-write case)
    (ws / 'report.md').write_text('# done', encoding='utf-8')
    # noise that must NOT show
    (ws / '.gitignore').write_text('outputs/', encoding='utf-8')
    (ws / 'opencode.json').write_text('{}', encoding='utf-8')
    (ws / '.git').mkdir(exist_ok=True)  # a directory, must be skipped
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/files', headers=dev_h)
    assert resp.status_code == 200
    files = {f['path']: f for f in resp.get_json()['files']}
    assert files['report.md']['dir'] == 'workspace'
    assert 'report.md' in files
    assert '.gitignore' not in files
    assert 'opencode.json' not in files
    assert '.git' not in files


def test_list_files_recurses_plain_subdirs_but_skips_nested_repos_and_noise(setup):
    """产出文件 must surface generated files in plain subdirectories (recursively)
    — not just outputs/ and the root. But it must still EXCLUDE: nested git repos
    (clone+edit changes belong to 变更文件), noise dirs (node_modules/.git), and
    uploads/ (user input)."""
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsrec'
    (ws / 'uploads').mkdir(parents=True, exist_ok=True)
    (ws / 'outputs').mkdir(parents=True, exist_ok=True)
    # a generated file nested in a plain subdirectory (the blind spot we fix)
    (ws / 'reports' / 'q1').mkdir(parents=True, exist_ok=True)
    (ws / 'reports' / 'q1' / 'jan.md').write_text('# jan', encoding='utf-8')
    # outputs/ nested file should still be tagged 'outputs'
    (ws / 'outputs' / 'sub').mkdir(parents=True, exist_ok=True)
    (ws / 'outputs' / 'sub' / 'r.txt').write_text('r', encoding='utf-8')
    # uploaded input — excluded from 产出文件 (tagged 'uploads')
    (ws / 'uploads' / 'in.txt').write_text('hi', encoding='utf-8')
    # a cloned repo: its files belong to 变更文件, NOT 产出文件
    (ws / 'cloned' / '.git').mkdir(parents=True, exist_ok=True)
    (ws / 'cloned' / 'code.py').write_text('x=1', encoding='utf-8')
    # noise dir
    (ws / 'node_modules' / 'pkg').mkdir(parents=True, exist_ok=True)
    (ws / 'node_modules' / 'pkg' / 'index.js').write_text('//', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/files', headers=dev_h)
    assert resp.status_code == 200
    files = {f['path']: f for f in resp.get_json()['files']}
    # nested plain-subdir file surfaces, tagged 'workspace'
    assert files['reports/q1/jan.md']['dir'] == 'workspace'
    # nested outputs file surfaces, tagged 'outputs'
    assert files['outputs/sub/r.txt']['dir'] == 'outputs'
    # uploads still tagged 'uploads' (frontend drops these from 产出文件)
    assert files['uploads/in.txt']['dir'] == 'uploads'
    # cloned repo + noise excluded
    assert 'cloned/code.py' not in files
    assert 'node_modules/pkg/index.js' not in files


def test_download_file_returns_content(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsdl'
    (ws / 'outputs').mkdir(parents=True, exist_ok=True)
    (ws / 'outputs' / 'report.txt').write_text('DOWNLOAD-OK', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    jwt = dev_h['Authorization'].split(' ', 1)[1]
    resp = client.get(f'/ai/chat/sessions/sess_x/files/download?path=outputs/report.txt&access_token={jwt}')
    assert resp.status_code == 200
    assert b'DOWNLOAD-OK' in resp.data


def test_download_file_rejects_path_traversal(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wstrav'
    ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    jwt = dev_h['Authorization'].split(' ', 1)[1]
    resp = client.get(f'/ai/chat/sessions/sess_x/files/download?path=../../secret.txt&access_token={jwt}')
    assert resp.status_code == 400


def test_list_files_other_users_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None  # not owned by this user
    resp = client.get('/ai/chat/sessions/sess_other/files', headers=dev_h)
    assert resp.status_code == 404


# ---- GET /sessions/<sid>/files/search：@ 联想服务端搜索（含克隆仓库） ----


def test_search_files_includes_nested_repo_files(setup):
    """@ 联想必须能搜到克隆进工作区的代码仓库（自带 .git）里的文件——
    list_files 面向文件抽屉整棵跳过嵌套仓库，搜索端点则要触及它们。"""
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wssearch'
    (ws / 'uploads').mkdir(parents=True, exist_ok=True)
    (ws / 'uploads' / 'in.txt').write_text('hi', encoding='utf-8')
    (ws / 'cloned' / '.git').mkdir(parents=True, exist_ok=True)
    (ws / 'cloned' / 'src').mkdir(parents=True, exist_ok=True)
    (ws / 'cloned' / 'src' / 'alpha.py').write_text('x=1', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/files/search?q=alpha', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['truncated'] is False
    assert [f['path'] for f in body['files']] == ['cloned/src/alpha.py']
    assert body['files'][0]['dir'] == 'workspace'
    assert set(body['files'][0].keys()) == {'name', 'path', 'dir', 'size'}


def test_search_files_empty_q_lists_uploads_first(setup):
    """裸 @ 唤起（q 空）也要能拿到全集（uploads 优先），不只是上传文件。"""
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wssearchall'
    (ws / 'uploads').mkdir(parents=True, exist_ok=True)
    (ws / 'uploads' / 'in.txt').write_text('hi', encoding='utf-8')
    (ws / 'report.md').write_text('# r', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/files/search', headers=dev_h)
    assert resp.status_code == 200
    paths = [f['path'] for f in resp.get_json()['files']]
    assert paths == ['uploads/in.txt', 'report.md']


def test_search_files_limit_truncates(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wssearchlim'
    ws.mkdir(parents=True, exist_ok=True)
    for i in range(5):
        (ws / f'gen{i}.txt').write_text(str(i), encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/files/search?q=gen&limit=2', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert len(body['files']) == 2
    assert body['truncated'] is True


def test_search_files_null_workspace_returns_empty(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', None)
    resp = client.get('/ai/chat/sessions/sess_x/files/search?q=x', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json() == {'files': [], 'truncated': False}


def test_search_files_other_users_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None  # not owned by this user
    resp = client.get('/ai/chat/sessions/sess_other/files/search?q=x', headers=dev_h)
    assert resp.status_code == 404


def test_search_files_bad_limit_falls_back_default(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wssearchbadlim'
    ws.mkdir(parents=True, exist_ok=True)
    (ws / 'a.txt').write_text('a', encoding='utf-8')
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/files/search?q=&limit=abc', headers=dev_h)
    assert resp.status_code == 200
    assert len(resp.get_json()['files']) == 1


def test_send_message_export_intent_fallback_writes_xlsx(setup):
    from unittest.mock import patch
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsexport'
    (ws / 'outputs').mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    # stub the export so we don't need real DB collections; assert it's invoked + noted
    fake = {'path': 'outputs/inspection-case-x.xlsx', 'rows': 2, 'columns': 6, 'label': '巡检用例'}
    with patch('routes.ai_chat.resolve_collection_from_text', return_value=('inspection-case', '巡检用例')), \
         patch('routes.ai_chat.export_collection_to_xlsx', return_value=fake) as exp:
        resp = client.post(
            '/ai/chat/sessions/sess_x/messages',
            json={'content': '请把巡检用例数据导出成 excel 文件'},
            headers=dev_h,
        )
    assert resp.status_code == 202
    exp.assert_called_once()
    # the agent prompt should mention the produced file so it tells the user
    args, _ = oc.send_prompt_async.call_args
    assert 'outputs/inspection-case-x.xlsx' in args[1]


def test_send_message_non_export_does_not_export(setup):
    from unittest.mock import patch
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsnoexport'
    ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    with patch('routes.ai_chat.export_collection_to_xlsx') as exp:
        resp = client.post(
            '/ai/chat/sessions/sess_x/messages',
            json={'content': '你好，帮我解释一下什么是巡检'},
            headers=dev_h,
        )
    assert resp.status_code == 202
    exp.assert_not_called()


def test_run_script_executes_and_returns_outputs(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsrun'
    ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    code = "import os\nos.makedirs('outputs',exist_ok=True)\nopen('outputs/r.txt','w').write('done')\nprint('ran')\n"
    resp = client.post('/ai/chat/sessions/sess_x/run', json={'code': code}, headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['exitCode'] == 0
    assert 'ran' in body['stdout']
    assert 'outputs/r.txt' in body['outputFiles']


def test_list_changes_returns_git_changes(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    with patch('routes.ai_chat.git_changes',
               return_value=([{'path': 'repo/new.txt', 'status': 'added'}], False, True)) as gc:
        resp = client.get('/ai/chat/sessions/sess_x/changes', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['changes'] == [{'path': 'repo/new.txt', 'status': 'added'}]
    assert body['truncated'] is False
    assert body['ok'] is True
    assert gc.call_args[0][0] == '/tmp/ws'  # called with the session workspace


def test_list_changes_other_users_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    resp = client.get('/ai/chat/sessions/sess_other/changes', headers=dev_h)
    assert resp.status_code == 404


def test_list_changes_records_files_into_independent_table(setup):
    """面板刷新顺手把扫描结果写进 ai_chat_session_files（独立记录）。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    changes = [{'path': 'new.py', 'status': 'added'}]
    with patch('routes.ai_chat.git_changes', return_value=(changes, False, True)), \
         patch('routes.ai_chat.record_session_files') as rec:
        resp = client.get('/ai/chat/sessions/sess_x/changes', headers=dev_h)
    assert resp.status_code == 200
    rec.assert_called_once_with('sess_x', changes)


def test_list_changes_scan_failure_does_not_record(setup):
    """ok=False 的失败扫描不能覆盖/写入记录。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    with patch('routes.ai_chat.git_changes', return_value=([], False, False)), \
         patch('routes.ai_chat.record_session_files') as rec:
        client.get('/ai/chat/sessions/sess_x/changes', headers=dev_h)
    rec.assert_not_called()


def test_session_files_endpoint_returns_records(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    files = [{'path': 'new.py', 'status': 'added',
              'firstSeenAt': '2026-08-13T00:00:00+00:00',
              'lastSeenAt': '2026-08-13T00:00:00+00:00'}]
    with patch('routes.ai_chat.get_session_files', return_value=files) as gsf:
        resp = client.get('/ai/chat/sessions/sess_x/file-records', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json() == {'files': files}
    gsf.assert_called_once_with('sess_x')


def test_session_files_other_users_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    resp = client.get('/ai/chat/sessions/sess_other/file-records', headers=dev_h)
    assert resp.status_code == 404


def test_import_session_files_happy_path(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    results = [{'path': 'a.py', 'status': 'imported', 'file': {'id': 'df-1'}}]
    with patch('routes.ai_chat.import_recorded_files', return_value=results) as imp:
        resp = client.post('/ai/chat/sessions/sess_x/file-records/import',
                           json={'paths': ['a.py']}, headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json() == {'results': results}
    # 会话归属 + 工作区 + 上传者都传对了
    assert imp.call_args[0][:3] == ('sess_x', '/tmp/ws', ['a.py'])
    assert imp.call_args[1]['uploaded_by'] == 'user-1'


def test_import_session_files_bad_body_400(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    resp = client.post('/ai/chat/sessions/sess_x/file-records/import',
                       json={}, headers=dev_h)
    assert resp.status_code == 400


def test_import_session_files_no_workspace_400(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', None)
    resp = client.post('/ai/chat/sessions/sess_x/file-records/import',
                       json={'paths': ['a.py']}, headers=dev_h)
    assert resp.status_code == 400


def test_import_session_files_too_many_400(setup):
    from utils.session_file_import import MAX_IMPORT_PATHS
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    resp = client.post('/ai/chat/sessions/sess_x/file-records/import',
                       json={'paths': [f'f{i}.py' for i in range(MAX_IMPORT_PATHS + 1)]},
                       headers=dev_h)
    assert resp.status_code == 400


def test_import_session_files_other_users_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    resp = client.post('/ai/chat/sessions/sess_other/file-records/import',
                       json={'paths': ['a.py']}, headers=dev_h)
    assert resp.status_code == 404


def test_run_script_requires_code(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsrun2'; ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.post('/ai/chat/sessions/sess_x/run', json={'code': '  '}, headers=dev_h)
    assert resp.status_code == 400


def test_run_script_guest_403(setup):
    client, *_, guest_h, _ = setup
    resp = client.post('/ai/chat/sessions/sess_x/run', json={'code': 'print(1)'}, headers=guest_h)
    assert resp.status_code == 403


def test_run_script_other_users_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    resp = client.post('/ai/chat/sessions/sess_o/run', json={'code': 'print(1)'}, headers=dev_h)
    assert resp.status_code == 404


def test_delete_message_runs_native_undo(setup):
    """升级为真撤销：OC revert_stage 用吸附出的 user id，响应带 revert。"""
    import time
    from datetime import datetime, timezone
    client, cursor, oc, dev_h, _, _ = setup
    now_ms = int(time.time() * 1000)
    dt = datetime(2026, 5, 30, tzinfo=timezone.utc)
    # fetchone 供给序 = 路由 + 编排器实际读取序：会话行 → 撤销上下文
    # （OC 会话/状态/工作区）→ 目标消息 seq → 撤销态读态（落库后读回）
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws', None, None),
        ('oc', 'active', '/tmp/ws'),
        (3,),
        ('native', 'oc', 'msg_o3', 3, 2, 1, ['a.txt'], dt, None),   # 提交后读态
    ]
    cursor.fetchall.side_effect = [
        # 平台行（锚点解析）：seq >= 3 的 u2/a2 共 2 条 → deleted
        [('msg_a1', 'assistant', 2), ('msg_u2', 'user', 3),
         ('msg_a2', 'assistant', 4)],
        [('msg_a1', 'assistant', [], dt, None, 2, None)],     # message window
    ]
    # OC 夹具复用 _undo_oc_messages：锚 msg_a1 必须在 OC 列表内才能吸附出
    # 目标 msg_o3；patch 挂在目标之后的 msg_a2；created 用当前毫秒避免
    # 7 天快照窗口（E10）判 stale 促销成 rebuild（与 T7 undo 用例同修正）
    oc.get_messages.return_value = _undo_oc_messages(now_ms)
    oc.get_project.return_value = {'vcs': 'git', 'worktree': '/tmp/ws'}
    oc.revert_stage.return_value = {'id': 'oc', 'revert': {'messageID': 'msg_o3'}}
    resp = client.delete('/ai/chat/sessions/sess_x/messages/msg_u2', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['deleted'] == 2
    assert body['revert']['ocMessageId'] == 'msg_o3'
    assert body['messages'][0]['id'] == 'msg_a1'   # 窗口首行＝被保留的锚轮（前端整窗换新）
    oc.revert_stage.assert_called_once()       # 顶替旧 abort_session 断言


def test_delete_message_unknown_msg_404(setup):
    """目标消息不存在（编排器抛 MESSAGE_NOT_FOUND）→ 404 结构化错误。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws', None, None),
        ('oc', 'active', '/tmp/ws'),
        None,
    ]
    resp = client.delete('/ai/chat/sessions/sess_x/messages/msg_nope', headers=dev_h)
    assert resp.status_code == 404
    assert resp.get_json()['error']['code'] == 'MESSAGE_NOT_FOUND'


def test_delete_message_platform_only_no_oc_call(setup):
    """失败轮从未到达 OC（OC 列表空）→ 不调 OC，纯平台 stash（spec §2.2b5）。"""
    from datetime import datetime, timezone
    client, cursor, oc, dev_h, _, _ = setup
    dt = datetime(2026, 5, 30, tzinfo=timezone.utc)
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws', None, None),
        ('oc', 'active', '/tmp/ws'),
        (3,),
        ('native', 'oc', None, 3, 2, 0, [], dt, None),
    ]
    cursor.fetchall.side_effect = [
        [('msg_a1', 'assistant', 2), ('msg_u2', 'user', 3),
         ('msg_a2', 'assistant', 4)],     # 平台行（锚点解析）
        [],                               # message window（已全部搬入 stash）
    ]
    oc.get_messages.return_value = []
    resp = client.delete('/ai/chat/sessions/sess_x/messages/msg_u2', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json()['revert']['ocMessageId'] is None
    oc.revert_stage.assert_not_called()


def test_delete_message_guest_403(setup):
    client, *_, guest_h, _ = setup
    resp = client.delete('/ai/chat/sessions/sess_x/messages/msg_x', headers=guest_h)
    assert resp.status_code == 403


def test_abort_session_calls_opencode(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    resp = client.post('/ai/chat/sessions/sess_x/abort', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json() == {'ok': True, 'stopped': True}
    a, k = oc.abort_session.call_args
    assert a[0] == 'oc_sess'
    assert k.get('directory') == '/tmp/ws'


def test_abort_session_idempotent_when_opencode_fails(setup):
    """P0 10.1: OpenCode unreachable -> abort stays 200 (idempotent no-op)."""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    import requests as _rq
    oc.abort_session.side_effect = _rq.ConnectionError('boom')
    resp = client.post('/ai/chat/sessions/sess_x/abort', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json() == {'ok': True, 'stopped': False}


def test_abort_session_guest_403(setup):
    client, *_, guest_h, _ = setup
    resp = client.post('/ai/chat/sessions/sess_x/abort', headers=guest_h)
    assert resp.status_code == 403


def test_abort_session_other_users_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    resp = client.post('/ai/chat/sessions/sess_other/abort', headers=dev_h)
    assert resp.status_code == 404


def test_get_pending_question_returns_matching_session(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    other = {'id': 'que_other', 'sessionID': 'oc_sess_unrelated', 'questions': []}
    mine = {'id': 'que_1', 'sessionID': 'oc_sess', 'questions': [{'question': 'q', 'header': 'H', 'options': []}]}
    oc.list_questions.return_value = [other, mine]
    resp = client.get('/ai/chat/sessions/sess_x/pending-question', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json()['data'] == mine
    a, k = oc.list_questions.call_args
    assert k.get('directory') == '/tmp/ws'


def test_get_pending_question_none_when_no_match(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.list_questions.return_value = []
    resp = client.get('/ai/chat/sessions/sess_x/pending-question', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json()['data'] is None


def test_get_pending_question_best_effort_on_opencode_error(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.list_questions.side_effect = Exception('boom')
    resp = client.get('/ai/chat/sessions/sess_x/pending-question', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json()['data'] is None


def test_get_pending_question_other_users_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    resp = client.get('/ai/chat/sessions/sess_other/pending-question', headers=dev_h)
    assert resp.status_code == 404


def test_reply_question_forwards_answers(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.list_questions.return_value = [{'id': 'que_1', 'sessionID': 'oc_sess', 'questions': []}]
    resp = client.post('/ai/chat/sessions/sess_x/questions/que_1/reply',
                        json={'answers': [['Blue']]}, headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json() == {'ok': True}
    a, k = oc.reply_question.call_args
    assert a[0] == 'que_1'
    assert a[1] == [['Blue']]
    assert k.get('directory') == '/tmp/ws'


def test_reply_question_missing_answers_400(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    resp = client.post('/ai/chat/sessions/sess_x/questions/que_1/reply', json={}, headers=dev_h)
    assert resp.status_code == 400
    oc.reply_question.assert_not_called()


def test_reply_question_not_owned_by_session_404(setup):
    """requestID exists but belongs to a different OpenCode session — must not
    forward the reply (owned-id-set IDOR guard, mirrors ai.py::delete_my_memory)."""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.list_questions.return_value = [{'id': 'que_1', 'sessionID': 'oc_sess_someone_else', 'questions': []}]
    resp = client.post('/ai/chat/sessions/sess_x/questions/que_1/reply',
                        json={'answers': [['Blue']]}, headers=dev_h)
    assert resp.status_code == 404
    assert resp.get_json()['code'] == 'QUESTION_NOT_FOUND'
    oc.reply_question.assert_not_called()


def test_reply_question_guest_403(setup):
    client, *_, guest_h, _ = setup
    resp = client.post('/ai/chat/sessions/sess_x/questions/que_1/reply',
                        json={'answers': [['Blue']]}, headers=guest_h)
    assert resp.status_code == 403


def test_reject_question_forwards(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.list_questions.return_value = [{'id': 'que_1', 'sessionID': 'oc_sess', 'questions': []}]
    resp = client.post('/ai/chat/sessions/sess_x/questions/que_1/reject', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json() == {'ok': True}
    a, k = oc.reject_question.call_args
    assert a[0] == 'que_1'
    assert k.get('directory') == '/tmp/ws'


def test_reject_question_not_owned_by_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.list_questions.return_value = []
    resp = client.post('/ai/chat/sessions/sess_x/questions/que_1/reject', headers=dev_h)
    assert resp.status_code == 404
    oc.reject_question.assert_not_called()


def test_reject_question_guest_403(setup):
    client, *_, guest_h, _ = setup
    resp = client.post('/ai/chat/sessions/sess_x/questions/que_1/reject', headers=guest_h)
    assert resp.status_code == 403


def test_list_mcp_services_merges_servers_and_tools(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    oc.list_mcp.return_value = {'check-manage': {'status': 'connected'}}
    tools_resp = MagicMock()
    tools_resp.json.return_value = [{'name': 'list_collections', 'description': 'List collections.'}]
    with patch('routes.ai_chat.requests.get', return_value=tools_resp):
        resp = client.get('/ai/chat/sessions/sess_x/mcp', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['servers'] == [{
        'name': 'check-manage',
        'status': 'connected',
        'tools': [{'name': 'list_collections', 'description': 'List collections.'}],
    }]
    assert oc.list_mcp.call_args[0][0] == '/tmp/ws'  # scoped to the workspace


def test_list_mcp_services_other_users_session_404(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    resp = client.get('/ai/chat/sessions/sess_other/mcp', headers=dev_h)
    assert resp.status_code == 404


def test_list_mcp_services_opencode_down_returns_empty(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    oc.list_mcp.side_effect = Exception('boom')
    resp = client.get('/ai/chat/sessions/sess_x/mcp', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['servers'] == []
    assert body['error'] == 'opencode unavailable'


def test_list_mcp_services_tools_unavailable_yields_empty_tools(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    oc.list_mcp.return_value = {'check-manage': {'status': 'connected'}}
    with patch('routes.ai_chat.requests.get', side_effect=Exception('boom')):
        resp = client.get('/ai/chat/sessions/sess_x/mcp', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['servers'] == [{'name': 'check-manage', 'status': 'connected', 'tools': []}]


def test_list_commands_merges_commands_and_skills(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    oc.list_commands.return_value = [{'name': 'init', 'description': 'a', 'source': 'command', 'template': 't'}]
    oc.list_skills.return_value = [{'name': 'clawhub', 'description': 'b', 'location': 'L', 'content': 'C'}]
    resp = client.get('/ai/chat/sessions/sess_x/commands', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['commands'] == [{'name': 'init', 'description': 'a'}]
    assert body['skills'] == [{'name': 'clawhub', 'description': 'b'}]
    assert oc.list_commands.call_args[0][0] == '/tmp/ws'
    assert oc.list_skills.call_args[0][0] == '/tmp/ws'


def test_list_commands_degrades_on_error(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    oc.list_commands.side_effect = Exception('boom')
    oc.list_skills.return_value = [{'name': 'clawhub', 'description': 'b'}]
    resp = client.get('/ai/chat/sessions/sess_x/commands', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['commands'] == []
    assert body['skills'] == [{'name': 'clawhub', 'description': 'b'}]


def test_run_command_calls_opencode(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    resp = client.post('/ai/chat/sessions/sess_x/command',
                       json={'command': 'init', 'arguments': 'go'}, headers=dev_h)
    assert resp.status_code == 202
    a, k = oc.run_command.call_args
    assert a[0] == 'oc_sess'
    assert a[1] == 'init'
    assert a[2] == 'go'  # positional: run_command(oc_sess, command, arguments, ...)
    assert k.get('directory') == '/tmp/ws'


def test_run_command_guest_403(setup):
    client, *_, guest_h, _ = setup
    resp = client.post('/ai/chat/sessions/sess_x/command', json={'command': 'init'}, headers=guest_h)
    assert resp.status_code == 403


def test_run_command_requires_command(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    resp = client.post('/ai/chat/sessions/sess_x/command', json={'command': '  '}, headers=dev_h)
    assert resp.status_code == 400


def test_upload_skill_success(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    with patch('routes.ai_chat.extract_skill_zip',
               return_value={'name': 'hello', 'path': '.opencode/skills/hello'}) as ex:
        from io import BytesIO
        resp = client.post('/ai/chat/sessions/sess_x/skills',
                           data={'file': (BytesIO(b'fake-zip'), 'hello.zip')},
                           headers=dev_h, content_type='multipart/form-data')
    assert resp.status_code == 201
    assert resp.get_json() == {'name': 'hello', 'path': '.opencode/skills/hello'}
    assert ex.call_args[0][0] == '/tmp/ws'   # workspace path passed first


def test_upload_skill_guest_403(setup):
    from io import BytesIO
    client, *_, guest_h, _ = setup
    resp = client.post('/ai/chat/sessions/sess_x/skills',
                       data={'file': (BytesIO(b'z'), 'h.zip')},
                       headers=guest_h, content_type='multipart/form-data')
    assert resp.status_code == 403


def test_upload_skill_other_users_session_404(setup):
    from io import BytesIO
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = None
    resp = client.post('/ai/chat/sessions/sess_other/skills',
                       data={'file': (BytesIO(b'z'), 'h.zip')},
                       headers=dev_h, content_type='multipart/form-data')
    assert resp.status_code == 404


def test_upload_skill_no_file_400(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    resp = client.post('/ai/chat/sessions/sess_x/skills',
                       data={}, headers=dev_h, content_type='multipart/form-data')
    assert resp.status_code == 400
    assert resp.get_json()['code'] == 'BAD_FILE'


def test_upload_skill_util_error_400(setup):
    from io import BytesIO
    from utils.skill_upload import SkillUploadError
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws')
    with patch('routes.ai_chat.extract_skill_zip',
               side_effect=SkillUploadError('INVALID_SKILL_ZIP', 'missing SKILL.md')):
        resp = client.post('/ai/chat/sessions/sess_x/skills',
                           data={'file': (BytesIO(b'z'), 'h.zip')},
                           headers=dev_h, content_type='multipart/form-data')
    assert resp.status_code == 400
    body = resp.get_json()
    assert body['code'] == 'INVALID_SKILL_ZIP'
    assert body['error'] == 'missing SKILL.md'


def test_file_diff_modified_returns_diff_hunks(setup):
    """GET /sessions/:id/diff returns status='modified' and a unified diff with
    @@ hunks for a file that has been committed then modified."""
    import subprocess
    client, cursor, oc, dev_h, _, ws_root = setup
    # Create a real git repo inside the tmp workspace
    ws = ws_root / 'wsdiff'
    ws.mkdir(parents=True, exist_ok=True)
    subprocess.run(['git', 'init', str(ws)], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(ws), 'config', 'user.email', 'test@test.com'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(ws), 'config', 'user.name', 'Test'], check=True, capture_output=True)
    # Create and commit a file
    target = ws / 'hello.txt'
    target.write_text('line1\nline2\n', encoding='utf-8')
    subprocess.run(['git', '-C', str(ws), 'add', 'hello.txt'], check=True, capture_output=True)
    subprocess.run(['git', '-C', str(ws), 'commit', '-m', 'init'], check=True, capture_output=True)
    # Modify the file (creates a working-tree change)
    target.write_text('line1\nline2\nline3\n', encoding='utf-8')

    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/diff?path=hello.txt', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['status'] == 'modified'
    assert '@@' in body['diff']


def test_file_diff_rejects_path_traversal(setup):
    """GET /sessions/:id/diff with a path that escapes the workspace returns 400."""
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wstravdiff'
    ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/diff?path=../../etc/passwd', headers=dev_h)
    assert resp.status_code == 400
    assert resp.get_json()['code'] == 'BAD_PATH'


def test_file_diff_missing_path_returns_400_path_required(setup):
    """GET /sessions/:id/diff with no ?path= query param returns 400 PATH_REQUIRED."""
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsnopathparam'
    ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active', str(ws))
    resp = client.get('/ai/chat/sessions/sess_x/diff', headers=dev_h)
    assert resp.status_code == 400
    assert resp.get_json()['code'] == 'PATH_REQUIRED'


def test_send_message_starts_persist_listener(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsmsg'; ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_42', 'active', str(ws))
    with patch('routes.ai_chat.ensure_listener') as ens, \
         patch('routes.ai_chat.OpenCodeClient'):
        resp = client.post('/ai/chat/sessions/sess_x/messages',
                           json={'content': 'hi'}, headers=dev_h)
    assert resp.status_code == 202
    ens.assert_called_once()
    assert ens.call_args[0][0] == 'sess_x'
    assert ens.call_args[0][1] == 'oc_42'
    assert ens.call_args[0][2] == str(ws)


def test_run_command_starts_persist_listener(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wscmd'; ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_42', 'active', str(ws))
    with patch('routes.ai_chat.ensure_listener') as ens, \
         patch('routes.ai_chat.OpenCodeClient'):
        resp = client.post('/ai/chat/sessions/sess_x/command',
                           json={'command': 'help', 'arguments': ''}, headers=dev_h)
    assert resp.status_code == 202
    ens.assert_called_once()
    assert ens.call_args[0][0] == 'sess_x'
    assert ens.call_args[0][1] == 'oc_42'
    assert ens.call_args[0][2] == str(ws)


def test_delete_session_stops_persist_listener(setup):
    client, cursor, oc, dev_h, _, ws_root = setup
    ws = ws_root / 'wsdel'; ws.mkdir(parents=True, exist_ok=True)
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_42', 'active', str(ws))
    with patch('routes.ai_chat.stop_listener') as stp, \
         patch('routes.ai_chat.OpenCodeClient'), \
         patch('routes.ai_chat.revoke_token'), \
         patch('routes.ai_chat.cleanup_session_workspace'):
        resp = client.delete('/ai/chat/sessions/sess_x', headers=dev_h)
    assert resp.status_code == 200
    stp.assert_called_once_with('sess_x')


def test_list_agents_filters_internal_and_subagents(setup):
    client, cursor, oc, dev_h, _, _ = setup
    oc.list_agents.return_value = [
        {"name": "build", "description": "default", "mode": "primary"},
        {"name": "plan", "description": "no edits", "mode": "primary"},
        {"name": "compaction", "description": "", "mode": "primary"},
        {"name": "title", "description": "", "mode": "primary"},
        {"name": "summary", "description": "", "mode": "primary"},
        {"name": "general", "description": "subagent", "mode": "subagent"},
        {"name": "explore", "description": "subagent", "mode": "subagent"},
    ]
    resp = client.get('/ai/chat/agents', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    names = [a['name'] for a in body['agents']]
    assert names == ['build', 'plan']
    assert body['default'] == 'build'


def test_list_agents_degrades_on_opencode_error(setup):
    client, cursor, oc, dev_h, _, _ = setup
    oc.list_agents.side_effect = Exception('boom')
    resp = client.get('/ai/chat/agents', headers=dev_h)
    assert resp.status_code == 502
    body = resp.get_json()
    assert body['agents'] == []
    assert body['subagents'] == []
    assert body['default'] is None


def test_send_message_passes_body_agent_to_opencode(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': 'hi', 'attachments': [], 'agent': 'plan'},
        headers=dev_h,
    )
    assert resp.status_code == 202
    _, kwargs = oc.send_prompt_async.call_args
    assert kwargs.get('agent') == 'plan'
    assert resp.get_json().get('agent') == 'plan'


def test_list_agents_returns_subagents_separately(setup):
    client, cursor, oc, dev_h, _, _ = setup
    oc.list_agents.return_value = [
        {"name": "build", "description": "default", "mode": "primary"},
        {"name": "plan", "description": "no edits", "mode": "primary"},
        {"name": "compaction", "description": "", "mode": "primary"},
        {"name": "general", "description": "general subagent", "mode": "subagent"},
        {"name": "explore", "description": "explore subagent", "mode": "subagent"},
    ]
    resp = client.get('/ai/chat/agents', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert [a['name'] for a in body['agents']] == ['build', 'plan']
    assert [a['name'] for a in body['subagents']] == ['general', 'explore']
    assert body['default'] == 'build'


def test_send_message_passes_agent_mentions(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    mentions = [{"name": "general", "value": "@general", "start": 4, "end": 12}]
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': 'ask @general', 'attachments': [], 'agentMentions': mentions},
        headers=dev_h,
    )
    assert resp.status_code == 202
    _, kwargs = oc.send_prompt_async.call_args
    assert kwargs.get('agent_parts') == mentions


def test_send_message_rebuild_replay_prepends_sentinel(setup, monkeypatch):
    """T9-M1 正向哨兵：rebuild 撤销后首次发送（context_replay_pending=TRUE）
    → 历史重放块拼在 prompt 最前，dispatch 给 OC 的 prompt 以哨兵开头。
    fetchone 用 side_effect 按真实读取序逐跳供给（mock 惯性防护）：replay
    检查那一跳必须精确返回 (True,)，不能靠 return_value 惯性碰巧为真。"""
    import routes.ai_chat as rc
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.side_effect = [
        # 会话行（_load_session_for_user 7 列）
        ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws', None, None),
        (True,),          # context_replay_pending 检查（重放分支的唯一入口）
        None,             # undo commit hook 的撤销态读态（无挂起撤销）
    ]
    monkeypatch.setattr(rc, 'render_history_block',
                        lambda sid, exclude_msg_id=None, max_turns=6:
                            '[SENTINEL-REPLAY]')
    resp = client.post('/ai/chat/sessions/sess_x/messages',
                       json={'content': 'hello replay'}, headers=dev_h)
    assert resp.status_code == 202
    args, kwargs = oc.send_prompt_async.call_args
    prompt = kwargs['prompt'] if 'prompt' in kwargs else args[1]
    assert prompt.startswith('[SENTINEL-REPLAY]')        # 重放块在最前
    assert 'hello replay' in prompt
    assert prompt.index('[SENTINEL-REPLAY]') < prompt.index('hello replay')
    # 旗标已清位：发送路径负责关掉重放开关，否则下轮重复重放
    sqls = [c.args[0] for c in cursor.execute.call_args_list]
    assert any('UPDATE ai_chat_sessions' in s
               and 'context_replay_pending = FALSE' in s for s in sqls)


# ── 权限请求（external_directory ask）重水化与应答 ──────────────────────────
# 2026-10-14 实测缺陷链：permission.asked 是命名 SSE 帧，前端漏登记监听 →
# 实时事件被丢弃，气泡只能靠 openSession 的 REST 重水化补出。重水化若只回
# 第一条挂起请求（旧实现 next(...)），并发多个 external_directory 询问时
# 剩下的在 UI 上永不可见 → 回合静默挂死。故重水化必须给出全部匹配项。

def _perm(pid, oc_sid='oc_sess', **over):
    base = {'id': pid, 'sessionID': oc_sid, 'permission': 'external_directory',
            'patterns': ['C:/Windows/*'], 'metadata': {'filepath': 'C:/Windows/win.ini'},
            'always': ['C:/Windows/*']}
    base.update(over)
    return base


def test_get_pending_permission_returns_all_matching_in_items(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.get_messages.return_value = []          # 消息流里没有子代理
    oc.list_permissions.return_value = [
        _perm('per_a'),
        _perm('per_b'),
        _perm('per_other', 'oc_sess_unrelated'),
    ]
    resp = client.get('/ai/chat/sessions/sess_x/pending-permission', headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['data']['id'] == 'per_a'                     # 兼容字段：第一条
    assert [q['id'] for q in body['items']] == ['per_a', 'per_b']
    _, k = oc.list_permissions.call_args
    assert k.get('directory') == '/tmp/ws'


def test_get_pending_permission_none_when_no_match(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.get_messages.return_value = []
    oc.list_permissions.return_value = [_perm('per_other', 'oc_sess_unrelated')]
    resp = client.get('/ai/chat/sessions/sess_x/pending-permission', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json()['data'] is None
    assert resp.get_json()['items'] == []


def test_reply_permission_forwards_choice(setup):
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.list_permissions.return_value = [_perm('per_a')]
    resp = client.post('/ai/chat/sessions/sess_x/permissions/per_a/reply',
                       json={'response': 'once'}, headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json() == {'ok': True}
    a, k = oc.reply_permission.call_args
    assert a[0] == 'per_a' and a[1] == 'once'
    assert k.get('directory') == '/tmp/ws'


def test_reply_permission_not_owned_by_session_404(setup):
    """requestID 属于别的 OpenCode 会话（也不在本会话的子代理清单里）→ 404。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.get_messages.return_value = []
    oc.list_permissions.return_value = [_perm('per_a', 'oc_sess_someone_else')]
    resp = client.post('/ai/chat/sessions/sess_x/permissions/per_a/reply',
                       json={'response': 'once'}, headers=dev_h)
    assert resp.status_code == 404
    assert resp.get_json()['code'] == 'PERMISSION_NOT_FOUND'
    oc.reply_permission.assert_not_called()


def _parent_msgs_with_task(child_sid, agent='general'):
    """父会话消息流里在跑的 task 工具 part（子会话 id + agent 名都在其中）。"""
    return [{'info': {'role': 'assistant', 'id': 'm1'}, 'parts': [
        {'id': 'p1', 'type': 'tool', 'tool': 'task', 'messageID': 'm1',
         'sessionID': 'oc_sess',
         'state': {'status': 'running', 'input': {'subagent_type': agent},
                   'metadata': {'sessionId': child_sid}}},
    ]}]


def test_get_pending_permission_includes_subtask_owned_with_agent(setup):
    """子代理（子会话）的询问阻塞的是父回合（父的 task 工具在等它返回），
    必须随父会话一起浮出来，并标注来源子代理——否则父回合静默挂到看门狗。
    归属判据：子会话 id 出现在父消息流里在跑的 task 工具 part 上（中途也拿得到；
    ai_chat_subtasks 行要到回合结束才落库）。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.get_messages.return_value = _parent_msgs_with_task('oc_child')
    oc.list_permissions.return_value = [
        _perm('per_a'),
        _perm('per_child', 'oc_child'),
        _perm('per_other', 'oc_someone_else'),
    ]
    resp = client.get('/ai/chat/sessions/sess_x/pending-permission', headers=dev_h)
    assert resp.status_code == 200
    items = resp.get_json()['items']
    assert [q['id'] for q in items] == ['per_a', 'per_child']
    assert items[1]['subtaskAgent'] == 'general'


def test_reply_permission_accepts_subtask_owned_request(setup):
    """在 UI 上答子代理的询问要真的能送达 OpenCode（目录同父工作区）。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess', 'active', '/tmp/ws')
    oc.get_messages.return_value = _parent_msgs_with_task('oc_child')
    oc.list_permissions.return_value = [_perm('per_child', 'oc_child')]
    resp = client.post('/ai/chat/sessions/sess_x/permissions/per_child/reply',
                       json={'response': 'once'}, headers=dev_h)
    assert resp.status_code == 200
    a, k = oc.reply_permission.call_args
    assert a[0] == 'per_child' and a[1] == 'once'
    assert k.get('directory') == '/tmp/ws'


# ---------------- 撤销/重做端点（undo-redo spec §2.3） ----------------
def _undo_oc_messages(now_ms):
    """undo-preview / undo 共用的 OC 消息供给。

    锚点吸附规则（ai_revert.resolve_undo_target）：平台 assistant 行
    msg_a1 必须出现在 OC 列表里才能吸附出 oc 目标 msg_o3；files 统计的
    是「OC 目标之后」的 patch part，所以 patch 要挂在目标之后的
    msg_a2 上。created 用当前毫秒——7 天快照窗口（E10）内才保持
    native/full，不会促销成 rebuild。patch 文件名用带目录的相对路径：
    preview 的 files 与落库 file_names 会做 basename 展示安全化（批次 B3），
    断言侧按 basename 形态校验。"""
    return [
        {'info': {'id': 'msg_a1', 'role': 'assistant', 'time': {'created': now_ms}},
         'parts': []},
        {'info': {'id': 'msg_o3', 'role': 'user', 'time': {'created': now_ms}},
         'parts': []},
        {'info': {'id': 'msg_a2', 'role': 'assistant', 'time': {'created': now_ms}},
         'parts': [{'type': 'patch', 'files': [{'file': 'sub/dir/a.txt'}]}]},
    ]


def test_undo_preview_returns_plan(setup):
    """撤销预览：native 计划 + full 文件能力（确认弹窗数据，只读）。"""
    import time
    client, cursor, oc, dev_h, _, _ = setup
    now_ms = int(time.time() * 1000)
    # fetchone 供给序 = 路由实际读取序：会话行 → 撤销上下文（OC/状态/工作区）
    # → 目标消息 seq
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws', None, None),
        ('oc', 'active', '/tmp/ws'),
        (3,),
    ]
    cursor.fetchall.return_value = [
        ('msg_a1', 'assistant', 2), ('msg_u2', 'user', 3),
        ('msg_a2', 'assistant', 4), ('msg_u3', 'user', 5)]
    oc.get_messages.return_value = _undo_oc_messages(now_ms)
    oc.get_project.return_value = {'vcs': 'git', 'worktree': '/tmp/ws'}
    resp = client.get('/ai/chat/sessions/sess_x/undo-preview?messageId=msg_u2',
                      headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    # files 断言 basename 形态（批次 B3）：OC patch 给的是 sub/dir/a.txt，
    # 展示面（预览弹窗/重做横幅）不暴露多级路径，file_count 语义不变
    assert body == {'messageCount': 3, 'files': ['a.txt'],
                    'fileCapability': 'full', 'mode': 'native', 'reason': None}


def test_undo_route_native_ok(setup):
    """撤销落位：OC revert_stage 用吸附出的 user id，响应带撤销态与消息窗口。"""
    import time
    from datetime import datetime, timezone
    client, cursor, oc, dev_h, _, _ = setup
    now_ms = int(time.time() * 1000)
    dt = datetime(2026, 11, 10, tzinfo=timezone.utc)
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws', None, None),
        ('oc', 'active', '/tmp/ws'),
        (3,),
        ('native', 'oc', 'msg_o3', 3, 2, 1, ['a.txt'], dt, None),   # 提交后读态
    ]
    cursor.fetchall.side_effect = [
        [('msg_a1', 'assistant', 2), ('msg_u2', 'user', 3),
         ('msg_a2', 'assistant', 4), ('msg_u3', 'user', 5)],  # 平台行（锚点解析）
        [('msg_a1', 'assistant', [], dt, None, 2, None),      # message window
         ('msg_u0', 'user', [], dt, None, 1, None)],          # （补一行：非平凡窗）
    ]
    oc.get_messages.return_value = _undo_oc_messages(now_ms)
    oc.get_project.return_value = {'vcs': 'git', 'worktree': '/tmp/ws'}
    oc.revert_stage.return_value = {'id': 'oc', 'revert': {'messageID': 'msg_o3'}}
    resp = client.post('/ai/chat/sessions/sess_x/undo',
                       json={'messageId': 'msg_u2'}, headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['revert']['mode'] == 'native'
    assert body['revert']['ocMessageId'] == 'msg_o3'
    # 窗口 ASC（seq 时序正序）：补一行后首行是更早的 msg_u0，锚轮 msg_a1 在末尾
    assert [m['id'] for m in body['messages']] == ['msg_u0', 'msg_a1']
    # hasMore（批次 B1）：窗口 2 条 < limit+1 → 没有更早历史，前端据此
    # 校正「加载更早」分页游标
    assert body['hasMore'] is False
    oc.revert_stage.assert_called_once()


def test_undo_response_has_more_true_when_history_overflows(setup):
    """hasMore 语义（批次 B1）：mock 窗口塞满 limit+1 条 → 响应带
    hasMore=True 且 messages 裁到 limit（与 GET /messages 默认分支同形）。"""
    import time
    from datetime import datetime, timezone
    client, cursor, oc, dev_h, _, _ = setup
    now_ms = int(time.time() * 1000)
    dt = datetime(2026, 11, 10, tzinfo=timezone.utc)
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws', None, None),
        ('oc', 'active', '/tmp/ws'),
        (3,),
        ('native', 'oc', 'msg_o3', 3, 2, 1, ['a.txt'], dt, None),   # 提交后读态
    ]
    cursor.fetchall.side_effect = [
        [('msg_a1', 'assistant', 2), ('msg_u2', 'user', 3),
         ('msg_a2', 'assistant', 4), ('msg_u3', 'user', 5)],        # 平台行
        [(f'm{i}', 'assistant', [], dt, None, i, None) for i in range(202)],
    ]
    oc.get_messages.return_value = _undo_oc_messages(now_ms)
    oc.get_project.return_value = {'vcs': 'git', 'worktree': '/tmp/ws'}
    oc.revert_stage.return_value = {'id': 'oc', 'revert': {'messageID': 'msg_o3'}}
    resp = client.post('/ai/chat/sessions/sess_x/undo',
                       json={'messageId': 'msg_u2'}, headers=dev_h)
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['hasMore'] is True
    assert len(body['messages']) == 200


def test_undo_route_busy_409(setup, monkeypatch):
    """回合进行中（持久化监听器活着）→ 409 SESSION_BUSY，什么都没改。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'active',
                                    '/tmp/ws', None, None)
    monkeypatch.setattr('utils.chat_persist.has_listener', lambda sid: True)
    resp = client.post('/ai/chat/sessions/sess_x/undo',
                       json={'messageId': 'msg_u2'}, headers=dev_h)
    assert resp.status_code == 409
    assert resp.get_json()['error']['code'] == 'SESSION_BUSY'


def test_undo_route_batch_child_409(setup):
    """批任务子会话由后台执行器独家驱动 → 路由层先挡（不进编排器）。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc', 'running',
                                    '/tmp/ws', 'batch_1', None)
    resp = client.post('/ai/chat/sessions/sess_x/undo',
                       json={'messageId': 'msg_u2'}, headers=dev_h)
    assert resp.status_code == 409
    assert resp.get_json()['error']['code'] == 'BATCH_SESSION_CONTROLLED'


def test_redo_route_nothing_to_redo(setup):
    """无撤销状态行 → 409 NOTHING_TO_REDO。"""
    client, cursor, oc, dev_h, _, _ = setup
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws', None, None),
        ('oc', 'active', '/tmp/ws'),
        None,
    ]
    resp = client.post('/ai/chat/sessions/sess_x/redo', headers=dev_h)
    assert resp.status_code == 409
    assert resp.get_json()['error']['code'] == 'NOTHING_TO_REDO'


def test_messages_response_carries_revert_state(setup):
    """GET /messages 响应携带撤销态（读态复用编排器 get_revert_state，
    与 SSE session.revert 广播同键名，含 ocMessageId）。"""
    from datetime import datetime, timezone
    client, cursor, oc, dev_h, _, _ = setup
    dt = datetime(2026, 11, 10, tzinfo=timezone.utc)
    # fetchone 供给序 = 路由实际读取序：会话行 → revert 状态行（fetchall
    # 只被消息窗口消费一次）
    cursor.fetchone.side_effect = [
        ('sess_x', 'user-1', 'oc', 'active', '/tmp/ws', None, None),
        ('native', 'oc', 'msg_o3', 3, 2, 1, ['a.txt'], dt, None),
    ]
    cursor.fetchall.return_value = [
        ('msg_a1', 'assistant', [], dt, None, 2, None)]
    resp = client.get('/ai/chat/sessions/sess_x/messages', headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json()['revert']['ocMessageId'] == 'msg_o3'


# ---------------------------------------------------------------------------
# OC2 适配阶段二接线：create 即钉栈（oc_runtime 列）
# ---------------------------------------------------------------------------

def test_create_session_stamps_oc_runtime_v1_default(setup):
    """默认灰度开关（'v1'）下新建会话落列 'v1'——存量行为不变。"""
    client, cursor, oc, dev_h, _, _ = setup
    resp = client.post('/ai/chat/sessions', json={}, headers=dev_h)
    assert resp.status_code == 201
    stamps = [(c.args[0], c.args[1] if len(c.args) > 1 else ())
              for c in cursor.execute.call_args_list
              if 'oc_runtime' in (c.args[0] if c.args else '')]
    assert stamps, 'INSERT 必须显式写 oc_runtime 列'
    assert any('v1' in [str(p) for p in params] for _, params in stamps)


def test_create_session_stamps_oc_runtime_v2_when_configured(setup):
    """灰度开关翻到 'v2'：新会话落列 'v2'，且 create 打到 v2 栈 client
    （fixture 已把 registry.runtime_for 钉到 _RuntimeStub——这里换回
    client_v2 实例以证明栈选择生效）。"""
    client, cursor, oc, dev_h, _, _ = setup
    from utils.opencode_client_v2 import OpenCodeClientV2
    v2_client = OpenCodeClientV2('http://127.0.0.1:4196')
    # create_session 打成实例桩（真方法会打到隔离 V2 实例——这里只验栈选择）
    v2_client.create_session = MagicMock(return_value='oc_v2_smoke')
    with patch('utils.runtime.registry.default_kind', return_value='v2'), \
            patch('utils.runtime.registry.runtime_for',
                  return_value=MagicMock(get_client=lambda: v2_client)):
        resp = client.post('/ai/chat/sessions', json={}, headers=dev_h)
    assert resp.status_code == 201
    stamps = [(c.args[0], c.args[1] if len(c.args) > 1 else ())
              for c in cursor.execute.call_args_list
              if 'oc_runtime' in (c.args[0] if c.args else '')]
    assert stamps, 'INSERT 必须显式写 oc_runtime 列'
    assert any('v2' in [str(p) for p in params] for _, params in stamps)
    v2_client.create_session.assert_called_once()


def test_registry_routes_v2_session_to_client_v2():
    """会话栈→client 类联动：'v2' 返回 client_v2，'v1' 返回 V1 client。
    （不用 setup fixture——它把 registry.runtime_for 钉到了桩，本例要真
    registry 的栈→实例路由。）"""
    from utils.runtime import registry
    from utils.opencode_client import OpenCodeClient
    from utils.opencode_client_v2 import OpenCodeClientV2
    # fail-closed 语义细节在 test_runtime_registry 已全覆盖；此处验证
    # registry 的栈→实例路由函数与 runtime 注册表的联动。
    with patch('utils.runtime.registry.session_runtime_kind',
               return_value='v2'):
        assert isinstance(registry.client_for_session('s'), OpenCodeClientV2)
    with patch('utils.runtime.registry.session_runtime_kind',
               return_value='v1'):
        assert isinstance(registry.client_for_session('s'), OpenCodeClient)


def test_send_message_auto_titles_default_session(setup):
    """首条用户输入落库时，仍叫「新会话」的普通会话应自动改名（用户改过则不动，
    条件写在 SQL WHERE 里）。"""
    client, cursor, _oc, dev_h, *_ = setup
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active', '/tmp/ws')
    resp = client.post(
        '/ai/chat/sessions/sess_x/messages',
        json={'content': '  批量导出\n巡检记录  '},
        headers=dev_h,
    )
    assert resp.status_code == 202
    updates = [
        c.args for c in cursor.execute.call_args_list
        if 'UPDATE ai_chat_sessions SET title' in c.args[0]
    ]
    assert updates, 'default-title session should get an auto title update'
    # 单行化后的首条输入 + 会话 id；是否真的覆盖由 SQL 的 title='新会话' 条件保证
    assert updates[0][1] == ('批量导出 巡检记录', 'sess_x')


def test_auto_session_title_helper_normalizes_and_falls_back():
    from routes.ai_chat import _auto_session_title

    assert _auto_session_title('  第一行\n第二行\t ') == '第一行 第二行'
    assert len(_auto_session_title('x' * 800)) == 500
    assert _auto_session_title('', ['/tmp/ws/uploads/需求.docx']) == '需求.docx'
    assert _auto_session_title('', None) == ''


def test_create_session_oc_failure_cleans_orphan_row_and_workspace(setup):
    """OC 创建失败不得留下 opencode_session_id=NULL 的孤儿会话行。

    生产现象：孤儿会话被点开时，pending-question/permission 的辅助扫描会拿
    None 拼 /session/None/message，OC 回 500 + ERROR 栈。创建失败即回滚。"""
    from utils.workspace import session_path
    client, cursor, oc, dev_h, _, ws_root = setup
    oc.create_session.side_effect = RuntimeError('oc serve down')

    resp = client.post('/ai/chat/sessions', json={}, headers=dev_h)
    assert resp.status_code == 502
    body = resp.get_json()
    assert body['code'] == 'OPENCODE_SESSION_CREATE_FAILED'
    assert body['retryable'] is True

    inserts = [c for c in cursor.execute.call_args_list
               if 'INSERT INTO ai_chat_sessions' in str(c.args[0])]
    assert inserts, '应先插入会话行再调 OC'
    sid = inserts[0].args[1][0]
    sqls = [str(c.args[0]) for c in cursor.execute.call_args_list]
    assert any('DELETE FROM ai_chat_sessions' in s for s in sqls), '失败后应删除孤儿行'
    assert not session_path(str(ws_root), 'user-1', sid).exists(), '工作区应被清理'


def test_child_session_agents_skips_missing_opencode_id():
    """无 OC id 的会话不发起 /session/None/message（生产 ERROR 的直接根因）。"""
    from unittest.mock import MagicMock
    from routes.ai_chat import _child_session_agents, _midturn_snapshot_events

    c = MagicMock()
    sess = ('sess_x', 'user-1', None, 'active', '/tmp/ws', None, None)
    assert _child_session_agents(c, sess) == {}
    c.get_messages.assert_not_called()

    # 有 id 时照常读取（行为不回归）
    c.get_messages.return_value = []
    sess2 = ('sess_x', 'user-1', 'oc_1', 'active', '/tmp/ws', None, None)
    assert _child_session_agents(c, sess2) == {}
    c.get_messages.assert_called_once_with('oc_1', directory='/tmp/ws')

    # 中途快照爆发同样跳过（SSE 打开无 OC 会话时不再打 None）
    c.reset_mock()
    assert _midturn_snapshot_events(c, None, '/tmp/ws') == []
    c.get_messages.assert_not_called()

"""回合前凭据对齐的两个入口：交互发送（send_message）与批任务派发（_run_one）。

外部 MCP 请求头凭据刷新之后，任意一个会话都可能带着旧值轮到发言。两个发送
入口都必须在**回合边界**先调用 utils.mcp_credentials.ensure_session_mcp_fresh
（文件 + 运行时推送成对），并且它是旁路：失败不能挡住发送。

fixture 说明：交互入口的 setup 复制自 test_ai_chat_image_send.py:34（该 harness
的既有复制惯例，见其文件头）；批任务入口沿用 test_batch_standalone_prompt_retry.py
的直呼 _run_one 写法（真库行 + OC 门面打桩）。
"""
import os
import sys
import uuid
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

# 必须先于任何 db.get_db 打补丁完成 app 导入（启动迁移对真测试库跑一次，
# 之后 fixture 内的 from app import app 走模块缓存）——见 test_ai_chat_image_send.py 文件头。
from app import app  # noqa: F401,E402
from auth import create_token  # noqa: E402

_DONE_MSG = {'role': 'assistant', 'finished': True, 'finish': 'stop',
             'running_tool': False,
             'content': [{'type': 'text', 'text': 'done'}], 'id': 'm1',
             'error': None}


# ---------------------------------------------------------------- 交互入口
def _make_mock_db(mock_conn):
    @contextmanager
    def fake_get_db():
        yield mock_conn
    return fake_get_db


class _RuntimeStub:
    def __init__(self, client):
        self._client = client

    def get_client(self):
        return self._client

    def subscribe_events(self, directory='', read_timeout=None):
        return self._client.subscribe_events(directory=directory,
                                             read_timeout=read_timeout)

    def get_messages(self, opencode_session_id, directory=''):
        return self._client.get_messages(opencode_session_id, directory=directory)


@pytest.fixture
def chat(mock_conn, mock_cursor, tmp_path):
    fake_db = _make_mock_db(mock_conn)
    fake_client = MagicMock()
    patches = [
        patch('db.get_db', fake_db),
        patch('db.pool', MagicMock()),
        patch('routes.ai_chat.get_db', fake_db),
        patch('utils.session_token.get_db', fake_db),
        patch('utils.chat_persist.get_db', fake_db),
        patch('routes.ai_chat.OpenCodeClient', return_value=fake_client),
        patch('routes.ai_chat.get_runtime', lambda: _RuntimeStub(fake_client)),
        patch('utils.runtime.registry.client_for_session', lambda sid: fake_client),
        patch('utils.runtime.registry.client_for_oc_id', lambda oc_sid: fake_client),
        patch('utils.runtime.registry.client_for_default', lambda: fake_client),
        patch('utils.runtime.registry.runtime_for', lambda kind: _RuntimeStub(fake_client)),
        patch('config.AI_WORKSPACE_ROOT', str(tmp_path)),
        patch('routes.ai_chat.AI_WORKSPACE_ROOT', str(tmp_path)),
    ]
    for p in patches:
        p.start()
    from utils import chat_persist
    chat_persist._listeners.clear()
    from app import app as flask_app
    flask_app.config['TESTING'] = True
    headers = {'Authorization': 'Bearer ' + create_token(
        {'id': 'user-1', 'username': 'dev', 'role': 'developer'})}
    yield flask_app.test_client(), mock_cursor, fake_client, headers, tmp_path
    for p in patches:
        p.stop()


def _send(client, headers, content='你好'):
    return client.post('/ai/chat/sessions/sess_x/messages', json={'content': content},
                       headers=headers)


def test_send_message_aligns_managed_credentials_before_dispatch(chat):
    client, cursor, oc, headers, tmp_path = chat
    ws = tmp_path / 'ws'
    ws.mkdir()
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active',
                                    str(ws), None, None)
    import utils.mcp_credentials as mc
    aligns = []
    sends = []

    def _align(session_id, workspace_path):
        aligns.append((session_id, workspace_path))
        return []
    with patch.object(mc, 'ensure_session_mcp_fresh', side_effect=_align), \
            patch.object(oc, 'send_prompt_async', side_effect=lambda *a, **k: sends.append(k)):
        resp = _send(client, headers)
    assert resp.status_code == 202
    assert aligns == [('sess_x', str(ws))]
    assert len(sends) == 1                          # 对齐先于派发，且派发照常发生
    assert sends[0]['directory'] == str(ws)


def test_send_message_alignment_failure_never_blocks_send(chat):
    client, cursor, oc, headers, tmp_path = chat
    ws = tmp_path / 'ws2'
    ws.mkdir()
    cursor.fetchone.return_value = ('sess_x', 'user-1', 'oc_sess_42', 'active',
                                    str(ws), None, None)
    import utils.mcp_credentials as mc
    with patch.object(mc, 'ensure_session_mcp_fresh', side_effect=RuntimeError('db down')):
        resp = _send(client, headers)
    assert resp.status_code == 202
    assert oc.send_prompt_async.called


# ---------------------------------------------------------------- 批任务入口
@pytest.fixture
def user_id(db_conn):
    uid = str(uuid.uuid4())
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name, role) "
            "VALUES (%s, %s, %s, %s, 'developer')",
            (uid, f'mc_user_{uid[:8]}', 'x', f'MC User {uid[:8]}'))
    db_conn.commit()
    yield uid
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_chat_messages WHERE session_id IN "
                    "(SELECT id FROM ai_chat_sessions WHERE user_id = %s)", (uid,))
        cur.execute("DELETE FROM ai_chat_sessions WHERE user_id = %s", (uid,))
        cur.execute("DELETE FROM users WHERE id = %s", (uid,))
    db_conn.commit()


@pytest.fixture(autouse=True)
def _no_memory(monkeypatch):
    import utils.memory as mem
    monkeypatch.setattr(mem, 'search_memory', lambda *a, **k: [])
    monkeypatch.setattr(mem, 'render_memory_block', lambda hits: '')
    monkeypatch.setattr(mem, 'add_memory_text', lambda *a, **k: False)


def test_batch_dispatch_aligns_managed_credentials_before_send(db_conn, user_id,
                                                                monkeypatch, tmp_path):
    import utils.batch_engine as eng
    import utils.mcp_credentials as mc
    sid = str(uuid.uuid4())
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ai_chat_sessions (id, user_id, status, continue_prompt, "
            "opencode_session_id, workspace_path) "
            "VALUES (%s, %s, 'running', %s, 'oc-existing', %s)",
            (sid, user_id, '帮我总结', str(tmp_path)))
    db_conn.commit()
    order = []
    monkeypatch.setattr(mc, 'ensure_session_mcp_fresh',
                        lambda session_id, workspace_path: order.append(
                            ('align', session_id, workspace_path)) or [])
    monkeypatch.setattr(eng, 'opencode_client', type('F', (), {
        'send_message': staticmethod(lambda oc, prompt, directory='', agent=None,
                                     model=None, **k: order.append(('send', directory))),
        'list_messages': staticmethod(lambda oc, directory='': [_DONE_MSG]),
    })())
    worker = eng.BatchWorker()
    worker.SESSION_TIMEOUT_SEC = 0
    worker.STALL_TIMEOUT_SEC = 60
    worker.QUESTION_CHECK_INTERVAL = 999

    worker._run_one({'id': sid, 'user_id': user_id, 'batch_id': None,
                     'batch_input_file': None, 'input_files': None,
                     'scan_task_id': None, 'opencode_session_id': 'oc-existing',
                     'workspace_path': str(tmp_path), 'continue_prompt': '帮我总结',
                     'agent': '', 'model': '', 'fencing_token': 0})

    assert order[:2] == [('align', sid, str(tmp_path)), ('send', str(tmp_path))]


def test_batch_dispatch_alignment_failure_never_blocks_send(db_conn, user_id,
                                                             monkeypatch, tmp_path):
    import utils.batch_engine as eng
    import utils.mcp_credentials as mc
    sid = str(uuid.uuid4())
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ai_chat_sessions (id, user_id, status, continue_prompt, "
            "opencode_session_id, workspace_path) "
            "VALUES (%s, %s, 'running', %s, 'oc-existing', %s)",
            (sid, user_id, '帮我总结', str(tmp_path)))
    db_conn.commit()
    sent = []

    def _boom(session_id, workspace_path):
        raise RuntimeError('db down')
    monkeypatch.setattr(mc, 'ensure_session_mcp_fresh', _boom)
    monkeypatch.setattr(eng, 'opencode_client', type('F', (), {
        'send_message': staticmethod(lambda oc, prompt, directory='', **k: sent.append(prompt)),
        'list_messages': staticmethod(lambda oc, directory='': [_DONE_MSG]),
    })())
    worker = eng.BatchWorker()
    worker.SESSION_TIMEOUT_SEC = 0
    worker.STALL_TIMEOUT_SEC = 60
    worker.QUESTION_CHECK_INTERVAL = 999

    worker._run_one({'id': sid, 'user_id': user_id, 'batch_id': None,
                     'batch_input_file': None, 'input_files': None,
                     'scan_task_id': None, 'opencode_session_id': 'oc-existing',
                     'workspace_path': str(tmp_path), 'continue_prompt': '帮我总结',
                     'agent': '', 'model': '', 'fencing_token': 0})

    assert sent                                       # 对齐抛错也照常派发

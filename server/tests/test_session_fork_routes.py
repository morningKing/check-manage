"""routes/ai_chat 分叉端点用例（守卫 / 202 异步 / 轮询 / 列表血缘）。"""
import sys
import os
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from auth import create_token  # noqa: E402
from app import app  # noqa: E402,F401  （boot 迁移先于 mock 补丁，见 test_routes_ai_chat 注释）


@contextmanager
def _fake_get_db(conn):
    yield conn


@pytest.fixture
def setup(mock_conn, mock_cursor):
    patches = [
        patch('db.get_db', lambda: _fake_get_db(mock_conn)),
        patch('db.pool', MagicMock()),
        patch('routes.ai_chat.get_db', lambda: _fake_get_db(mock_conn)),
        patch('utils.session_token.get_db', lambda: _fake_get_db(mock_conn)),
        patch('utils.chat_persist.get_db', lambda: _fake_get_db(mock_conn)),
        patch('routes.ai_chat.has_listener', lambda sid: False),
        patch('routes.ai_chat.log_operation', MagicMock()),
        patch('routes.ai_chat._maybe_bucket_legacy_sessions', MagicMock()),
    ]
    for p in patches:
        p.start()
    app.config['TESTING'] = True
    dev_h = {'Authorization': 'Bearer ' + create_token(
        {'id': 'user-1', 'username': 'dev', 'role': 'developer'})}
    yield app.test_client(), mock_cursor, dev_h
    for p in reversed(patches):
        p.stop()


def _session(sid='sess_x', status='active', batch=None, orch=None):
    return (sid, 'user-1', 'oc_sess_42', status, 'C:/tmp/ws', batch, orch)


def test_fork_returns_202_with_job(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session()
    with patch('routes.ai_chat.session_fork.start_fork',
               return_value={'jobId': 'fork_abc', 'status': 'running',
                             'phase': 'copying'}) as sf:
        resp = client.post('/ai/chat/sessions/sess_x/fork',
                           json={'messageId': 'msg_1'}, headers=dev_h)
    assert resp.status_code == 202
    assert resp.get_json() == {'jobId': 'fork_abc', 'status': 'running',
                               'phase': 'copying'}
    assert sf.call_args[0][:2] == ('sess_x', 'msg_1')


def test_fork_job_id_is_mapped_in_response(setup):
    """jobId 顶层返回（前端轮询游标）。"""
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session()
    with patch('routes.ai_chat.session_fork.start_fork',
               return_value={'jobId': 'fork_zzz', 'status': 'running',
                             'phase': 'copying'}):
        resp = client.post('/ai/chat/sessions/sess_x/fork',
                           json={'messageId': 'msg_1'}, headers=dev_h)
    assert resp.get_json()['jobId'] == 'fork_zzz'


def test_fork_missing_message_id_400(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session()
    resp = client.post('/ai/chat/sessions/sess_x/fork', json={},
                       headers=dev_h)
    assert resp.status_code == 400
    assert resp.get_json()['code'] == 'MESSAGE_REQUIRED'


def test_fork_unknown_session_404(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = None
    resp = client.post('/ai/chat/sessions/sess_x/fork',
                       json={'messageId': 'msg_1'}, headers=dev_h)
    assert resp.status_code == 404


def test_fork_deleted_session_409(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session(status='deleted')
    resp = client.post('/ai/chat/sessions/sess_x/fork',
                       json={'messageId': 'msg_1'}, headers=dev_h)
    assert resp.status_code == 409


def test_fork_batch_session_409(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session(status='running', batch='batch_1')
    resp = client.post('/ai/chat/sessions/sess_x/fork',
                       json={'messageId': 'msg_1'}, headers=dev_h)
    assert resp.status_code == 409


def test_fork_streaming_session_409(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session()
    with patch('routes.ai_chat.has_listener', lambda sid: True):
        resp = client.post('/ai/chat/sessions/sess_x/fork',
                           json={'messageId': 'msg_1'}, headers=dev_h)
    assert resp.status_code == 409
    assert resp.get_json()['error']['code'] == 'SESSION_BUSY'


def test_fork_structured_error_from_core(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session()
    from utils.session_fork import ForkError
    err = ForkError('FORK_IN_PROGRESS', '已有分叉任务进行中', status=409)
    with patch('routes.ai_chat.session_fork.start_fork', side_effect=err):
        resp = client.post('/ai/chat/sessions/sess_x/fork',
                           json={'messageId': 'msg_1'}, headers=dev_h)
    assert resp.status_code == 409
    assert resp.get_json()['error']['code'] == 'FORK_IN_PROGRESS'


def test_fork_job_status_ok(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session()
    view = {'jobId': 'fork_abc', 'status': 'done', 'phase': 'finalizing',
            'newSessionId': 'sess_new', 'title': '源会话（分叉）',
            'mode': 'native'}
    with patch('routes.ai_chat.session_fork.get_job_view',
               return_value=view) as gj:
        resp = client.get('/ai/chat/sessions/sess_x/fork-jobs/fork_abc',
                          headers=dev_h)
    assert resp.status_code == 200
    assert resp.get_json()['newSessionId'] == 'sess_new'
    assert gj.call_args[0] == ('sess_x', 'fork_abc')


def test_fork_job_status_404(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = _session()
    with patch('routes.ai_chat.session_fork.get_job_view', return_value=None):
        resp = client.get('/ai/chat/sessions/sess_x/fork-jobs/nope',
                          headers=dev_h)
    assert resp.status_code == 404


def test_fork_job_status_other_users_session_404(setup):
    client, cur, dev_h = setup
    cur.fetchone.return_value = None
    resp = client.get('/ai/chat/sessions/sess_other/fork-jobs/fork_abc',
                      headers=dev_h)
    assert resp.status_code == 404


def test_list_sessions_exposes_fork_lineage(setup):
    client, cur, dev_h = setup
    sessions = [
        # id, title, last_active, batch_id, batch_input_file, status,
        # group_id, pinned_at, permission_mode, parent_id, parent_title, from_msg
        ('sess_new', '源会话（分叉）', None, None, None, 'active', None, None,
         'ask', 'sess_src', '源会话', 'msg_a2'),
        ('sess_plain', '普通会话', None, None, None, 'active', None, None,
         'ask', None, None, None),
    ]
    cur.fetchall.side_effect = [sessions, [], []]
    resp = client.get('/ai/chat/sessions', headers=dev_h)
    assert resp.status_code == 200
    rows = resp.get_json()['sessions']
    assert rows[0]['parentSessionId'] == 'sess_src'
    assert rows[0]['parentTitle'] == '源会话'
    assert rows[0]['forkedFromMessageId'] == 'msg_a2'
    assert rows[1]['parentSessionId'] is None

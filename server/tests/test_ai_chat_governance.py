"""Tests for AI chat session governance: close + reopen endpoints."""

import sys
import os
import pytest
from unittest.mock import patch, MagicMock
from contextlib import contextmanager

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from auth import create_token


def _db(rows):
    """Create a fake get_db context manager returning a connection whose cursor
    yields the given rows from fetchone (in order)."""
    conn = MagicMock()
    cur = MagicMock()
    cur.fetchone.side_effect = list(rows)
    conn.cursor.return_value = cur

    @contextmanager
    def fake():
        yield conn

    return fake, cur


def _client():
    from app import app
    app.config['TESTING'] = True
    return app.test_client()


def _h(uid='u1', role='developer'):
    return {'Authorization': 'Bearer ' + create_token({'id': uid, 'username': uid, 'role': role})}


def test_close_sets_status_and_audits():
    import routes.ai_chat as ac
    # _load_session_for_user does: fetchone (SELECT row), then UPDATE last_active_at (no fetch)
    # close_session does: UPDATE status (no fetch)
    fake, cur = _db([('s1', 'u1', 'oc1', 'active', '/ws')])
    with patch.object(ac, 'get_db', fake), \
         patch.object(ac, 'stop_listener') as stop, \
         patch.object(ac, 'log_operation') as logop:
        r = _client().post('/ai/chat/sessions/s1/close', headers=_h())
    assert r.status_code == 200
    # Verify the UPDATE set status to closed
    sql_calls = [str(c.args[0]) for c in cur.execute.call_args_list if c.args]
    assert any("status='closed'" in s or "status = 'closed'" in s for s in sql_calls)
    stop.assert_called_once_with('s1')
    logop.assert_called_once()
    assert logop.call_args.args[1] == 'ai_chat_session'  # target_type


def test_close_others_session_404():
    import routes.ai_chat as ac
    # _load_session_for_user returns None for non-owner
    fake, cur = _db([None])
    with patch.object(ac, 'get_db', fake):
        r = _client().post('/ai/chat/sessions/sX/close', headers=_h())
    assert r.status_code == 404


def test_reopen_closed_to_active():
    import routes.ai_chat as ac
    fake, cur = _db([('s1', 'u1', 'oc1', 'closed', '/ws')])
    with patch.object(ac, 'get_db', fake), patch.object(ac, 'log_operation'):
        r = _client().post('/ai/chat/sessions/s1/reopen', headers=_h())
    assert r.status_code == 200
    sql_calls = [str(c.args[0]) for c in cur.execute.call_args_list if c.args]
    assert any("status = 'active'" in s for s in sql_calls)


def test_reopen_archived_forbidden():
    import routes.ai_chat as ac
    fake, cur = _db([('s1', 'u1', 'oc1', 'archived', '/ws')])
    with patch.object(ac, 'get_db', fake):
        r = _client().post('/ai/chat/sessions/s1/reopen', headers=_h())
    assert r.status_code == 403


def test_close_archived_forbidden():
    import routes.ai_chat as ac
    fake, cur = _db([('s1', 'u1', 'oc1', 'archived', '/ws')])
    with patch.object(ac, 'get_db', fake), patch.object(ac, 'stop_listener'):
        r = _client().post('/ai/chat/sessions/s1/close', headers=_h())
    assert r.status_code == 409


def test_reopen_deleted_forbidden():
    import routes.ai_chat as ac
    fake, cur = _db([('s1', 'u1', 'oc1', 'deleted', '/ws')])
    with patch.object(ac, 'get_db', fake):
        r = _client().post('/ai/chat/sessions/s1/reopen', headers=_h())
    assert r.status_code == 409


def test_delete_session_marks_deleted_and_audits():
    import routes.ai_chat as ac
    fake, cur = _db([('s1', 'u1', 'oc1', 'active', '/ws')])  # _load_session_for_user row
    with patch.object(ac, 'get_db', fake), \
         patch.object(ac, 'stop_listener'), \
         patch.object(ac, 'revoke_token') as revoke, \
         patch.object(ac, 'cleanup_session_workspace'), \
         patch.object(ac, 'OpenCodeClient'), \
         patch.object(ac, 'log_operation') as logop:
        r = _client().delete('/ai/chat/sessions/s1', headers=_h())
    assert r.status_code == 200
    assert any("status = 'deleted'" in str(c.args[0]) for c in cur.execute.call_args_list)
    revoke.assert_called_once_with('s1')
    logop.assert_called_once()
    assert logop.call_args.args[:2] == ('delete', 'ai_chat_session')


def test_delete_others_session_404():
    import routes.ai_chat as ac
    fake, cur = _db([None])  # _load_session_for_user returns None for non-owner
    with patch.object(ac, 'get_db', fake):
        r = _client().delete('/ai/chat/sessions/sX', headers=_h())
    assert r.status_code == 404


def test_clear_session_resets_messages_workspace_and_opencode():
    """清空会话：删历史 + 清空并重建工作区 + 新建 OpenCode 会话；会话留在列表里
    (status='active')，可立即继续使用。"""
    import routes.ai_chat as ac
    fake, cur = _db([('s1', 'u1', 'oc_old', 'active', '/ws')])  # _load_session_for_user row
    oc_client = MagicMock()
    oc_client.create_session.return_value = 'oc_new'
    with patch.object(ac, 'get_db', fake), \
         patch.object(ac, 'stop_listener') as stop, \
         patch.object(ac, '_oc_client', lambda sid: oc_client), \
         patch.object(ac, 'cleanup_session_workspace') as cleanup, \
         patch.object(ac, 'create_session_workspace', return_value='/ws') as recreate, \
         patch.object(ac, 'write_opencode_config'), \
         patch.object(ac, 'generate_token', return_value='tok_new'), \
         patch.object(ac, 'log_operation') as logop:
        r = _client().post('/ai/chat/sessions/s1/clear', headers=_h())
    assert r.status_code == 200
    assert r.get_json()['status'] == 'active'
    stop.assert_called_once_with('s1')
    cleanup.assert_called_once()            # workspace wiped
    recreate.assert_called_once()           # scaffold rebuilt
    oc_client.delete_session.assert_called_once_with('oc_old')  # old context dropped
    oc_client.create_session.assert_called_once()               # fresh context
    sql = ' '.join(str(c.args[0]) for c in cur.execute.call_args_list)
    assert 'DELETE FROM ai_chat_messages' in sql                # history cleared
    assert 'oc_new' in str([c.args for c in cur.execute.call_args_list])  # rebound
    logop.assert_called_once()
    assert logop.call_args.args[:2] == ('update', 'ai_chat_session')


def test_clear_session_deletes_subtasks():
    """clear 是原地重置、不删会话行本身——子代理数据必须跟着清，否则留下一批
    没有任何消息引用得到的孤儿数据（ai_chat_subtask_messages 靠 FK CASCADE
    跟着走，这里只需断言 ai_chat_subtasks 的 DELETE 语句被发出）。"""
    import routes.ai_chat as ac
    fake, cur = _db([('s1', 'u1', 'oc_old', 'active', '/ws')])  # _load_session_for_user row
    oc_client = MagicMock()
    oc_client.create_session.return_value = 'oc_new'
    with patch.object(ac, 'get_db', fake), \
         patch.object(ac, 'stop_listener'), \
         patch.object(ac, '_oc_client', lambda sid: oc_client), \
         patch.object(ac, 'cleanup_session_workspace'), \
         patch.object(ac, 'create_session_workspace', return_value='/ws'), \
         patch.object(ac, 'write_opencode_config'), \
         patch.object(ac, 'generate_token', return_value='tok_new'), \
         patch.object(ac, 'log_operation'):
        r = _client().post('/ai/chat/sessions/s1/clear', headers=_h())
    assert r.status_code == 200
    sql_calls = [str(c.args[0]) for c in cur.execute.call_args_list]
    assert any('DELETE FROM ai_chat_subtasks' in s and 'root_session_id' in s
               for s in sql_calls)
    # scoped to this session's subtasks, not a blanket delete
    subtask_delete = next(c for c in cur.execute.call_args_list
                          if 'DELETE FROM ai_chat_subtasks' in str(c.args[0]))
    assert subtask_delete.args[1] == ('s1',)


def test_clear_others_session_404():
    import routes.ai_chat as ac
    fake, cur = _db([None])
    with patch.object(ac, 'get_db', fake):
        r = _client().post('/ai/chat/sessions/sX/clear', headers=_h())
    assert r.status_code == 404


def test_clear_deleted_session_409():
    import routes.ai_chat as ac
    fake, cur = _db([('s1', 'u1', 'oc1', 'deleted', '/ws')])
    with patch.object(ac, 'get_db', fake):
        r = _client().post('/ai/chat/sessions/s1/clear', headers=_h())
    assert r.status_code == 409


def test_list_excludes_batch_children():
    # Batch child sessions live in their batch group, not the regular session
    # list — the query must filter by status only (no `batch_id IS NOT NULL`).
    import routes.ai_chat as ac
    conn = MagicMock(); cur = MagicMock()
    cur.fetchall.return_value = []
    conn.cursor.return_value = cur
    from contextlib import contextmanager
    @contextmanager
    def fake():
        yield conn
    with patch.object(ac, 'get_db', fake):
        r = _client().get('/ai/chat/sessions', headers=_h())
    assert r.status_code == 200
    sql = ' '.join(str(c.args[0]) for c in cur.execute.call_args_list)
    assert 'batch_id IS NOT NULL' not in sql
    assert "status IN ('active', 'closed')" in sql


def test_list_includes_closed():
    import routes.ai_chat as ac
    conn = MagicMock(); cur = MagicMock()
    # 13-tuple: (id, title, last_active_at, batch_id, batch_input_file,
    #            status, group_id, pinned_at, permission_mode,
    #            parent_session_id, parent_title, forked_from_message_id,
    #            historical) — matches list_sessions SELECT
    cur.fetchall.return_value = [
        ('s1', '会话1', None, None, None, 'active', None, None, 'ask',
         None, None, None, False),
        ('s2', '会话2', None, None, None, 'closed', None, None, 'ask',
         None, None, None, True),
    ]
    conn.cursor.return_value = cur

    @contextmanager
    def fake():
        yield conn

    with patch.object(ac, 'get_db', fake):
        r = _client().get('/ai/chat/sessions', headers=_h())
    assert r.status_code == 200
    sql = ' '.join(str(c.args[0]) for c in cur.execute.call_args_list)
    assert 'closed' in sql
    data = r.get_json()
    statuses = [s['status'] for s in data['sessions']]
    assert 'active' in statuses and 'closed' in statuses


# --- Task 3: admin governance endpoints (RBAC gated) ---
# The conftest autouse fixture `_reset_and_prime_permission_cache` seeds the
# 'developer' role with `admin_keys: set()` (no admin capabilities), so any
# endpoint decorated with `@require_permission('admin.ai_chat_admin')` will
# reject a developer token with 403. No DB needed for permission resolution.


def test_admin_archive_requires_permission():
    """developer (no admin.ai_chat_admin) -> 403"""
    r = _client().post('/ai/chat/sessions/s1/archive', headers=_h(role='developer'))
    assert r.status_code == 403


def test_admin_list_requires_permission():
    """developer (no admin.ai_chat_admin) -> 403"""
    r = _client().get('/ai/chat/admin/sessions', headers=_h(role='developer'))
    assert r.status_code == 403


# --- Admin happy-path tests (admin role = superuser, bypasses permission gate) ---


def test_admin_list_sessions_ok():
    import routes.ai_chat as ac
    conn = MagicMock(); cur = MagicMock()
    cur.fetchall.return_value = [('s1', 'u1', '会话1', 'active', None),
                                 ('s2', 'u2', None, 'archived', None)]
    conn.cursor.return_value = cur

    @contextmanager
    def fake():
        yield conn

    with patch.object(ac, 'get_db', fake):
        r = _client().get('/ai/chat/admin/sessions', headers=_h(role='admin'))
    assert r.status_code == 200
    data = r.get_json()
    assert len(data['sessions']) == 2
    assert data['sessions'][0]['status'] == 'active'
    assert data['sessions'][1]['title'] == '新会话'  # None title defaults


def test_admin_archive_ok():
    import routes.ai_chat as ac
    conn = MagicMock(); cur = MagicMock()
    cur.rowcount = 1
    conn.cursor.return_value = cur

    @contextmanager
    def fake():
        yield conn

    with patch.object(ac, 'get_db', fake), \
         patch.object(ac, 'stop_listener'), patch.object(ac, 'log_operation'):
        r = _client().post('/ai/chat/sessions/s1/archive', headers=_h(role='admin'))
    assert r.status_code == 200
    assert r.get_json()['status'] == 'archived'
    assert any("status='archived'" in str(c.args[0]) for c in cur.execute.call_args_list)

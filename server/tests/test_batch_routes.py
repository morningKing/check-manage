"""HTTP tests for /ai/chat/batches CRUD."""
import io
import os
import sys
import uuid
import pytest
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from auth import create_token


@pytest.fixture
def setup_app(db_conn):
    """Setup Flask app talking to the real dev DB.

    Earlier-running tests (test_prompt_template_routes) patch `db.pool` to a
    MagicMock and mutate the shared `mock_cursor.fetchone.return_value`. After
    those patches stop, the module-level `db.pool` may have been restored to
    None, but if any other test in the same process eagerly initialised it,
    the saved-original is a real pool — or, in some interleavings, the cursor
    state lingers. To guarantee a clean baseline, force-reset `db.pool` to
    None here so the real connection pool is freshly created against the dev
    DB. Also seed a `user-admin` row so the FK on `ai_chat_batches.user_id`
    resolves; teardown deletes it (CASCADE cleans up batches/sessions).
    """
    # If `utils.batch_repo` (or `utils.batch_engine`) was first imported while
    # an earlier test's `patch('db.get_db', ...)` was active, the module-level
    # `get_db` reference inside those modules is the MOCK function — and
    # `patch.stop()` only restores `db.get_db`, not the dangling binding in
    # the importer. Rebind explicitly so we hit the real DB.
    import db as db_module
    import utils.batch_repo as batch_repo
    import utils.batch_engine as batch_engine
    db_module.pool = None  # force the real pool to be (re)created
    batch_repo.get_db = db_module.get_db
    batch_engine.get_db = db_module.get_db

    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, role, display_name) "
            "VALUES (%s, %s, %s, %s, %s) ON CONFLICT (id) DO NOTHING",
            ('test-user-batch-routes', 'user-admin-test', 'x', 'admin', 'admin-test'),
        )
    db_conn.commit()

    from app import app
    app.config['TESTING'] = True
    admin = create_token({'id': 'test-user-batch-routes', 'username': 'admin', 'role': 'admin'})

    yield (
        app.test_client(),
        {'Authorization': f'Bearer {admin}'},
    )

    # 前序用例泄漏的后台线程（worker/调度器）可能与这里的级联 DELETE 互为
    # 死锁受害者；死锁是瞬时的，回滚重试即可。清理失败会残留 pending 行，
    # 毒化后续按 created_at 认领的用例（test_harness_p1_durable 等）。
    import time
    from psycopg2 import errors as _pg_errors
    for _attempt in range(4):
        try:
            with db_conn.cursor() as cur:
                cur.execute("DELETE FROM ai_chat_batches WHERE user_id = 'test-user-batch-routes'")
                cur.execute("DELETE FROM ai_chat_sessions WHERE user_id = 'test-user-batch-routes'")
                cur.execute("DELETE FROM users WHERE id = 'test-user-batch-routes'")
            db_conn.commit()
            break
        except _pg_errors.DeadlockDetected:
            db_conn.rollback()
            if _attempt == 3:
                raise
            time.sleep(0.2 * (_attempt + 1))


def _stage_one(client, headers, content=b'hi', name='f.txt',
               upload_session_id='upload-sess-001'):
    data = {
        'file': (io.BytesIO(content), name),
        'upload_session_id': upload_session_id,
    }
    r = client.post('/ai/chat/batches/staging/upload',
                    data=data, content_type='multipart/form-data',
                    headers=headers)
    assert r.status_code == 201, r.get_data(as_text=True)
    return r.get_json()  # {name, path}


def test_create_batch_returns_201_and_seeds_sessions(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f1 = _stage_one(client, admin_headers, name='a.txt', upload_session_id='u1')
    f2 = _stage_one(client, admin_headers, name='b.txt', upload_session_id='u1')

    r = client.post('/ai/chat/batches', json={
        'name': 'batch-test',
        'prompt': 'do the thing',
        'files': [f1, f2],
    }, headers=admin_headers)
    assert r.status_code == 201
    body = r.get_json()
    assert body['batch']['name'] == 'batch-test'
    assert body['batch']['total'] == 2
    assert body['batch']['status'] == 'pending'
    assert len(body['sessions']) == 2
    seqs = sorted(s['batch_seq'] for s in body['sessions'])
    assert seqs == [0, 1]
    # cleanup
    client.delete(f'/ai/chat/batches/{body["batch"]["id"]}', headers=admin_headers)


def test_create_rejects_empty_files(setup_app):
    client, admin_headers = setup_app
    r = client.post('/ai/chat/batches',
                    json={'name': 'x', 'prompt': 'p', 'files': []},
                    headers=admin_headers)
    assert r.status_code == 400


def test_create_rejects_too_many_files(setup_app):
    client, admin_headers = setup_app
    files = [{'name': f'{i}.txt', 'path': f'batch-staging/x/y/{i}.txt'}
             for i in range(51)]
    r = client.post('/ai/chat/batches',
                    json={'name': 'x', 'prompt': 'p', 'files': files},
                    headers=admin_headers)
    assert r.status_code == 400


def test_list_returns_user_batches(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f1 = _stage_one(client, admin_headers, name='a.txt', upload_session_id='u-list')
    r = client.post('/ai/chat/batches', json={
        'name': 'list-me', 'prompt': 'p', 'files': [f1],
    }, headers=admin_headers)
    bid = r.get_json()['batch']['id']
    try:
        r2 = client.get('/ai/chat/batches?page=1&pageSize=20', headers=admin_headers)
        assert r2.status_code == 200
        items = r2.get_json()['items']
        assert any(b['id'] == bid for b in items)
    finally:
        client.delete(f'/ai/chat/batches/{bid}', headers=admin_headers)


def test_detail_returns_children(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f1 = _stage_one(client, admin_headers, name='a.txt', upload_session_id='u-d')
    f2 = _stage_one(client, admin_headers, name='b.txt', upload_session_id='u-d')
    r = client.post('/ai/chat/batches', json={
        'name': 'detail', 'prompt': 'p', 'files': [f1, f2],
    }, headers=admin_headers)
    bid = r.get_json()['batch']['id']
    try:
        r2 = client.get(f'/ai/chat/batches/{bid}', headers=admin_headers)
        assert r2.status_code == 200
        body = r2.get_json()
        assert body['batch']['id'] == bid
        assert len(body['sessions']) == 2
        assert [s['batch_seq'] for s in body['sessions']] == [0, 1]
    finally:
        client.delete(f'/ai/chat/batches/{bid}', headers=admin_headers)


def test_delete_cascades_sessions(setup_app, db_conn, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f1 = _stage_one(client, admin_headers, name='c.txt', upload_session_id='u-del')
    r = client.post('/ai/chat/batches', json={
        'name': 'gone', 'prompt': 'p', 'files': [f1],
    }, headers=admin_headers)
    bid = r.get_json()['batch']['id']
    # P0 10.4: non-terminal batches refuse a bare delete...
    r409 = client.delete(f'/ai/chat/batches/{bid}', headers=admin_headers)
    assert r409.status_code == 409
    assert r409.get_json()['error']['code'] == 'BATCH_NOT_TERMINAL'
    # ...and accept "stop then delete" (children cascade away)
    r2 = client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)
    assert r2.status_code == 204
    with db_conn.cursor() as cur:
        cur.execute("SELECT count(*) FROM ai_chat_sessions WHERE batch_id = %s", (bid,))
        assert cur.fetchone()[0] == 0


def test_retry_failed_resets_failed_to_pending(setup_app, db_conn, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f1 = _stage_one(client, admin_headers, name='r.txt', upload_session_id='u-r')
    r = client.post('/ai/chat/batches', json={
        'name': 'retry', 'prompt': 'p', 'files': [f1],
    }, headers=admin_headers)
    bid = r.get_json()['batch']['id']
    # Manually force the child to 'failed'
    with db_conn.cursor() as cur:
        cur.execute("UPDATE ai_chat_sessions SET status='failed' WHERE batch_id = %s",
                    (bid,))
        cur.execute("UPDATE ai_chat_batches SET failed = 1, status='partial' WHERE id = %s",
                    (bid,))
    db_conn.commit()
    try:
        r2 = client.post(f'/ai/chat/batches/{bid}/retry-failed', headers=admin_headers)
        assert r2.status_code == 200
        assert r2.get_json()['retried'] == 1
        with db_conn.cursor() as cur:
            cur.execute("SELECT status FROM ai_chat_sessions WHERE batch_id = %s", (bid,))
            assert cur.fetchone()[0] == 'pending'
            cur.execute("SELECT failed, status FROM ai_chat_batches WHERE id = %s", (bid,))
            failed, status = cur.fetchone()
            assert failed == 0
            assert status == 'pending'
    finally:
        client.delete(f'/ai/chat/batches/{bid}', headers=admin_headers)


def test_retry_failed_clears_context_like_reexecute(setup_app, tmp_path, monkeypatch, db_conn):
    """任务级「重试失败」与子会话「重新执行」同语义（2026-09-29，全新一轮）：
    工作区清空重建、消息/变更登记/子代理（含消息）/工具账本/门禁期望/复用
    锚点清零，opencode_session_id/retry_count 等执行态归零，计数回滚 + 换代。"""
    client, admin_headers = setup_app
    bid, sid = _make_terminal_batch(client, admin_headers, db_conn, monkeypatch, tmp_path,
                                    usid='u-rt-1', child_status='failed')
    with db_conn.cursor() as cur:
        cur.execute("SELECT execution_generation FROM ai_chat_sessions WHERE id=%s", (sid,))
        gen_before = cur.fetchone()[0]
    r = client.post(f'/ai/chat/batches/{bid}/retry-failed', headers=admin_headers)
    assert r.status_code == 200
    assert r.get_json()['retried'] == 2
    with db_conn.cursor() as cur:
        # 两个子会话执行态全部归零（含从未跑过的第二个）
        cur.execute("SELECT status, opencode_session_id, last_message_preview, "
                    "error_message, retry_count, continue_prompt, active_turn_id, "
                    "execution_generation FROM ai_chat_sessions "
                    "WHERE batch_id=%s ORDER BY batch_seq", (bid,))
        rows = cur.fetchall()
        assert [row[0] for row in rows] == ['pending', 'pending']
        for _st, oc, prev, err, retry, cprompt, atid, gen in rows:
            assert oc is None and prev is None and err is None
            assert retry == 0 and cprompt is None and atid is None
            assert gen == gen_before + 1
        # 上一轮关联行清零（与 reexecute 同一套）
        cur.execute("SELECT count(*) FROM ai_chat_messages WHERE session_id=%s", (sid,))
        assert cur.fetchone()[0] == 0, 'ai_chat_messages 未清零'
        cur.execute("SELECT count(*) FROM ai_chat_session_files WHERE session_id=%s", (sid,))
        assert cur.fetchone()[0] == 0, 'ai_chat_session_files 未清零'
        cur.execute("SELECT count(*) FROM ai_chat_subtasks WHERE root_session_id=%s", (sid,))
        assert cur.fetchone()[0] == 0, 'ai_chat_subtasks 未清零'
        cur.execute("SELECT count(*) FROM ai_chat_subtask_messages WHERE subtask_id LIKE %s",
                    (f'sub-{sid[:8]}%',))
        assert cur.fetchone()[0] == 0, 'ai_chat_subtask_messages 未清零'
        cur.execute("SELECT count(*) FROM agent_tool_calls WHERE root_session_id=%s", (sid,))
        assert cur.fetchone()[0] == 0, 'agent_tool_calls 未清零'
        cur.execute("SELECT count(*) FROM action_expectations WHERE scope_id=%s", (sid,))
        assert cur.fetchone()[0] == 0, 'action_expectations 未清零'
        cur.execute("SELECT count(*) FROM ai_subagent_pins WHERE root_session_id=%s", (sid,))
        assert cur.fetchone()[0] == 0, 'ai_subagent_pins 未清零'
        cur.execute("SELECT count(*) FROM ai_chat_subtask_messages WHERE subtask_id LIKE %s",
                    (f'sub-{sid[:8]}%',))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT failed, status FROM ai_chat_batches WHERE id=%s", (bid,))
        failed, bstatus = cur.fetchone()
        assert failed == 0 and bstatus == 'pending'

    # 工作区清空重建：上一轮残留清零、骨架与输入恢复（uploads 备份-恢复，
    # 不依赖有 24h TTL 的批暂存区）
    cur = db_conn.cursor()
    cur.execute("SELECT workspace_path FROM ai_chat_sessions WHERE id=%s", (sid,))
    ws = Path(cur.fetchone()[0])
    assert not (ws / 'junk-leftover.txt').exists(), '上一轮根残留应被清空'
    assert not (ws / 'outputs' / 'old-report.md').exists(), '上一轮产出应被清空'
    assert (ws / 'uploads' / 'r1.txt').read_text(encoding='utf-8') == '输入应保留'
    assert (ws / '.git').exists() and (ws / 'AGENTS.md').exists()
    # 批子会话的 opencode.json（per-session MCP 配置）由 worker 派发时的
    # _prepare_workspace 生成——重置后尚未派发，此刻不应存在（旧配置已随
    # 整目录删除清掉，新一轮派发会写入新 token 的配置）
    assert not (ws / 'opencode.json').exists()


def test_create_batch_stores_agent(setup_app, tmp_path, monkeypatch, db_conn):
    """agent field is persisted and returned in the batch response."""
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='x.txt', upload_session_id='u-agent-1')
    body = {
        'name': 'agent-test',
        'prompt': 'do something',
        'agent': 'my-agent',
        'files': [f],
    }
    resp = client.post('/ai/chat/batches', json=body, headers=admin_headers)
    assert resp.status_code == 201
    data = resp.get_json()
    assert data['batch']['agent'] == 'my-agent'

    with db_conn.cursor() as cur:
        cur.execute("SELECT agent FROM ai_chat_batches WHERE id = %s", (data['batch']['id'],))
        assert cur.fetchone()[0] == 'my-agent'


def test_create_batch_stores_model(setup_app, tmp_path, monkeypatch, db_conn):
    """model field is persisted and returned in the batch response."""
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='x.txt', upload_session_id='u-model-1')
    body = {
        'name': 'model-test',
        'prompt': 'do something',
        'model': 'anthropic/claude',
        'files': [f],
    }
    resp = client.post('/ai/chat/batches', json=body, headers=admin_headers)
    assert resp.status_code == 201
    data = resp.get_json()
    assert data['batch']['model'] == 'anthropic/claude'

    with db_conn.cursor() as cur:
        cur.execute("SELECT model FROM ai_chat_batches WHERE id = %s", (data['batch']['id'],))
        assert cur.fetchone()[0] == 'anthropic/claude'


def test_append_adds_children_and_resets_running(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f1 = _stage_one(client, admin_headers, name='a.txt', upload_session_id='u-app-1')
    bid = client.post('/ai/chat/batches', json={'name': 'b', 'prompt': 'p', 'files': [f1]},
                      headers=admin_headers).get_json()['batch']['id']
    with db_conn.cursor() as cur:
        cur.execute("UPDATE ai_chat_batches SET status='completed', done=1 WHERE id=%s", (bid,))
        cur.execute("UPDATE ai_chat_sessions SET status='completed' WHERE batch_id=%s", (bid,))
        db_conn.commit()
    f2 = _stage_one(client, admin_headers, name='c.txt', upload_session_id='u-app-2')
    r = client.post(f'/ai/chat/batches/{bid}/append', json={'files': [f2]}, headers=admin_headers)
    assert r.status_code == 200
    with db_conn.cursor() as cur:
        cur.execute("SELECT total, status FROM ai_chat_batches WHERE id=%s", (bid,))
        total, status = cur.fetchone()
        assert total == 2 and status == 'running'
        cur.execute("SELECT max(batch_seq) FROM ai_chat_sessions WHERE batch_id=%s", (bid,))
        assert cur.fetchone()[0] == 1   # seq continued 0 -> 1


def test_append_other_users_batch_404(setup_app, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='a.txt', upload_session_id='u-app-3')
    r = client.post('/ai/chat/batches/does-not-exist/append', json={'files': [f]}, headers=admin_headers)
    assert r.status_code == 404


def _make_terminal_batch(client, headers, db_conn, monkeypatch, tmp_path, *, usid, child_status):
    """Create a 2-child batch, mark BOTH children terminal (child_status) and the
    batch counters to match (done/failed = 2). Inserts an old message on the FIRST
    child. Returns (bid, first_sid)."""
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f1 = _stage_one(client, headers, name='r1.txt', upload_session_id=usid)
    f2 = _stage_one(client, headers, name='r2.txt', upload_session_id=usid)
    detail = client.post('/ai/chat/batches', json={'name': 'b', 'prompt': 'p', 'files': [f1, f2]},
                         headers=headers).get_json()
    bid = detail['batch']['id']
    sids = [s['id'] for s in sorted(detail['sessions'], key=lambda x: x['batch_seq'])]
    with db_conn.cursor() as cur:
        # 两个子会话各自终态 + 唯一 token（session_token 全局唯一约束）
        cur.execute("UPDATE ai_chat_sessions SET status=%s, opencode_session_id='oc-old', "
                    "last_message_preview='old', error_message='e', "
                    "workspace_path=%s, session_token=%s WHERE id=%s",
                    (child_status, str(tmp_path / 'ws' / 'user' / sids[0]),
                     f'tok-rx-{usid}-0', sids[0]))
        cur.execute("UPDATE ai_chat_sessions SET status=%s, opencode_session_id='oc-old-2', "
                    "last_message_preview='old2', error_message='e2', "
                    "workspace_path=%s, session_token=%s WHERE id=%s",
                    (child_status, str(tmp_path / 'ws' / 'user' / sids[1]),
                     f'tok-rx-{usid}-1', sids[1]))
        cur.execute("INSERT INTO ai_chat_messages (id, session_id, role, content) "
                    "VALUES ('m-old-1', %s, 'user', '[]'::jsonb)", (sids[0],))
        # 上一轮残留：工作区文件（根散文件/outputs/）+ 变更登记 + 子代理
        # （含消息）+ 工具调用账本 + 门禁期望——重执行应全部清零
        ws = Path(tmp_path / 'ws' / 'user' / sids[0])
        (ws / 'outputs').mkdir(parents=True, exist_ok=True)
        (ws / 'uploads').mkdir(parents=True, exist_ok=True)
        (ws / 'junk-leftover.txt').write_text('上一轮残留', encoding='utf-8')
        (ws / 'outputs' / 'old-report.md').write_text('旧报告', encoding='utf-8')
        (ws / 'uploads' / 'r1.txt').write_text('输入应保留', encoding='utf-8')
        cur.execute("INSERT INTO ai_chat_session_files (session_id, path, status) "
                    "VALUES (%s, 'junk-leftover.txt', 'added')", (sids[0],))
        cur.execute("INSERT INTO ai_chat_subtasks (id, root_session_id, agent) "
                    "VALUES (%s, %s, 'general')", (f'sub-{sids[0][:8]}', sids[0]))
        cur.execute("INSERT INTO ai_chat_subtask_messages (id, subtask_id, role, content) "
                    "VALUES (%s, %s, 'assistant', '[]'::jsonb)",
                    (f'subm-{sids[0][:8]}', f'sub-{sids[0][:8]}'))
        cur.execute("INSERT INTO agent_tool_calls (oc_session_id, root_session_id, "
                    "  subtask_id, agent, part_id, tool, args_text, state) "
                    "VALUES ('oc-old', %s, %s, 'general', 'old-part', 'bash', 'x', 'completed')",
                    (sids[0], f'sub-{sids[0][:8]}'))
        cur.execute("INSERT INTO action_expectations (scope_type, scope_id, name, tool, "
                    "  args_pattern, min_count, source) "
                    "VALUES ('session', %s, '旧期望', 'bash', 'x', 1, 'batch')", (sids[0],))
        # 复用锚点：重新执行应清除，使新一轮委派新建子代理会话
        cur.execute("INSERT INTO ai_subagent_pins (id, root_session_id, batch_id, agent, task_id) "
                    "VALUES (%s, %s, %s, 'general', 'ses_old_sub')",
                    (f'spin-{sids[0][:8]}', sids[0], bid))
        done = 2 if child_status == 'completed' else 0
        failed = 2 if child_status == 'failed' else 0
        cur.execute("UPDATE ai_chat_batches SET status='completed', done=%s, failed=%s WHERE id=%s",
                    (done, failed, bid))
        db_conn.commit()
    return bid, sids[0]


def test_reexecute_completed_child_clears_context(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    bid, sid = _make_terminal_batch(client, admin_headers, db_conn, monkeypatch, tmp_path,
                                    usid='u-rx-1', child_status='completed')
    r = client.post(f'/ai/chat/batches/{bid}/sessions/{sid}/reexecute', headers=admin_headers)
    assert r.status_code == 200
    with db_conn.cursor() as cur:
        cur.execute("SELECT status, opencode_session_id, last_message_preview, error_message, "
                    "retry_count, continue_prompt, active_turn_id "
                    "FROM ai_chat_sessions WHERE id=%s", (sid,))
        st, oc, prev, err, retry, cprompt, atid = cur.fetchone()
        assert st == 'pending' and oc is None and prev is None and err is None
        # 重新执行=全新一轮：自动重试预算重置，无残留继续词/活跃 turn
        assert retry == 0 and cprompt is None and atid is None
        cur.execute("SELECT count(*) FROM ai_chat_messages WHERE session_id=%s", (sid,))
        assert cur.fetchone()[0] == 0
        cur.execute("SELECT done, status FROM ai_chat_batches WHERE id=%s", (bid,))
        done, bstatus = cur.fetchone()
        assert done == 1 and bstatus == 'running'

    # 工作区清空并初始化（2026-09-29）：上一轮残留清零、骨架与输入恢复、
    # opencode.json（per-session MCP 配置）重写
    cur = db_conn.cursor()
    cur.execute("SELECT workspace_path FROM ai_chat_sessions WHERE id=%s", (sid,))
    ws = Path(cur.fetchone()[0])
    assert not (ws / 'junk-leftover.txt').exists(), '上一轮根残留应被清空'
    assert not (ws / 'outputs' / 'old-report.md').exists(), '上一轮产出应被清空'
    # uploads（用户输入）随备份-恢复保留：reexecute 后立即可用，不依赖
    # 批暂存区（staged 有 24h TTL，过期批次的输入也不能丢）
    assert (ws / 'uploads' / 'r1.txt').read_text(encoding='utf-8') == '输入应保留'
    assert (ws / '.git').exists() and (ws / 'AGENTS.md').exists()
    # 批子会话的 opencode.json 由派发时 _prepare_workspace 写入（fresh
    # token）——重置只清场不写配置，此刻尚未派发故不应存在
    assert not (ws / 'opencode.json').exists()
    # 上一轮的关联行清零：变更登记/子代理/账本/门禁期望
    cur.execute("SELECT count(*) FROM ai_chat_session_files WHERE session_id=%s", (sid,))
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM ai_chat_subtasks WHERE root_session_id=%s", (sid,))
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM ai_chat_subtask_messages WHERE subtask_id LIKE %s",
                (f'sub-{sid[:8]}%',))
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM agent_tool_calls WHERE root_session_id=%s", (sid,))
    assert cur.fetchone()[0] == 0
    cur.execute("SELECT count(*) FROM action_expectations WHERE scope_id=%s", (sid,))
    assert cur.fetchone()[0] == 0
    # 复用锚点清除：新轮委派将新建子代理会话（真正重新执行）
    cur.execute("SELECT count(*) FROM ai_subagent_pins WHERE root_session_id=%s", (sid,))
    assert cur.fetchone()[0] == 0


def test_reexecute_failed_child_decrements_failed(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    bid, sid = _make_terminal_batch(client, admin_headers, db_conn, monkeypatch, tmp_path,
                                    usid='u-rx-2', child_status='failed')
    r = client.post(f'/ai/chat/batches/{bid}/sessions/{sid}/reexecute', headers=admin_headers)
    assert r.status_code == 200
    with db_conn.cursor() as cur:
        cur.execute("SELECT failed, status FROM ai_chat_batches WHERE id=%s", (bid,))
        failed, bstatus = cur.fetchone()
        assert failed == 1 and bstatus == 'running'


def test_reexecute_running_child_409(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='r.txt', upload_session_id='u-rx-3')
    detail = client.post('/ai/chat/batches', json={'name': 'b', 'prompt': 'p', 'files': [f]},
                         headers=admin_headers).get_json()
    bid = detail['batch']['id']; sid = detail['sessions'][0]['id']
    with db_conn.cursor() as cur:
        cur.execute("UPDATE ai_chat_sessions SET status='running' WHERE id=%s", (sid,)); db_conn.commit()
    r = client.post(f'/ai/chat/batches/{bid}/sessions/{sid}/reexecute', headers=admin_headers)
    assert r.status_code == 409


def test_reexecute_missing_child_404(setup_app):
    client, admin_headers = setup_app
    r = client.post('/ai/chat/batches/nope/sessions/nope/reexecute', headers=admin_headers)
    assert r.status_code == 404


def test_patch_updates_agent_and_model(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='r.txt', upload_session_id='u-cfg-1')
    bid = client.post('/ai/chat/batches', json={'name': 'b', 'prompt': 'p', 'files': [f]},
                      headers=admin_headers).get_json()['batch']['id']
    r = client.patch(f'/ai/chat/batches/{bid}',
                     json={'agent': 'plan', 'model': 'mimo/mimo-v2.5'}, headers=admin_headers)
    assert r.status_code == 200
    assert r.get_json()['batch']['agent'] == 'plan'
    assert r.get_json()['batch']['model'] == 'mimo/mimo-v2.5'
    with db_conn.cursor() as cur:
        cur.execute("SELECT agent, model FROM ai_chat_batches WHERE id=%s", (bid,))
        assert cur.fetchone() == ('plan', 'mimo/mimo-v2.5')


def test_patch_empty_clears_to_null(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='r.txt', upload_session_id='u-cfg-2')
    bid = client.post('/ai/chat/batches', json={'name': 'b', 'prompt': 'p', 'agent': 'plan',
                                                'files': [f]}, headers=admin_headers).get_json()['batch']['id']
    r = client.patch(f'/ai/chat/batches/{bid}', json={'agent': '', 'model': ''}, headers=admin_headers)
    assert r.status_code == 200
    with db_conn.cursor() as cur:
        cur.execute("SELECT agent, model FROM ai_chat_batches WHERE id=%s", (bid,))
        assert cur.fetchone() == (None, None)


def test_patch_missing_batch_404(setup_app):
    client, admin_headers = setup_app
    r = client.patch('/ai/chat/batches/nope', json={'model': 'x'}, headers=admin_headers)
    assert r.status_code == 404


def test_patch_persists_action_checks_and_syncs_children(setup_app, db_conn):
    """编辑动作门禁回归:PATCH 显式传 action_checks 必须同时落
    ai_chat_batches.action_checks 列(编辑对话框重开时的预填来源)并同步
    非终态子任务期望;只写 action_expectations 行而不落列,保存后再打开
    设置门禁就"消失"了。空数组=清除门禁,列也要回到 NULL。"""
    client, admin_headers = setup_app
    f = _stage_one(client, admin_headers, name='g.txt', upload_session_id='u-gate-1')
    bid = client.post('/ai/chat/batches', json={'name': 'b', 'prompt': 'p', 'files': [f]},
                      headers=admin_headers).get_json()['batch']['id']
    checks = [{'name': '执行脚本', 'tool': 'bash',
               'args_pattern': 'run\.sh', 'min_count': 1}]
    try:
        r = client.patch(f'/ai/chat/batches/{bid}',
                         json={'action_checks': checks}, headers=admin_headers)
        assert r.status_code == 200, r.get_data(as_text=True)
        # validate_checks 归一化后落库(补 scope/check_type/require_state 等默认),
        # 用户显式设置的字段必须原样回读
        saved = r.get_json()['batch']['action_checks']
        assert len(saved) == 1
        assert {k: saved[0][k] for k in ('name', 'tool', 'args_pattern', 'min_count')} == checks[0]
        with db_conn.cursor() as cur:
            cur.execute("SELECT action_checks FROM ai_chat_batches WHERE id=%s", (bid,))
            row = cur.fetchone()[0]
            assert {k: row[0][k] for k in ('name', 'tool', 'args_pattern', 'min_count')} == checks[0]
            # 创建即播种 pending 子会话 → 期望应同步登记到子会话上
            cur.execute(
                "SELECT DISTINCT e.name FROM action_expectations e "
                "JOIN ai_chat_sessions s ON e.scope_id = s.id "
                "WHERE s.batch_id = %s AND e.source = 'batch'", (bid,))
            assert [row[0] for row in cur.fetchall()] == ['执行脚本']

        # 再次保存为空数组 = 关闭门禁:列清 NULL,子任务期望同步删除
        r = client.patch(f'/ai/chat/batches/{bid}',
                         json={'action_checks': []}, headers=admin_headers)
        assert r.status_code == 200
        assert r.get_json()['batch']['action_checks'] is None
        with db_conn.cursor() as cur:
            cur.execute("SELECT action_checks FROM ai_chat_batches WHERE id=%s", (bid,))
            assert cur.fetchone()[0] is None
            cur.execute(
                "SELECT count(*) FROM action_expectations e "
                "JOIN ai_chat_sessions s ON e.scope_id = s.id "
                "WHERE s.batch_id = %s AND e.source = 'batch'", (bid,))
            assert cur.fetchone()[0] == 0
    finally:
        with db_conn.cursor() as cur:
            cur.execute("DELETE FROM action_expectations e USING ai_chat_sessions s "
                        "WHERE e.scope_id = s.id AND s.batch_id = %s", (bid,))
        db_conn.commit()


def test_patch_invalid_action_checks_400_keeps_old_value(setup_app, db_conn):
    """校验失败(坏正则)必须 400 且不半更新:列保持原值,期望也不动。"""
    client, admin_headers = setup_app
    f = _stage_one(client, admin_headers, name='g2.txt', upload_session_id='u-gate-2')
    bid = client.post('/ai/chat/batches', json={'name': 'b', 'prompt': 'p', 'files': [f]},
                      headers=admin_headers).get_json()['batch']['id']
    good = [{'name': '读知识', 'tool': 'read', 'args_pattern': 'spec\.md'}]
    try:
        assert client.patch(f'/ai/chat/batches/{bid}', json={'action_checks': good},
                            headers=admin_headers).status_code == 200
        r = client.patch(f'/ai/chat/batches/{bid}',
                         json={'action_checks': [{'name': '坏', 'tool': 'bash',
                                                  'args_pattern': '([bad'}]},
                         headers=admin_headers)
        assert r.status_code == 400
        with db_conn.cursor() as cur:
            cur.execute("SELECT action_checks FROM ai_chat_batches WHERE id=%s", (bid,))
            row = cur.fetchone()[0]
            assert {k: row[0][k] for k in ('name', 'tool', 'args_pattern')} == good[0]
    finally:
        with db_conn.cursor() as cur:
            cur.execute("DELETE FROM action_expectations e USING ai_chat_sessions s "
                        "WHERE e.scope_id = s.id AND s.batch_id = %s", (bid,))
        db_conn.commit()


def _mk_config_batch(client, headers, name='cfg-test',
                     upload_session_id='u-cfg-1'):
    f = _stage_one(client, headers, name='x.txt', upload_session_id=upload_session_id)
    resp = client.post('/ai/chat/batches', json={
        'name': name, 'prompt': '原始提示词', 'files': [f],
    }, headers=headers)
    assert resp.status_code == 201
    return resp.get_json()['batch']['id']


def test_patch_config_updates_name_and_prompt(setup_app, tmp_path, monkeypatch, db_conn):
    """编辑对话框（2026-09-29）：PATCH 支持改名称与提示词。"""
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    bid = _mk_config_batch(client, admin_headers, name='cfg-old',
                           upload_session_id='u-cfg-2')

    r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers, json={
        'name': 'cfg-new-name', 'prompt': '全新提示词 v2',
        'agent': '', 'model': '',
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()['batch']['name'] == 'cfg-new-name'
    assert r.get_json()['batch']['prompt'] == '全新提示词 v2'

    with db_conn.cursor() as cur:
        cur.execute("SELECT name, prompt FROM ai_chat_batches WHERE id = %s", (bid,))
        assert cur.fetchone() == ('cfg-new-name', '全新提示词 v2')


def test_patch_config_rejects_empty_name_and_prompt(setup_app, tmp_path, monkeypatch, db_conn):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    bid = _mk_config_batch(client, admin_headers, name='cfg-keep',
                           upload_session_id='u-cfg-3')

    r1 = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                      json={'name': '   '})
    assert r1.status_code == 400 and 'name' in r1.get_json()['error']
    r2 = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                      json={'prompt': ''})
    assert r2.status_code == 400 and 'prompt' in r2.get_json()['error']
    # 名称超长
    r3 = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                      json={'name': 'x' * 201})
    assert r3.status_code == 400

    # 校验失败不半更新：原值保持
    with db_conn.cursor() as cur:
        cur.execute("SELECT name, prompt FROM ai_chat_batches WHERE id = %s", (bid,))
        assert cur.fetchone() == ('cfg-keep', '原始提示词')


def test_patch_config_without_name_prompt_keeps_them(setup_app, tmp_path, monkeypatch, db_conn):
    """只改 agent 等配置时，未传的 name/prompt 保持原值（_UNSET 语义）。"""
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    bid = _mk_config_batch(client, admin_headers, name='cfg-untouched',
                           upload_session_id='u-cfg-4')
    r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                     json={'agent': 'some-agent', 'model': ''})
    assert r.status_code == 200
    with db_conn.cursor() as cur:
        cur.execute("SELECT name, prompt FROM ai_chat_batches WHERE id = %s", (bid,))
        assert cur.fetchone() == ('cfg-untouched', '原始提示词')


def test_gate_dry_run_verifier_not_supported(setup_app, db_conn, tmp_path, monkeypatch):
    """dry-run 守卫（spec §10）：verifier 条目「无法预演」要显式标注 supported=False，
    不假装跑过证据匹配。"""
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='dr.txt', upload_session_id='u-dr')
    detail = client.post('/ai/chat/batches', json={'name': 'b', 'prompt': 'p', 'files': [f]},
                         headers=admin_headers).get_json()
    bid = detail['batch']['id']; sid = detail['sessions'][0]['id']
    # dry-run 端点要求子会话已起步(oc_session_id 非空才过 _authorize_child),
    # 这里直接补一个;守卫本身与账本无关
    with db_conn.cursor() as cur:
        cur.execute("UPDATE ai_chat_sessions SET opencode_session_id=%s WHERE id=%s",
                    ('oc-dr-verifier', sid))
    db_conn.commit()
    r = client.post(f'/ai/chat/batches/{bid}/children/{sid}/gate/dry-run',
                    json={'check_type': 'verifier'}, headers=admin_headers)
    assert r.status_code == 200 and r.get_json()['supported'] is False
    assert '无法预演' in r.get_json()['note']
    client.delete(f'/ai/chat/batches/{bid}', headers=admin_headers)


# ---------------------------------------------------------------------------
# 批任务优先级（2026-12-22）：创建/编辑可人工设置 priority（0-100，越大越优先）
# ---------------------------------------------------------------------------

def test_create_batch_with_priority_and_list_detail_echo(
        setup_app, db_conn, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='pri.txt', upload_session_id='u-pri')
    r = client.post('/ai/chat/batches', json={
        'name': 'pri-batch', 'prompt': 'p', 'files': [f], 'priority': 42,
    }, headers=admin_headers)
    assert r.status_code == 201, r.get_data(as_text=True)
    bid = r.get_json()['batch']['id']
    try:
        assert r.get_json()['batch']['priority'] == 42
        detail = client.get(f'/ai/chat/batches/{bid}', headers=admin_headers).get_json()
        assert detail['batch']['priority'] == 42
        listing = client.get('/ai/chat/batches?page=1&pageSize=50',
                             headers=admin_headers).get_json()
        mine = next(b for b in listing['items'] if b['id'] == bid)
        assert mine['priority'] == 42
        with db_conn.cursor() as cur:
            cur.execute("SELECT priority FROM ai_chat_batches WHERE id=%s", (bid,))
            assert cur.fetchone()[0] == 42
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)


@pytest.mark.parametrize('bad', [-1, 101, '5', 1.5, True])
def test_create_batch_rejects_invalid_priority(
        setup_app, tmp_path, monkeypatch, bad):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='prib.txt', upload_session_id='u-prib')
    r = client.post('/ai/chat/batches', json={
        'name': 'pri-bad', 'prompt': 'p', 'files': [f], 'priority': bad,
    }, headers=admin_headers)
    assert r.status_code == 400
    assert 'priority' in r.get_json()['error']


def test_update_config_priority_set_change_clear(
        setup_app, db_conn, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='priu.txt', upload_session_id='u-priu')
    bid = client.post('/ai/chat/batches', json={
        'name': 'pri-update', 'prompt': 'p', 'files': [f],
    }, headers=admin_headers).get_json()['batch']['id']
    try:
        # 默认 0；未传 priority 时保持不变
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'priority': 77})
        assert r.status_code == 200
        assert r.get_json()['batch']['priority'] == 77
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'agent': 'a1'})
        assert r.status_code == 200
        assert r.get_json()['batch']['priority'] == 77
        # 显式 null 归 0
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'priority': None})
        assert r.status_code == 200
        assert r.get_json()['batch']['priority'] == 0
        # 非法值 400 且不落库
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'priority': 999})
        assert r.status_code == 400
        assert 'priority' in r.get_json()['error']
        with db_conn.cursor() as cur:
            cur.execute("SELECT priority FROM ai_chat_batches WHERE id=%s", (bid,))
            assert cur.fetchone()[0] == 0
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)


# ---------------------------------------------------------------------------
# 批并发上限（2026-10-27，新建/编辑对话框入口）：落 ai_execution_budgets
# (scope_type='batch').max_concurrency，调度 claim 前现读即生效
# ---------------------------------------------------------------------------

def _budget_row(db_conn, batch_id):
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT max_concurrency, enabled, max_tokens FROM ai_execution_budgets "
            "WHERE scope_type='batch' AND scope_id=%s", (batch_id,))
        return cur.fetchone()


def test_create_batch_with_max_concurrency_writes_budget_and_detail_echoes(
        setup_app, db_conn, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='mc.txt', upload_session_id='u-mc1')
    r = client.post('/ai/chat/batches', json={
        'name': 'mc-batch', 'prompt': 'p', 'files': [f], 'max_concurrency': 1,
    }, headers=admin_headers)
    assert r.status_code == 201, r.get_data(as_text=True)
    bid = r.get_json()['batch']['id']
    try:
        # 预算行落库且启用
        assert _budget_row(db_conn, bid) == (1, True, None)
        # 详情回显
        detail = client.get(f'/ai/chat/batches/{bid}', headers=admin_headers).get_json()
        assert detail['batch']['max_concurrency'] == 1
        # 列表回显（编辑对话框从列表行预填）
        listing = client.get('/ai/chat/batches?page=1&pageSize=50',
                             headers=admin_headers).get_json()
        mine = next(b for b in listing['items'] if b['id'] == bid)
        assert mine['max_concurrency'] == 1
    finally:
        # 走 API 删除：delete_batch 现在负责把预算行一并清掉
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)
    assert _budget_row(db_conn, bid) is None


def test_create_batch_without_max_concurrency_writes_no_budget(
        setup_app, db_conn, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='mc0.txt', upload_session_id='u-mc0')
    r = client.post('/ai/chat/batches', json={
        'name': 'mc-absent', 'prompt': 'p', 'files': [f],
    }, headers=admin_headers)
    assert r.status_code == 201
    bid = r.get_json()['batch']['id']
    try:
        assert _budget_row(db_conn, bid) is None
        detail = client.get(f'/ai/chat/batches/{bid}', headers=admin_headers).get_json()
        assert detail['batch']['max_concurrency'] is None
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)


@pytest.mark.parametrize('bad', [0, -1, '3', 1.5, True, 101])
def test_create_batch_rejects_invalid_max_concurrency(
        setup_app, tmp_path, monkeypatch, bad):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='mcb.txt', upload_session_id='u-mcb')
    r = client.post('/ai/chat/batches', json={
        'name': 'mc-bad', 'prompt': 'p', 'files': [f], 'max_concurrency': bad,
    }, headers=admin_headers)
    assert r.status_code == 400
    assert 'max_concurrency' in r.get_json()['error']


def test_update_config_max_concurrency_set_change_clear_and_narrow_upsert(
        setup_app, db_conn, tmp_path, monkeypatch):
    """编辑链路：设 1 → 改 3 → 清空（null）；窄更新只动并发列——同行已有的
    token 预算不被抹（upsert_budget 是全字段覆盖语义，这里必须绕开）。"""
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='mcu.txt', upload_session_id='u-mcu')
    bid = client.post('/ai/chat/batches', json={
        'name': 'mc-update', 'prompt': 'p', 'files': [f],
    }, headers=admin_headers).get_json()['batch']['id']
    try:
        # 预插一行带 token 预算的预算行（模拟未来其他入口写入的其他字段）
        with db_conn.cursor() as cur:
            cur.execute(
                "INSERT INTO ai_execution_budgets (id, scope_type, scope_id, "
                "max_tokens, max_concurrency, on_exceed, enabled) "
                "VALUES ('bud_test_narrow', 'batch', %s, 12345, NULL, 'drain', TRUE)",
                (bid,))
        db_conn.commit()

        # 未传键 = 不动
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'agent': 'a1'})
        assert r.status_code == 200
        assert _budget_row(db_conn, bid) == (None, True, 12345)

        # 设 1：只更新并发列
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'max_concurrency': 1})
        assert r.status_code == 200
        assert _budget_row(db_conn, bid) == (1, True, 12345)

        # 改 3：响应体必须已带新值——detail 快照生成于预算写入之后重拉
        # （曾经先返回旧值 1，前端列表行被旧值替换、编辑框重开回显旧上限）
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'max_concurrency': 3})
        assert r.status_code == 200
        assert r.get_json()['batch']['max_concurrency'] == 3
        assert _budget_row(db_conn, bid) == (3, True, 12345)

        # 清空（null）：并发列回 NULL，token 预算保留
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'max_concurrency': None})
        assert r.status_code == 200
        assert _budget_row(db_conn, bid) == (None, True, 12345)
        detail = client.get(f'/ai/chat/batches/{bid}', headers=admin_headers).get_json()
        assert detail['batch']['max_concurrency'] is None
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)
    assert _budget_row(db_conn, bid) is None


@pytest.mark.parametrize('bad', [0, 'x', 0.5, False])
def test_update_config_rejects_invalid_max_concurrency(
        setup_app, db_conn, tmp_path, monkeypatch, bad):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='mcv.txt', upload_session_id='u-mcv')
    bid = client.post('/ai/chat/batches', json={
        'name': 'mc-bad2', 'prompt': 'p', 'files': [f],
    }, headers=admin_headers).get_json()['batch']['id']
    try:
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'max_concurrency': bad})
        assert r.status_code == 400
        assert 'max_concurrency' in r.get_json()['error']
        assert _budget_row(db_conn, bid) is None
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)


def test_concurrency_budget_blocks_claim_after_ui_set(
        setup_app, db_conn, tmp_path, monkeypatch):
    """入口到引擎闭环冒烟：UI 设并发 1 后，concurrency_blocked_batches 把该批
    判为已满（1 个 running = 上限），pending 子任务本轮不认领。"""
    from utils.execution_budget import concurrency_blocked_batches
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='mce.txt', upload_session_id='u-mce')
    detail = client.post('/ai/chat/batches', json={
        'name': 'mc-engine', 'prompt': 'p', 'files': [f], 'max_concurrency': 1,
    }, headers=admin_headers).get_json()
    bid = detail['batch']['id']; sid = detail['sessions'][0]['id']
    try:
        with db_conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_sessions SET status='running' WHERE id=%s", (sid,))
        db_conn.commit()
        assert concurrency_blocked_batches().get(bid) is True
        # 清除上限后同状态不再阻塞
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'max_concurrency': None})
        assert r.status_code == 200
        assert bid not in concurrency_blocked_batches()
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)


# ---------------------------------------------------------------------------
# 批多模型分配（2026-10-27）：批行 models JSONB 全量 + model 列保留首模型
# （兼容既有读者）；≥2 个时子会话按 batch_seq 轮询写 model 列，派发子会话
# 快照优先、批级回退（batch_engine._run_one）
# ---------------------------------------------------------------------------

def _session_models(db_conn, bid):
    with db_conn.cursor() as cur:
        cur.execute("SELECT batch_seq, model FROM ai_chat_sessions "
                    "WHERE batch_id=%s ORDER BY batch_seq", (bid,))
        return cur.fetchall()


def test_create_batch_multi_model_round_robin(setup_app, db_conn, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    files = [_stage_one(client, admin_headers, name=f'm{i}.txt',
                        upload_session_id=f'u-mm{i}') for i in range(3)]
    r = client.post('/ai/chat/batches', json={
        'name': 'mm', 'prompt': 'p', 'files': files,
        'models': ['prov/model-a', 'prov/model-b'],
    }, headers=admin_headers)
    assert r.status_code == 201, r.get_data(as_text=True)
    bid = r.get_json()['batch']['id']
    try:
        # 子会话按 seq 轮询：a,b,a
        assert _session_models(db_conn, bid) == [
            (0, 'prov/model-a'), (1, 'prov/model-b'), (2, 'prov/model-a')]
        d = client.get(f'/ai/chat/batches/{bid}', headers=admin_headers).get_json()
        assert d['batch']['models'] == ['prov/model-a', 'prov/model-b']
        # model 列保留首模型（兼容既有读者），详情子会话回显各自 model
        assert d['batch']['model'] == 'prov/model-a'
        assert [s['model'] for s in d['sessions']] == [
            'prov/model-a', 'prov/model-b', 'prov/model-a']
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)


def test_create_batch_single_model_keeps_legacy_semantics(
        setup_app, db_conn, tmp_path, monkeypatch):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='mm1.txt', upload_session_id='u-mm1')
    r = client.post('/ai/chat/batches', json={
        'name': 'mm-single', 'prompt': 'p', 'files': [f],
        'models': ['prov/only'],
    }, headers=admin_headers)
    assert r.status_code == 201
    bid = r.get_json()['batch']['id']
    try:
        # 单模型：子会话不分配（NULL→派发走批级），批行记录列表+首模型
        assert _session_models(db_conn, bid) == [(0, None)]
        d = client.get(f'/ai/chat/batches/{bid}', headers=admin_headers).get_json()
        assert d['batch']['models'] == ['prov/only']
        assert d['batch']['model'] == 'prov/only'
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)
    # 旧路径（只传 model 不传 models）不变
    f2 = _stage_one(client, admin_headers, name='mm2.txt', upload_session_id='u-mm2')
    r2 = client.post('/ai/chat/batches', json={
        'name': 'mm-legacy', 'prompt': 'p', 'files': [f2], 'model': 'legacy/m',
    }, headers=admin_headers)
    bid2 = r2.get_json()['batch']['id']
    try:
        assert _session_models(db_conn, bid2) == [(0, None)]
        d2 = client.get(f'/ai/chat/batches/{bid2}', headers=admin_headers).get_json()
        assert d2['batch']['model'] == 'legacy/m'
        assert d2['batch']['models'] is None
    finally:
        client.delete(f'/ai/chat/batches/{bid2}?stop=1', headers=admin_headers)


@pytest.mark.parametrize('bad', ['not-a-list', [123], [''], [' ', 'x']])
def test_create_batch_rejects_invalid_models(setup_app, tmp_path, monkeypatch, bad):
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, admin_headers, name='mmb.txt', upload_session_id='u-mmb')
    r = client.post('/ai/chat/batches', json={
        'name': 'mm-bad', 'prompt': 'p', 'files': [f], 'models': bad,
    }, headers=admin_headers)
    assert r.status_code == 400
    assert 'models' in r.get_json()['error']


def test_update_models_reassigns_pending_only(setup_app, db_conn, tmp_path, monkeypatch):
    """编辑多模型列表：pending 子会话轮询重分配；运行中/已完成的历史归属
    不变；改回单模型时 pending 反向清 NULL（派发回退批级）。"""
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    files = [_stage_one(client, admin_headers, name=f'mu{i}.txt',
                        upload_session_id=f'u-mu{i}') for i in range(2)]
    bid = client.post('/ai/chat/batches', json={
        'name': 'mm-update', 'prompt': 'p', 'files': files,
        'models': ['m/a', 'm/b'],
    }, headers=admin_headers).get_json()['batch']['id']
    try:
        assert _session_models(db_conn, bid) == [(0, 'm/a'), (1, 'm/b')]
        # seq1 模拟已开跑
        with db_conn.cursor() as cur:
            cur.execute("UPDATE ai_chat_sessions SET status='running' "
                        "WHERE batch_id=%s AND batch_seq=1", (bid,))
        db_conn.commit()
        # 改成 3 个模型：pending(seq0) 重分配到 m/c；running(seq1) 保持 m/b
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'models': ['m/c', 'm/d', 'm/e']})
        assert r.status_code == 200
        body = r.get_json()
        assert body['batch']['models'] == ['m/c', 'm/d', 'm/e']
        assert body['batch']['model'] == 'm/c'
        assert [(s['batch_seq'], s['model']) for s in body['sessions']] == [
            (0, 'm/c'), (1, 'm/b')]
        # 改回单模型：pending 清 NULL，running 不动
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'models': ['m/solo']})
        assert r.status_code == 200
        body = r.get_json()
        assert body['batch']['models'] == ['m/solo']
        assert body['sessions'][0]['model'] is None
        assert body['sessions'][1]['model'] == 'm/b'
        # 显式 null：回到单模型语义（列表清空，model 由请求体 model 字段决定）
        r = client.patch(f'/ai/chat/batches/{bid}', headers=admin_headers,
                         json={'models': None, 'model': 'legacy/back'})
        assert r.status_code == 200
        body = r.get_json()
        assert body['batch']['models'] is None
        assert body['batch']['model'] == 'legacy/back'
        assert body['sessions'][0]['model'] is None
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)


def test_append_assigns_by_batch_models(setup_app, db_conn, tmp_path, monkeypatch):
    """多模型批追加文件：序号接续全批 seq 轮询，分布不断档。"""
    client, admin_headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f0 = _stage_one(client, admin_headers, name='ma0.txt', upload_session_id='u-ma0')
    bid = client.post('/ai/chat/batches', json={
        'name': 'mm-append', 'prompt': 'p', 'files': [f0], 'models': ['m/a', 'm/b'],
    }, headers=admin_headers).get_json()['batch']['id']
    try:
        extra = [_stage_one(client, admin_headers, name=f'ma{i+1}.txt',
                            upload_session_id=f'u-ma{i+1}') for i in range(2)]
        r = client.post(f'/ai/chat/batches/{bid}/append', json={'files': extra},
                        headers=admin_headers)
        assert r.status_code in (200, 201), r.get_data(as_text=True)
        # 全批 seq: 0→a, 1→b, 2→a
        assert _session_models(db_conn, bid) == [(0, 'm/a'), (1, 'm/b'), (2, 'm/a')]
    finally:
        client.delete(f'/ai/chat/batches/{bid}?stop=1', headers=admin_headers)


# ---------------------------------------------------------------------------
# Open API 绑定（2026-12-05）：MCP/界面建批时显式绑定当前用户的 API 密钥，
# 绑定后该批进入密钥作用域，可用 /v1/ai-batches 查询/结果/取消/追加。
# ---------------------------------------------------------------------------

def _seed_api_key(db_conn, kid, owner='test-user-batch-routes', active=True,
                  name='probe-key'):
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO api_keys (id, name, key_hash, owner_user_id, is_active) "
            "VALUES (%s, %s, %s, %s, %s)",
            (kid, name, f'hash-{kid}', owner, active))
    db_conn.commit()


def _drop_api_key(db_conn, kid):
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM api_keys WHERE id = %s", (kid,))
    db_conn.commit()


def test_create_batch_binds_own_api_key(setup_app, tmp_path, monkeypatch, db_conn):
    """绑定自己的启用中密钥 → 批行 api_key_id 落库（之后 Open API 可见）。"""
    client, headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    kid = f'ak-bind-{uuid.uuid4().hex[:8]}'
    _seed_api_key(db_conn, kid)
    try:
        f = _stage_one(client, headers, name='k.txt', upload_session_id='u-key-1')
        r = client.post('/ai/chat/batches', json={
            'name': 'key-bind', 'prompt': 'p', 'files': [f], 'api_key_id': kid,
        }, headers=headers)
        assert r.status_code == 201, r.get_data(as_text=True)
        bid = r.get_json()['batch']['id']
        with db_conn.cursor() as cur:
            cur.execute("SELECT api_key_id FROM ai_chat_batches WHERE id = %s", (bid,))
            assert cur.fetchone()[0] == kid
    finally:
        _drop_api_key(db_conn, kid)


def test_create_batch_rejects_foreign_api_key(setup_app, tmp_path, monkeypatch, db_conn):
    """不能把批任务绑到别人的密钥上（否则会进入别人密钥的 API 作用域）。"""
    client, headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    kid = f'ak-foreign-{uuid.uuid4().hex[:8]}'
    _seed_api_key(db_conn, kid, owner='user-admin', name='foreign-key')
    try:
        f = _stage_one(client, headers, name='k2.txt', upload_session_id='u-key-2')
        r = client.post('/ai/chat/batches', json={
            'name': 'bad-key', 'prompt': 'p', 'files': [f], 'api_key_id': kid,
        }, headers=headers)
        assert r.status_code == 403
        assert '自己的 API 密钥' in r.get_json()['error']
    finally:
        _drop_api_key(db_conn, kid)


def test_create_batch_rejects_inactive_api_key(setup_app, tmp_path, monkeypatch, db_conn):
    client, headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    kid = f'ak-off-{uuid.uuid4().hex[:8]}'
    _seed_api_key(db_conn, kid, active=False)
    try:
        f = _stage_one(client, headers, name='k3.txt', upload_session_id='u-key-3')
        r = client.post('/ai/chat/batches', json={
            'name': 'off-key', 'prompt': 'p', 'files': [f], 'api_key_id': kid,
        }, headers=headers)
        assert r.status_code == 400
        assert '已停用' in r.get_json()['error']
    finally:
        _drop_api_key(db_conn, kid)


# ---------------------------------------------------------------------------
# 批任务完成 Webhook（内部 UI / 内部接口配置）
# ---------------------------------------------------------------------------

def test_create_batch_stores_callback_and_hides_secret(setup_app, tmp_path, monkeypatch, db_conn):
    """内部创建支持 callback_url/callback_secret 落库，响应不回显密钥明文。"""
    client, headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    callback_url = 'https://hooks.example.test/batch-done'
    callback_secret = uuid.uuid4().hex + uuid.uuid4().hex  # 测试生成，非固定凭据
    f = _stage_one(client, headers, name='cb.txt', upload_session_id='u-cb-create')
    r = client.post('/ai/chat/batches', json={
        'name': 'cb-create', 'prompt': 'p', 'files': [f],
        'callback_url': callback_url, 'callback_secret': callback_secret,
    }, headers=headers)
    assert r.status_code == 201, r.get_data(as_text=True)
    body_text = r.get_data(as_text=True)
    assert callback_secret not in body_text
    assert 'callback_secret' not in body_text
    body = r.get_json()
    assert body['batch']['callback_url'] == callback_url
    assert 'callback_secret' not in body['batch']
    bid = body['batch']['id']
    with db_conn.cursor() as cur:
        cur.execute("SELECT callback_url, callback_secret FROM ai_chat_batches WHERE id = %s",
                    (bid,))
        assert cur.fetchone() == (callback_url, callback_secret)


def test_create_batch_rejects_invalid_callback_url(setup_app, tmp_path, monkeypatch):
    client, headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    f = _stage_one(client, headers, name='cb-bad.txt', upload_session_id='u-cb-bad')
    r = client.post('/ai/chat/batches', json={
        'name': 'cb-bad', 'prompt': 'p', 'files': [f],
        'callback_url': 'ftp://hooks.example.test/batch-done',
    }, headers=headers)
    assert r.status_code == 400
    assert 'callback_url' in r.get_json()['error']


def test_patch_batch_callback_config_sentinel_and_clear(setup_app, tmp_path, monkeypatch, db_conn):
    """内部 PATCH：显式键才改回调；未传保留既有配置；清空 URL 同时清密钥。"""
    client, headers = setup_app
    monkeypatch.setenv('AI_CHAT_WORKSPACE_ROOT', str(tmp_path))
    bid = _mk_config_batch(client, headers, name='cfg-cb', upload_session_id='u-cfg-cb')
    callback_url = 'https://hooks.example.test/patched'
    callback_secret = uuid.uuid4().hex + uuid.uuid4().hex

    bad = client.patch(f'/ai/chat/batches/{bid}', headers=headers,
                       json={'callback_url': 'ftp://invalid'})
    assert bad.status_code == 400
    assert 'callback_url' in bad.get_json()['error']

    r = client.patch(f'/ai/chat/batches/{bid}', headers=headers, json={
        'callback_url': callback_url, 'callback_secret': callback_secret,
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    assert callback_secret not in r.get_data(as_text=True)
    assert 'callback_secret' not in r.get_data(as_text=True)
    assert r.get_json()['batch']['callback_url'] == callback_url
    with db_conn.cursor() as cur:
        cur.execute("SELECT callback_url, callback_secret FROM ai_chat_batches WHERE id = %s",
                    (bid,))
        assert cur.fetchone() == (callback_url, callback_secret)

    # 未传回调字段的普通编辑保留原回调配置
    r2 = client.patch(f'/ai/chat/batches/{bid}', headers=headers,
                      json={'name': 'cfg-cb-keep'})
    assert r2.status_code == 200
    with db_conn.cursor() as cur:
        cur.execute("SELECT name, callback_url, callback_secret FROM ai_chat_batches WHERE id = %s",
                    (bid,))
        assert cur.fetchone() == ('cfg-cb-keep', callback_url, callback_secret)

    # 清空 URL 同时清空密钥
    r3 = client.patch(f'/ai/chat/batches/{bid}', headers=headers,
                      json={'callback_url': ''})
    assert r3.status_code == 200
    assert r3.get_json()['batch']['callback_url'] is None
    with db_conn.cursor() as cur:
        cur.execute("SELECT callback_url, callback_secret FROM ai_chat_batches WHERE id = %s",
                    (bid,))
        assert cur.fetchone() == (None, None)

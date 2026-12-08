"""/ai/automation-internal 内部转发的鉴权/白名单/文件暂存测试（真实测试库）。

覆盖三域转发（定时任务 / 批任务 / 提示词模板）的以会话用户身份执行路径，
以及「会话工作区 → 批任务暂存区」的复制契约（只允许 uploads/ 与 outputs/）。
"""
import os
import sys
import uuid

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def _headers():
    from config import MCP_INTERNAL_TOKEN
    return {'X-Internal-Token': MCP_INTERNAL_TOKEN,
            'Content-Type': 'application/json'}


def _execute(client, payload, headers=None):
    return client.post('/ai/automation-internal/execute', json=payload,
                       headers=headers or _headers())


@pytest.fixture
def setup_app(db_conn, tmp_path):
    import db as db_module
    db_module.pool = None
    uid = f'u-autoint-{uuid.uuid4().hex[:8]}'
    sid = f'sess-autoint-{uuid.uuid4().hex[:8]}'
    ws = tmp_path / 'ws'
    (ws / 'uploads').mkdir(parents=True)
    (ws / 'outputs').mkdir(parents=True)
    (ws / 'uploads' / 'a.txt').write_text('hello', encoding='utf-8')
    (ws / 'outputs' / 'report.md').write_text('# report', encoding='utf-8')
    (ws / 'opencode.json').write_text('{}', encoding='utf-8')
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name, role) "
            "VALUES (%s,%s,'x',%s,'admin')",
            (uid, 'autoint-' + uid, uid))
        cur.execute(
            "INSERT INTO ai_chat_sessions (id, user_id, title, status, workspace_path) "
            "VALUES (%s,%s,'t','active',%s)",
            (sid, uid, str(ws)))
    db_conn.commit()

    from app import app
    app.config['TESTING'] = True
    app.config['AI_CHAT_WORKSPACE_ROOT'] = str(tmp_path)
    yield {'client': app.test_client(), 'uid': uid, 'sid': sid,
           'ws': str(ws), 'root': tmp_path}

    app.config.pop('AI_CHAT_WORKSPACE_ROOT', None)
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_chat_sessions WHERE id = %s", (sid,))
        cur.execute("DELETE FROM operation_logs WHERE operator_id = %s", (uid,))
        cur.execute("DELETE FROM users WHERE id = %s", (uid,))
    db_conn.commit()


def test_requires_internal_token(setup_app):
    f = setup_app
    r = f['client'].post('/ai/automation-internal/execute', json={}, headers={})
    assert r.status_code == 403
    r = f['client'].post(
        '/ai/automation-internal/stage-workspace-files', json={},
        headers={'X-Internal-Token': 'wrong'})
    assert r.status_code == 403


def test_forward_allowlist_rejects_other_paths(setup_app):
    f = setup_app
    cases = [
        ('GET', '/users'),
        ('POST', '/users'),
        ('DELETE', '/menus/abc'),
        ('POST', '/pageConfigs'),
        ('POST', '/ai/data-internal/execute'),
        ('POST', '/ai/chat/batches/b1/sessions/s1/cancel'),
        ('GET', '/ai-scan-tasks/x/extra'),
        ('DELETE', '/ai/chat/batches/b1'),
    ]
    for method, path in cases:
        r = _execute(f['client'], {'userId': f['uid'], 'method': method, 'path': path})
        assert r.status_code == 403, (method, path, r.get_data(as_text=True))
    # 查询串/路径穿越是参数非法（400）
    for bad in (f'/ai-scan-tasks?x=1', '/ai/chat/../users'):
        r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET', 'path': bad})
        assert r.status_code == 400, bad


def test_unknown_user_rejected(setup_app):
    f = setup_app
    r = _execute(f['client'], {'userId': 'no-such-user', 'method': 'GET',
                               'path': '/ai-scan-tasks'})
    assert r.status_code == 403


def test_stage_files_copies_uploads_and_outputs(setup_app):
    f = setup_app
    r = f['client'].post(
        '/ai/automation-internal/stage-workspace-files',
        json={'userId': f['uid'], 'sessionId': f['sid'],
              'paths': ['uploads/a.txt', 'outputs/report.md']},
        headers=_headers())
    assert r.status_code == 200, r.get_data(as_text=True)
    files = r.get_json()['files']
    assert [x['name'] for x in files] == ['a.txt', 'report.md']
    for x in files:
        assert x['path'].startswith(f'batch-staging/{f["uid"]}/{f["sid"]}/')
        staged = f['root'] / x['path']
        assert staged.is_file()
    assert (f['root'] / files[0]['path']).read_text(encoding='utf-8') == 'hello'

    # 幂等：重复暂存覆盖同名文件，不报错
    r2 = f['client'].post(
        '/ai/automation-internal/stage-workspace-files',
        json={'userId': f['uid'], 'sessionId': f['sid'],
              'paths': ['uploads/a.txt']},
        headers=_headers())
    assert r2.status_code == 200


def test_stage_files_rejects_outside_uploads_outputs(setup_app):
    f = setup_app
    for bad in ('opencode.json', '../ws/uploads/a.txt', '/etc/passwd',
                'uploads/missing.txt'):
        r = f['client'].post(
            '/ai/automation-internal/stage-workspace-files',
            json={'userId': f['uid'], 'sessionId': f['sid'], 'paths': [bad]},
            headers=_headers())
        assert r.status_code == 400, bad


def test_stage_files_requires_own_active_session(setup_app):
    f = setup_app
    r = f['client'].post(
        '/ai/automation-internal/stage-workspace-files',
        json={'userId': f['uid'], 'sessionId': 'sess-someone-else',
              'paths': ['uploads/a.txt']},
        headers=_headers())
    assert r.status_code == 404


def test_forward_prompt_template_crud(setup_app):
    f = setup_app
    name = f'自动化模板-{uuid.uuid4().hex[:6]}'
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST',
        'path': '/ai/chat/prompt-templates',
        'body': {'name': name, 'content': '处理这条记录'},
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    out = r.get_json()
    assert out['status'] == 201 and out['body']['name'] == name
    tid = out['body']['id']

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET',
                               'path': '/ai/chat/prompt-templates'})
    assert r.status_code == 200
    assert any(t['id'] == tid for t in r.get_json()['body'])

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'DELETE',
        'path': f'/ai/chat/prompt-templates/{tid}'})
    assert r.status_code == 200 and r.get_json()['status'] == 204


def test_forward_scan_task_create_and_delete(setup_app):
    f = setup_app
    name = f'自动化任务-{uuid.uuid4().hex[:6]}'
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST', 'path': '/ai-scan-tasks',
        'body': {'name': name, 'collection': 'autoint-probe',
                 'statusField': 'status', 'promptTemplate': '处理'},
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    out = r.get_json()
    assert out['status'] == 201
    tid = out['body']['id']

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET',
                               'path': '/ai-scan-tasks'})
    assert r.status_code == 200
    assert any(t['id'] == tid for t in r.get_json()['body'])

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'DELETE',
                               'path': f'/ai-scan-tasks/{tid}'})
    assert r.status_code == 200 and r.get_json()['status'] == 200


def test_forward_query_params_and_batch_list(setup_app):
    f = setup_app
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'GET', 'path': '/ai/chat/batches',
        'query': {'page': 1, 'pageSize': 5}})
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()['body']
    assert body['page'] == 1 and body['pageSize'] == 5
    assert isinstance(body['items'], list)


def test_forward_rejects_bad_query(setup_app):
    f = setup_app
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'GET', 'path': '/ai/chat/batches',
        'query': {'page': {'nested': 1}}})
    assert r.status_code == 400

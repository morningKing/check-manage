"""/ai/admin-internal 转发端点测试（真实测试库）。

覆盖 P1/P2 管理能力的鉴权/白名单，以及代表性域的真实路由 roundtrip：
页面配置读改、菜单增改删、校验脚本建/测/删、导出脚本建/测/删、
编排发布升版、日志与操作日志读取、外部 MCP 增删、写作词表读写。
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
    return client.post('/ai/admin-internal/execute', json=payload,
                       headers=headers or _headers())


@pytest.fixture
def setup_app(db_conn, tmp_path):
    import db as db_module
    db_module.pool = None
    uid = f'u-autoadmin-{uuid.uuid4().hex[:8]}'
    suffix = uuid.uuid4().hex[:8]
    page_id = f'page-autoadmin-{suffix}'
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name, role) "
            "VALUES (%s,%s,'x',%s,'admin')",
            (uid, 'autoadmin-' + uid, uid))
        cur.execute(
            "INSERT INTO page_configs (id, name, description, api_endpoint, fields, "
            "  created_at, updated_at, row_actions) "
            "VALUES (%s,%s,%s,%s,'[]'::jsonb,NOW(),NOW(),'[]'::jsonb)",
            (page_id, '自动管理探针页', 'original', '/autoadmin-probe'))
    db_conn.commit()

    from app import app
    app.config['TESTING'] = True
    yield {'client': app.test_client(), 'uid': uid, 'page_id': page_id,
           'suffix': suffix}

    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM operation_logs WHERE operator_id = %s", (uid,))
        cur.execute("DELETE FROM page_configs WHERE id = %s", (page_id,))
        cur.execute("DELETE FROM users WHERE id = %s", (uid,))
    db_conn.commit()


def test_requires_internal_token(setup_app):
    f = setup_app
    r = f['client'].post('/ai/admin-internal/execute', json={}, headers={})
    assert r.status_code == 403
    r = f['client'].post(
        '/ai/admin-internal/execute', json={},
        headers={'X-Internal-Token': 'wrong'})
    assert r.status_code == 403


def test_forward_allowlist_rejects_other_paths(setup_app):
    f = setup_app
    cases = [
        ('GET', '/users'),
        ('POST', '/pageConfigs'),
        ('DELETE', f"/pageConfigs/{f['page_id']}"),
        ('POST', '/backups/restore'),
        ('POST', '/backups/factory-reset'),
        ('DELETE', '/ai/logs/tail'),
        ('GET', '/suggest-editor/documents'),
        ('PUT', '/suggest-editor/documents/d1'),
        ('POST', '/ai/chat/batches'),
        ('GET', '/ai/mcp-servers/internal/health'),
        ('PUT', '/ai/mcp-servers/internal'),
        ('POST', '/ai/mcp-servers/internal/credential/refresh'),      # 内置服务不可刷新
        ('DELETE', '/ai/mcp-servers/abc/credential/refresh'),         # 只有 POST 在白名单
        ('POST', '/ai/mcp-servers/abc/credential/reset'),
    ]
    for method, path in cases:
        r = _execute(f['client'], {'userId': f['uid'], 'method': method, 'path': path})
        assert r.status_code == 403, (method, path, r.get_data(as_text=True))
    r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET',
                               'path': '/menus?x=1'})
    assert r.status_code == 400


def test_page_config_get_and_update(setup_app):
    f = setup_app
    r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET',
                               'path': f"/pageConfigs/{f['page_id']}"})
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()['body']
    assert body['name'] == '自动管理探针页' and body['description'] == 'original'

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'PUT',
        'path': f"/pageConfigs/{f['page_id']}",
        'body': {'description': 'updated-by-probe'},
    })
    assert r.status_code == 200
    assert r.get_json()['body']['description'] == 'updated-by-probe'


def test_menu_create_update_delete(setup_app):
    f = setup_app
    mid = f"menu-autoadmin-{f['suffix']}"
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST', 'path': '/menus',
        'body': {'id': mid, 'name': '探针工作空间', 'menuType': 'workspace',
                 'icon': 'Folder', 'order': 99, 'path': f"/probe-{f['suffix']}"},
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()['status'] == 201

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET', 'path': '/menus'})
    assert any(m['id'] == mid for m in r.get_json()['body'])

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'PUT', 'path': f'/menus/{mid}',
        'body': {'name': '探针工作空间-改名', 'menuType': 'workspace',
                 'order': 99, 'path': f"/probe-{f['suffix']}"},
    })
    assert r.status_code == 200 and r.get_json()['body']['name'] == '探针工作空间-改名'

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'DELETE',
                               'path': f'/menus/{mid}'})
    assert r.status_code == 200


def test_validation_script_create_test_delete(setup_app):
    f = setup_app
    sid = f"vs-autoadmin-{f['suffix']}"
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST', 'path': '/validationScripts',
        'body': {'id': sid, 'name': '探针校验', 'script': 'add_error("样例错误")'},
    })
    assert r.status_code == 200, r.get_data(as_text=True)

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST',
        'path': f'/validationScripts/{sid}/test',
        'body': {'record': {'a': 1}, 'action': 'create', 'collection': 'x'},
    })
    assert r.status_code == 200
    out = r.get_json()['body']
    assert out['success'] is False and out['errors'] == ['样例错误']

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'DELETE',
                               'path': f'/validationScripts/{sid}'})
    assert r.status_code == 200


def test_export_script_create_test_delete(setup_app):
    f = setup_app
    sid = f"script-autoadmin-{f['suffix']}"
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST', 'path': '/exportScripts',
        'body': {'id': sid, 'name': f'探针导出-{f["suffix"]}',
                 'script': 'result = "hello"', 'outputFormat': 'txt',
                 'scope': 'page', 'boundCollection': 'autoadmin-probe'},
    })
    assert r.status_code == 200, r.get_data(as_text=True)

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST',
        'path': f'/exportScripts/{sid}/test',
        'body': {'data': [{'a': 1}], 'fields': [], 'pageName': '探针'},
    })
    assert r.status_code == 200
    out = r.get_json()['body']
    assert out['success'] is True and out['preview'] == 'hello'

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'DELETE',
                               'path': f'/exportScripts/{sid}'})
    assert r.status_code == 200


def test_orchestration_publish_version_and_get(setup_app, db_conn):
    f = setup_app
    nodes = [{'id': 'n1', 'kind': 'approval', 'name': '审批',
              'approval': {'requested_roles': ['admin']}}]
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST',
        'path': '/ai/orchestrations/definitions',
        'body': {'name': f'探针编排-{f["suffix"]}', 'nodes': nodes, 'edges': []},
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    out = r.get_json()['body']
    did, ver = out['id'], out['version']
    assert ver == 1

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST',
        'path': '/ai/orchestrations/definitions',
        'body': {'definitionId': did, 'name': f'探针编排-{f["suffix"]}',
                 'nodes': nodes, 'edges': []},
    })
    assert r.status_code == 200 and r.get_json()['body']['version'] == 2

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET',
                               'path': f'/ai/orchestrations/definitions/{did}'})
    assert r.status_code == 200 and r.get_json()['body']['version'] == 2

    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_orchestration_definitions WHERE id = %s", (did,))
    db_conn.commit()


def test_logs_and_operation_logs_read(setup_app):
    f = setup_app
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'GET', 'path': '/ai/logs/tail',
        'query': {'file': 'chat', 'offset': -1, 'limit': 5}})
    assert r.status_code == 200, r.get_data(as_text=True)
    assert r.get_json()['body'].get('file') == 'chat'

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'GET', 'path': '/operationLogs',
        'query': {'page': 1, 'pageSize': 5}})
    assert r.status_code == 200
    assert 'items' in r.get_json()['body'] and 'total' in r.get_json()['body']


def test_external_mcp_server_create_list_delete(setup_app):
    f = setup_app
    name = f'autoadmin-mcp-{f["suffix"]}'
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST', 'path': '/ai/mcp-servers',
        'body': {'name': name, 'type': 'remote',
                 'url': 'http://127.0.0.1:9/mcp', 'enabled': False},
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    srv_id = r.get_json()['body']['id']

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET',
                               'path': '/ai/mcp-servers'})
    assert any(s['id'] == srv_id for s in r.get_json()['body']['servers'])

    r = _execute(f['client'], {'userId': f['uid'], 'method': 'DELETE',
                               'path': f'/ai/mcp-servers/{srv_id}'})
    assert r.status_code == 200


def test_external_mcp_credential_refresh_via_forward(setup_app, db_conn):
    """模型经内部转发刷新请求头凭据（真库 + 真脚本）：以会话用户身份走真实路由，
    source=llm 落进运行态。"""
    import sys
    f = setup_app
    name = f'autoadmin-mcpcred-{f["suffix"]}'
    stale = 'stale-' + f['suffix']
    fresh = 'fresh-' + f['suffix']
    # 刷新脚本：把 argv[1] 原样输出（测试值运行期生成，不落源码）
    script = [sys.executable, '-c', 'import sys; print(sys.argv[1])', fresh]
    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST', 'path': '/ai/mcp-servers',
        'body': {'name': name, 'type': 'remote', 'url': 'https://e',
                 'headers': {'X-Api-Key': stale},
                 'credential': {'header': 'X-Api-Key',
                                'refresh': {'type': 'command', 'command': script}}},
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    srv_id = r.get_json()['body']['id']

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'POST',
        'path': f'/ai/mcp-servers/{srv_id}/credential/refresh',
        'body': {'source': 'llm', 'sessionId': None},
    })
    assert r.status_code == 200, r.get_data(as_text=True)
    body = r.get_json()['body']
    assert body['status'] == 'refreshed' and body['version'] == 1
    assert body['headerValue'] == '****' + fresh[-4:]      # 只有脱敏值

    with db_conn.cursor() as cur:
        cur.execute("SELECT headers, credential FROM ai_mcp_servers WHERE id = %s", (srv_id,))
        headers, cred = cur.fetchone()
    assert headers == {'X-Api-Key': fresh}
    assert cred['lastRefreshBy'] == 'llm' and cred['lastStatus'] == 'ok'

    # 内置 check-manage 不在转发白名单内：不可借刷新端点触碰
    r = _execute(f['client'], {'userId': f['uid'], 'method': 'POST',
                               'path': '/ai/mcp-servers/internal/credential/refresh',
                               'body': {'source': 'llm'}})
    assert r.status_code == 403


def test_writing_vocabulary_roundtrip(setup_app, tmp_path, monkeypatch):
    f = setup_app
    import routes.suggest_editor as se
    vocab_file = tmp_path / 'vocab.txt'
    vocab_file.write_text('原词表\n', encoding='utf-8')
    monkeypatch.setattr(se, '_global_vocab_path', lambda: str(vocab_file))
    # 安全闸要求落盘路径在 SE_DATA_DIR 内；临时目录在隔离环境外，测试里放宽
    monkeypatch.setattr(se, '_vocab_safe_path', lambda p: p)

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'GET',
        'path': '/suggest-editor/vocabularies/global'})
    assert r.status_code == 200 and '原词表' in r.get_json()['body']['content']

    r = _execute(f['client'], {
        'userId': f['uid'], 'method': 'PUT',
        'path': '/suggest-editor/vocabularies/global',
        'body': {'content': '探针词表\n'}})
    assert r.status_code == 200
    assert vocab_file.read_text(encoding='utf-8') == '探针词表\n'


def test_backup_list_read(setup_app):
    f = setup_app
    r = _execute(f['client'], {'userId': f['uid'], 'method': 'GET',
                               'path': '/backups'})
    assert r.status_code == 200
    assert isinstance(r.get_json()['body'], list)

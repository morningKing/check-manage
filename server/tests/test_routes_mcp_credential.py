# -*- coding: utf-8 -*-
"""/ai/mcp-servers/<id>/credential/refresh 路由测试：权限 / 入参映射 / 错误码。

数据层整体 monkeypatch（刷新语义归 test_mcp_credentials.py；真库 + 内部转发的
端到端见 test_ai_admin_internal.py）。
"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


# 合跑隔离：conftest app 夹具的 get_db 绑定污染（照抄 test_routes_mcp_tool_governance.py）
@pytest.fixture(autouse=True)
def _heal_leaked_get_db_bindings():
    import db as _db

    def _heal():
        real = _db.get_db
        for name, mod in list(sys.modules.items()):
            if mod is None or not (name.startswith(('routes.', 'utils.'))
                                   or name in ('auth', 'app')):
                continue
            for attr in ('get_db', '_default', '_default_get_db'):
                cur = getattr(mod, attr, None)
                if cur is not None and cur is not real and callable(cur):
                    try:
                        setattr(mod, attr, real)
                    except (AttributeError, TypeError):
                        pass
        if hasattr(_db.pool, '_mock_name'):
            _db.pool = None

    _heal()
    yield
    _heal()


@pytest.fixture
def refresh_calls(monkeypatch):
    """把刷新服务替换成记录器；behavior 可改写返回值或抛错。"""
    import routes.ai as ai_mod
    calls = []
    state = {'result': None, 'error': None}

    def fake(server_id, *, by, force=False, dry_run=False, session_id=None):
        calls.append({'server_id': server_id, 'by': by, 'force': force,
                      'dry_run': dry_run, 'session_id': session_id})
        if state['error'] is not None:
            raise state['error']
        return state['result'] or {'id': server_id, 'name': 'srv', 'status': 'refreshed',
                                   'headerValue': '****RESH', 'version': 1}
    monkeypatch.setattr(ai_mod.mcp_credentials, 'refresh_credential', fake)
    return calls, state


def _post(app, headers, server_id='srv-1', body=None):
    return app.test_client().post(f'/ai/mcp-servers/{server_id}/credential/refresh',
                                  headers=headers, json=body or {})


def test_refresh_requires_admin_settings(app, dev_headers, refresh_calls):
    calls, _ = refresh_calls
    assert _post(app, dev_headers).status_code == 403
    assert calls == []


def test_refresh_defaults_to_user_without_session(app, admin_headers, refresh_calls):
    calls, _ = refresh_calls
    resp = _post(app, admin_headers)
    assert resp.status_code == 200
    assert resp.get_json()['status'] == 'refreshed'
    assert calls == [{'server_id': 'srv-1', 'by': 'user', 'force': False,
                      'dry_run': False, 'session_id': None}]


def test_refresh_llm_source_passes_calling_session(app, admin_headers, refresh_calls):
    """模型经内部转发触发：source=llm，带触发会话以便热生效。"""
    calls, _ = refresh_calls
    resp = _post(app, admin_headers, body={'source': 'llm', 'sessionId': 'sess-9'})
    assert resp.status_code == 200
    assert calls[0]['by'] == 'llm' and calls[0]['session_id'] == 'sess-9'


def test_refresh_passes_force_and_dry_run(app, admin_headers, refresh_calls):
    calls, state = refresh_calls
    state['result'] = {'id': 'srv-1', 'status': 'dry-run', 'headerValue': '****RESH', 'version': 0}
    resp = _post(app, admin_headers, body={'dryRun': True})
    assert resp.status_code == 200 and resp.get_json()['status'] == 'dry-run'
    assert calls[0]['dry_run'] is True
    _post(app, admin_headers, body={'force': True})
    assert calls[1]['force'] is True and calls[1]['dry_run'] is False


def test_refresh_rejects_unknown_source(app, admin_headers, refresh_calls):
    calls, _ = refresh_calls
    resp = _post(app, admin_headers, body={'source': 'cron'})
    assert resp.status_code == 400
    assert calls == []


def test_refresh_unknown_server_404(app, admin_headers, refresh_calls):
    from utils.mcp_credentials import McpCredentialError
    _, state = refresh_calls
    state['error'] = McpCredentialError('外部 MCP 服务不存在')
    assert _post(app, admin_headers, server_id='nope').status_code == 404


def test_refresh_script_failure_is_400_with_safe_message(app, admin_headers, refresh_calls):
    """刷新服务的 message 不含密钥（构造时已保证），原样回给调用方。"""
    from utils.mcp_credentials import McpCredentialError
    _, state = refresh_calls
    state['error'] = McpCredentialError('刷新脚本退出码 2：boom')
    resp = _post(app, admin_headers)
    assert resp.status_code == 400
    assert resp.get_json() == {'error': '刷新脚本退出码 2：boom'}


def test_mcp_payload_carries_credential(app, admin_headers, monkeypatch):
    """管理界面的保存：带 credential 则透传；不带（undefined）则保持 None=沿用旧值。"""
    import routes.ai as ai_mod
    seen = {}
    monkeypatch.setattr(ai_mod, 'create_server',
                        lambda **kw: seen.update(create=kw) or {'id': 'new', 'name': kw['name']})
    monkeypatch.setattr(ai_mod, 'update_server',
                        lambda server_id, **kw: seen.update(update=kw) or {'id': server_id, 'name': kw['name']})
    client = app.test_client()
    cred = {'header': 'X-Api-Key', 'refresh': {'type': 'command', 'command': ['python', 'r.py']}}
    client.post('/ai/mcp-servers', headers=admin_headers,
                json={'name': 'mcp-test-payload', 'type': 'remote', 'url': 'https://e',
                      'credential': cred})
    client.put('/ai/mcp-servers/srv-1', headers=admin_headers,
               json={'name': 'mcp-test-payload', 'type': 'remote', 'url': 'https://e'})
    assert seen['create']['credential'] == cred
    assert 'credential' not in seen['update'] or seen['update']['credential'] is None

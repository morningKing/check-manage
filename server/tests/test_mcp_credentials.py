"""外部 MCP 请求头凭据托管：配置存取 / 刷新脚本 / 热生效 / 定时兜底。

场景：管理员登记的个人 MCP 用请求头携带会过期的凭据。平台把「哪个请求头是凭据、
新值怎么来」挂在服务上；模型在工具调用里看到 Unauthorized 时调用
mcp_credential_refresh，平台跑脚本取新值并让它在当前会话立即生效。
OpenCode 侧的行为事实见 e2e/manual/mcp-credential-probe/README.md。
"""
import importlib.util
import json
import os
import sys
from pathlib import Path

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

_SERVER_DIR = os.path.join(os.path.dirname(__file__), '..')
_REFRESH = {'type': 'command', 'command': ['python', 'refresh.py']}


def _load_migration():
    path = os.path.join(_SERVER_DIR, 'migrations', '2026_12_15_mcp_server_credential.py')
    spec = importlib.util.spec_from_file_location('_mcp_credential_migration', path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _clean(db_conn):
    yield
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_mcp_servers WHERE name LIKE 'mcp-test-%'")
    db_conn.commit()


# ---------------------------------------------------------------- 迁移
def test_credential_migration_adds_column_idempotently(db_conn):
    mod = _load_migration()
    mod.run()
    mod.run()                                   # 「拉代码+重启」会重复执行
    with db_conn.cursor() as cur:
        cur.execute(
            "SELECT column_name, column_default, data_type FROM information_schema.columns "
            "WHERE table_name = 'ai_mcp_servers' AND column_name = 'credential'")
        row = cur.fetchone()
    assert row == ('credential', "'{}'::jsonb", 'jsonb')


# ---------------------------------------------------------------- 配置存取与校验
def test_create_server_stores_normalized_credential():
    from utils.mcp_servers import create_server
    row = create_server(
        name='mcp-test-cred', type='remote', url='https://example.com/mcp',
        headers={'Authorization': 'Bearer old'},
        credential={'header': 'Authorization', 'prefix': 'Bearer ', 'refresh': _REFRESH})
    cred = row['credential']
    assert cred['header'] == 'Authorization'
    assert cred['prefix'] == 'Bearer '
    assert cred['refresh'] == {**_REFRESH, 'timeoutSec': 60, 'extract': 'trim'}
    assert cred['trigger'] == 'probe'                       # 默认：先探测，失效才跑脚本
    assert cred['autoRefresh'] == {'enabled': False, 'intervalMinutes': 10, 'leadMinutes': 5}
    assert cred['version'] == 0 and cred['expiresAt'] is None


def test_server_without_credential_gets_empty_object():
    from utils.mcp_servers import create_server
    row = create_server(name='mcp-test-nocred', type='remote', url='https://x')
    assert row['credential'] == {}


def test_update_without_credential_key_preserves_it():
    from utils.mcp_servers import create_server, update_server
    row = create_server(name='mcp-test-keep', type='remote', url='https://x',
                        credential={'header': 'X-Api-Key', 'refresh': _REFRESH})
    upd = update_server(row['id'], name='mcp-test-keep', type='remote', url='https://y')
    assert upd['url'] == 'https://y'
    assert upd['credential']['header'] == 'X-Api-Key'


def test_update_with_empty_credential_clears_it():
    from utils.mcp_servers import create_server, update_server
    row = create_server(name='mcp-test-clear', type='remote', url='https://x',
                        credential={'header': 'X-Api-Key', 'refresh': _REFRESH})
    upd = update_server(row['id'], name='mcp-test-clear', type='remote', url='https://x',
                        credential={})
    assert upd['credential'] == {}


def test_update_cannot_forge_runtime_state():
    """version/lastRefreshAt 是平台维护的运行态：改配置不重置，也不能由入参伪造。"""
    from utils.mcp_servers import create_server, update_server
    row = create_server(name='mcp-test-rt', type='remote', url='https://x',
                        credential={'header': 'X-Api-Key', 'refresh': _REFRESH})
    upd = update_server(row['id'], name='mcp-test-rt', type='remote', url='https://x',
                        credential={'header': 'X-Api-Key', 'refresh': _REFRESH,
                                    'version': 99, 'lastRefreshBy': 'nobody'})
    assert upd['credential']['version'] == 0
    assert upd['credential']['lastRefreshBy'] is None


@pytest.mark.parametrize('credential', [
    {'refresh': _REFRESH},                                             # 缺 header
    {'header': 'X Api Key', 'refresh': _REFRESH},                      # header 名非法
    {'header': 'X-Api-Key'},                                           # 缺 refresh
    {'header': 'X-Api-Key', 'refresh': {'type': 'command', 'command': []}},
    {'header': 'X-Api-Key', 'refresh': {'type': 'command', 'command': 'python x.py'}},  # 必须是数组
    {'header': 'X-Api-Key', 'refresh': {'type': 'http', 'url': 'https://x'}},          # 暂只支持脚本
    {'header': 'X-Api-Key', 'refresh': _REFRESH, 'trigger': 'sometimes'},
    {'header': 'X-Api-Key', 'refresh': _REFRESH, 'trigger': 'expire'},                 # 临期需要 ttl
    {'header': 'X-Api-Key', 'refresh': _REFRESH, 'refresh_extract': 'regex'},
    {'header': 'X-Api-Key', 'refresh': {**_REFRESH, 'extract': 'grep'}, 'header2': 'a'},
    {'header': 'X-Api-Key', 'refresh': _REFRESH, 'autoRefresh': {'intervalMinutes': 0}},
])
def test_invalid_credential_rejected(credential):
    from utils.mcp_servers import McpServerError, create_server
    with pytest.raises(McpServerError):
        create_server(name='mcp-test-bad', type='remote', url='https://x', credential=credential)


def test_credential_rejected_for_local_server():
    """凭据托管目前只覆盖 remote 服务的请求头。"""
    from utils.mcp_servers import McpServerError, create_server
    with pytest.raises(McpServerError):
        create_server(name='mcp-test-localcred', type='local', command=['run'],
                      credential={'header': 'X-Api-Key', 'refresh': _REFRESH})


# ---------------------------------------------------------------- 下发
def test_enabled_mcp_config_marks_managed_server_oauth_false():
    """默认挂 OAuth 时连接期失效显示为 needs_auth（探针 S3b），托管凭据的服务关掉。"""
    from utils.mcp_servers import create_server, enabled_mcp_config
    create_server(name='mcp-test-managed', type='remote', url='https://m',
                  headers={'X-Api-Key': 'a'},
                  credential={'header': 'X-Api-Key', 'refresh': _REFRESH})
    create_server(name='mcp-test-plain', type='remote', url='https://p',
                  headers={'X-Api-Key': 'a'})
    cfg = enabled_mcp_config()
    assert cfg['mcp-test-managed']['oauth'] is False
    assert 'oauth' not in cfg['mcp-test-plain']


# ---------------------------------------------------------------- 刷新脚本
def test_extract_value_modes():
    from utils.mcp_credentials import extract_value
    assert extract_value('  abc\n', 'trim') == 'abc'
    assert extract_value('login ok\n\nabc\n', 'last_line') == 'abc'
    assert extract_value('{"data": {"token": "abc"}}', 'json:data.token') == 'abc'
    assert extract_value('{"access_token": "abc", "expires_in": 3600}',
                         'json:access_token') == 'abc'


@pytest.mark.parametrize('stdout,extract', [
    ('', 'trim'),                       # 空输出
    ('a\r\nb', 'trim'),                 # trim 模式必须单行
    ('{"a": 1}', 'json:b'),             # 路径不存在
    ('not json', 'json:a'),             # 不是 JSON
    ('abc\x00def', 'trim'),             # 控制字符
])
def test_extract_value_rejects_unusable_output(stdout, extract):
    from utils.mcp_credentials import McpCredentialError, extract_value
    with pytest.raises(McpCredentialError):
        extract_value(stdout, extract)


def test_run_refresh_script_captures_stdout():
    from utils.mcp_credentials import run_refresh_script
    value = run_refresh_script({'command': [sys.executable, '-c', 'print("fresh-token")'],
                                'timeoutSec': 30, 'extract': 'trim'})
    assert value == 'fresh-token'


def test_run_refresh_script_runs_in_configured_cwd(tmp_path):
    from utils.mcp_credentials import run_refresh_script
    value = run_refresh_script({'command': [sys.executable, '-c',
                                            'import os; print(os.path.basename(os.getcwd()))'],
                                'cwd': str(tmp_path), 'timeoutSec': 30, 'extract': 'trim'})
    assert value == tmp_path.name


def test_run_refresh_script_failure_never_leaks_stdout():
    """stdout 可能就是密钥：失败信息只带退出码与 stderr 尾部。"""
    from utils.mcp_credentials import McpCredentialError, run_refresh_script
    code = 'import sys; print("SECRET"); print("boom", file=sys.stderr); sys.exit(2)'
    with pytest.raises(McpCredentialError) as caught:
        run_refresh_script({'command': [sys.executable, '-c', code],
                            'timeoutSec': 30, 'extract': 'trim'})
    message = str(caught.value)
    assert 'SECRET' not in message
    assert 'boom' in message and '2' in message


def test_run_refresh_script_timeout():
    from utils.mcp_credentials import McpCredentialError, run_refresh_script
    with pytest.raises(McpCredentialError, match='超时'):
        run_refresh_script({'command': [sys.executable, '-c', 'import time; time.sleep(5)'],
                            'timeoutSec': 1, 'extract': 'trim'})


def test_run_refresh_script_missing_binary(tmp_path):
    from utils.mcp_credentials import McpCredentialError, run_refresh_script
    with pytest.raises(McpCredentialError, match='无法启动'):
        run_refresh_script({'command': [str(tmp_path / 'no-such-tool.exe')],
                            'timeoutSec': 5, 'extract': 'trim'})


def test_mask_secret_keeps_only_tail():
    from utils.mcp_credentials import mask_secret
    assert mask_secret('Bearer abcdefgh') == '****efgh'
    assert mask_secret('ab') == '****'
    assert mask_secret('') == '****'


# ---------------------------------------------------------------- 刷新：跑脚本 → 写回 headers
def _managed_server(**credential_extra):
    from utils.mcp_servers import create_server
    return create_server(
        name='mcp-test-refresh', type='remote', url='https://example.com/mcp',
        headers={'Authorization': 'Bearer stale', 'X-Other': 'keep'},
        credential={'header': 'authorization', 'prefix': 'Bearer ', 'refresh': _REFRESH,
                    'ttlMinutes': 60, **credential_extra})


def _script(monkeypatch, values):
    """把脚本执行替换成按次返回 values（str=输出；Exception=抛出），并记录调用。"""
    import utils.mcp_credentials as mc
    calls = []

    def fake(refresh):
        calls.append(refresh)
        value = values.pop(0)
        if isinstance(value, Exception):
            raise value
        return value
    monkeypatch.setattr(mc, 'run_refresh_script', fake)
    return calls


def test_refresh_writes_new_header_value_and_runtime_state(monkeypatch):
    import utils.mcp_credentials as mc
    from utils.mcp_servers import get_server
    row = _managed_server()
    _script(monkeypatch, ['FRESH'])

    out = mc.refresh_credential(row['id'], by='llm')

    assert out['status'] == 'refreshed' and out['version'] == 1
    assert out['headerValue'] == '****RESH'                    # 只回脱敏值
    stored = get_server(row['id'])
    assert stored['headers'] == {'Authorization': 'Bearer FRESH', 'X-Other': 'keep'}
    cred = stored['credential']
    assert cred['lastRefreshBy'] == 'llm' and cred['lastStatus'] == 'ok'
    assert cred['lastRefreshAt'] and cred['expiresAt']          # ttl=60 → 推算过期时间
    assert cred['lastError'] is None


def test_refresh_unchanged_when_script_returns_current_value(monkeypatch):
    import utils.mcp_credentials as mc
    from utils.mcp_servers import get_server
    row = _managed_server()
    _script(monkeypatch, ['stale'])

    out = mc.refresh_credential(row['id'], by='scheduler')

    assert out['status'] == 'unchanged' and out['version'] == 0
    assert get_server(row['id'])['credential']['lastRefreshBy'] == 'scheduler'


def test_refresh_within_cooldown_skips_script(monkeypatch):
    """模型与定时器可能同时触发：冷却窗口内不重复跑脚本（避免签出两个 token 互相顶掉）。"""
    import utils.mcp_credentials as mc
    row = _managed_server()
    calls = _script(monkeypatch, ['FRESH', 'FRESH2'])

    first = mc.refresh_credential(row['id'], by='llm')
    second = mc.refresh_credential(row['id'], by='scheduler')
    forced = mc.refresh_credential(row['id'], by='user', force=True)

    assert first['status'] == 'refreshed'
    assert second['status'] == 'cooldown' and second['version'] == 1
    assert len(calls) == 2                                        # 第二次没跑脚本，强制刷新跑了
    assert forced['status'] == 'refreshed' and forced['version'] == 2


def test_refresh_dry_run_reports_masked_value_without_writing(monkeypatch):
    import utils.mcp_credentials as mc
    from utils.mcp_servers import get_server
    row = _managed_server()
    _script(monkeypatch, ['FRESH'])

    out = mc.refresh_credential(row['id'], by='user', dry_run=True)

    assert out['status'] == 'dry-run' and out['headerValue'] == '****RESH'
    assert get_server(row['id'])['headers']['Authorization'] == 'Bearer stale'
    assert get_server(row['id'])['credential']['version'] == 0


def test_refresh_requires_credential_config():
    import utils.mcp_credentials as mc
    from utils.mcp_servers import McpServerError, create_server
    row = create_server(name='mcp-test-plain2', type='remote', url='https://x')
    with pytest.raises(mc.McpCredentialError):
        mc.refresh_credential(row['id'], by='user')
    assert McpServerError is not None


def test_refresh_script_failure_keeps_old_value_and_records_error(monkeypatch):
    import utils.mcp_credentials as mc
    from utils.mcp_servers import get_server
    row = _managed_server()
    _script(monkeypatch, [mc.McpCredentialError('刷新脚本退出码 2')])

    with pytest.raises(mc.McpCredentialError):
        mc.refresh_credential(row['id'], by='scheduler')

    stored = get_server(row['id'])
    assert stored['headers']['Authorization'] == 'Bearer stale'
    assert stored['credential']['lastStatus'] == 'failed'
    assert '退出码 2' in stored['credential']['lastError']
    assert stored['credential']['version'] == 0


def test_refresh_rejects_multi_line_output(monkeypatch):
    import utils.mcp_credentials as mc
    from utils.mcp_servers import get_server
    row = _managed_server()
    _script(monkeypatch, ['a\r\nX-Injected: 1'])

    with pytest.raises(mc.McpCredentialError):
        mc.refresh_credential(row['id'], by='llm')

    assert get_server(row['id'])['headers']['Authorization'] == 'Bearer stale'


# ---------------------------------------------------------------- 判定是否需要刷新
def _at(monkeypatch, iso):
    import utils.mcp_credentials as mc
    from datetime import datetime, timezone
    monkeypatch.setattr(mc, '_now', lambda: datetime.fromisoformat(iso))


def test_needs_refresh_expire_trigger_uses_lead_time(monkeypatch):
    import utils.mcp_credentials as mc
    cred = {'trigger': 'expire', 'ttlMinutes': 60, 'expiresAt': '2026-12-15T12:00:00+00:00',
            'autoRefresh': {'leadMinutes': 5}}
    _at(monkeypatch, '2026-12-15T11:50:00+00:00')
    assert mc.needs_refresh({'credential': cred}) is False
    _at(monkeypatch, '2026-12-15T11:56:00+00:00')
    assert mc.needs_refresh({'credential': cred}) is True
    cred['expiresAt'] = None                                   # 没有过期时间 → 刷新一次以取得
    assert mc.needs_refresh({'credential': cred}) is True


def test_needs_refresh_probe_trigger_refreshes_only_on_unauthorized(monkeypatch):
    import utils.mcp_credentials as mc
    cred = {'trigger': 'probe'}
    monkeypatch.setattr(mc, 'probe_credential', lambda server: 'ok')
    assert mc.needs_refresh({'credential': cred}) is False
    monkeypatch.setattr(mc, 'probe_credential', lambda server: 'unauthorized')
    assert mc.needs_refresh({'credential': cred}) is True
    monkeypatch.setattr(mc, 'probe_credential', lambda server: 'error:timeout')  # 上游不可达≠凭据失效
    assert mc.needs_refresh({'credential': cred}) is False


def test_needs_refresh_always_trigger(monkeypatch):
    import utils.mcp_credentials as mc
    assert mc.needs_refresh({'credential': {'trigger': 'always'}}) is True
    assert mc.needs_refresh({'credential': {}}) is False


def test_probe_credential_reports_unauthorized_and_ok(monkeypatch):
    import utils.mcp_credentials as mc
    seen = {}

    class _Resp:
        def __init__(self, status):
            self.status_code = status

        def raise_for_status(self):
            pass

    def fake_post(url, **kw):
        seen.update(url=url, **kw)
        return _Resp(seen.pop('status', 200))
    import requests
    monkeypatch.setattr(requests, 'post', fake_post)
    monkeypatch.setattr(mc, 'probe_target_allowed', lambda url: (True, ''))
    server = {'url': 'https://mcp.example/mcp', 'headers': {'Authorization': 'Bearer x'}}
    assert mc.probe_credential(server) == 'ok'
    assert seen['url'] == 'https://mcp.example/mcp'
    assert seen['headers']['Authorization'] == 'Bearer x'
    assert seen['allow_redirects'] is False
    assert seen['json']['method'] == 'initialize'
    seen['status'] = 401
    assert mc.probe_credential(server) == 'unauthorized'

    def boom(*a, **kw):
        raise requests.RequestException('conn refused')
    monkeypatch.setattr(requests, 'post', boom)
    assert mc.probe_credential(server).startswith('error:')


@pytest.mark.parametrize('url', [
    'ftp://mcp.example/mcp',                 # 协议
    'http://user:pw@mcp.example/mcp',        # userinfo
    'http://127.0.0.1:4192/mcp',             # 环回
    'http://169.254.169.254/latest/meta',    # 云元数据（链路本地）
    'http://10.0.0.5/mcp',                   # 私网
    'http://[::1]/mcp',                      # IPv6 环回
])
def test_probe_target_rejects_non_public_targets(monkeypatch, url):
    import utils.mcp_credentials as mc
    monkeypatch.delenv('AI_MCP_PROBE_ALLOW_PRIVATE', raising=False)
    allowed, reason = mc.probe_target_allowed(url)
    assert allowed is False and reason


def test_probe_target_allows_private_only_when_flagged(monkeypatch):
    import utils.mcp_credentials as mc
    monkeypatch.delenv('AI_MCP_PROBE_ALLOW_PRIVATE', raising=False)
    assert mc.probe_target_allowed('http://192.168.1.10/mcp')[0] is False
    monkeypatch.setenv('AI_MCP_PROBE_ALLOW_PRIVATE', '1')
    assert mc.probe_target_allowed('http://192.168.1.10/mcp')[0] is True
    assert mc.probe_target_allowed('http://127.0.0.1:4192/mcp')[0] is True
    # 放开私网/环回也不等于放开链路本地（云元数据地址）
    assert mc.probe_target_allowed('http://169.254.169.254/latest/meta')[0] is False


def test_probe_refuses_without_calling_out(monkeypatch):
    """目标校验不通过时不发任何请求。"""
    import requests
    import utils.mcp_credentials as mc

    def never(*a, **kw):
        raise AssertionError('不应发起请求')
    monkeypatch.setattr(requests, 'post', never)
    monkeypatch.setattr(mc, 'probe_target_allowed', lambda url: (False, '拒绝'))
    assert mc.probe_credential({'url': 'http://x/mcp', 'headers': {}}) == 'error:拒绝'


# ---------------------------------------------------------------- 热生效
def _write_ws_config(ws, mcp):
    path = Path(ws) / 'opencode.json'
    path.write_text(json.dumps({
        '$schema': 'https://opencode.ai/config.json', 'model': 'prov/model',
        'permission': {'external_directory': 'allow'}, 'mcp': mcp}, ensure_ascii=False),
        encoding='utf-8')
    return path


def _read_ws_config(ws):
    return json.loads((Path(ws) / 'opencode.json').read_text(encoding='utf-8'))


class _FakeOC:
    """只实现 push_mcp 的 OpenCode 客户端替身，记录调用。"""

    def __init__(self, status='connected', error=None, raise_exc=None):
        self.calls, self.status, self.error, self.raise_exc = [], status, error, raise_exc

    def push_mcp(self, directory, name, config):
        self.calls.append({'directory': directory, 'name': name, 'config': config})
        if self.raise_exc:
            raise self.raise_exc
        return {'status': self.status, 'error': self.error}


def _runtime(monkeypatch, fake, workspace_path=None):
    import utils.mcp_credentials as mc
    monkeypatch.setattr(mc, '_session_client', lambda session_id: fake)
    monkeypatch.setattr(mc, '_session_row',
                        lambda session_id: {'id': session_id, 'workspace_path': workspace_path})


def test_server_entry_is_the_single_source_for_opencode_config():
    """下发（建会话写文件）与运行时推送必须是同一个形态。"""
    from utils.mcp_servers import create_server, enabled_mcp_config, server_entry
    row = create_server(name='mcp-test-entry', type='remote', url='https://e',
                        headers={'X-Api-Key': 'v1'},
                        credential={'header': 'X-Api-Key', 'refresh': _REFRESH})
    local = create_server(name='mcp-test-entry-local', type='local', command=['run'],
                          environment={'E': '1'})
    cfg = enabled_mcp_config()
    assert server_entry(row) == cfg['mcp-test-entry']
    assert server_entry(local) == cfg['mcp-test-entry-local']
    assert server_entry({**row, 'enabled': False}) is None


def test_rewrite_workspace_entry_preserves_other_keys(tmp_path):
    import utils.mcp_credentials as mc
    old = {'type': 'remote', 'url': 'https://e', 'enabled': True, 'headers': {'X-Api-Key': 'v1'}}
    new = {**old, 'headers': {'X-Api-Key': 'v2'}, 'oauth': False}
    platform = {'type': 'remote', 'url': 'https://platform/mcp?token=t', 'enabled': True}
    _write_ws_config(tmp_path, {'check-manage': platform, 'mcp-test-entry': old})

    assert mc._rewrite_workspace_entry(str(tmp_path), 'mcp-test-entry', new) is True
    cfg = _read_ws_config(tmp_path)
    assert cfg['mcp']['mcp-test-entry'] == new
    assert cfg['mcp']['check-manage'] == platform
    assert cfg['model'] == 'prov/model' and cfg['permission'] == {'external_directory': 'allow'}
    assert mc._rewrite_workspace_entry(str(tmp_path), 'mcp-test-entry', new) is False   # 已一致


def test_rewrite_workspace_entry_tolerates_missing_or_broken_file(tmp_path):
    import utils.mcp_credentials as mc
    entry = {'type': 'remote', 'url': 'https://e', 'enabled': True}
    assert mc._rewrite_workspace_entry(str(tmp_path), 'x', entry) is False    # 没有文件
    (Path(tmp_path) / 'opencode.json').write_text('not json', encoding='utf-8')
    assert mc._rewrite_workspace_entry(str(tmp_path), 'x', entry) is False    # 文件损坏


def test_push_session_entry_rewrites_file_and_pushes_runtime_config(tmp_path, monkeypatch):
    """立即生效 = 文件 + 运行时推送成对（探针 S4/S5：缺任一步都不行）。"""
    import utils.mcp_credentials as mc
    from utils.mcp_servers import create_server, server_entry
    row = create_server(name='mcp-test-push', type='remote', url='https://e',
                        headers={'Authorization': 'Bearer v2'},
                        credential={'header': 'Authorization', 'refresh': _REFRESH})
    _write_ws_config(tmp_path, {'mcp-test-push': {'type': 'remote', 'url': 'https://e',
                                                  'enabled': True,
                                                  'headers': {'Authorization': 'Bearer v1'}}})
    fake = _FakeOC()
    _runtime(monkeypatch, fake, str(tmp_path))

    out = mc.push_session_entry('sess-1', row)

    assert out == {'pushed': True, 'status': 'connected', 'error': None}
    assert fake.calls == [{'directory': str(tmp_path), 'name': 'mcp-test-push',
                           'config': server_entry(row)}]
    assert _read_ws_config(tmp_path)['mcp']['mcp-test-push'] == server_entry(row)


def test_push_session_entry_keeps_file_updated_when_opencode_fails(tmp_path, monkeypatch):
    import utils.mcp_credentials as mc
    from utils.mcp_servers import create_server
    row = create_server(name='mcp-test-pushfail', type='remote', url='https://e',
                        credential={'header': 'X-Api-Key', 'refresh': _REFRESH})
    _write_ws_config(tmp_path, {'mcp-test-pushfail': {'type': 'remote', 'url': 'https://e',
                                                      'enabled': True}})
    fake = _FakeOC(status='failed', error='SSE error: Non-200 status code (401)')
    _runtime(monkeypatch, fake, str(tmp_path))

    out = mc.push_session_entry('sess-1', row)

    assert out == {'pushed': True, 'status': 'failed',
                   'error': 'SSE error: Non-200 status code (401)'}
    fake.raise_exc = RuntimeError('oc down')
    out = mc.push_session_entry('sess-1', row)
    assert out['pushed'] is False and out['error'] == 'RuntimeError'
    assert _read_ws_config(tmp_path)['mcp']['mcp-test-pushfail']['oauth'] is False   # 文件仍已更新


def _managed(name, token):
    from utils.mcp_servers import create_server
    return create_server(name=name, type='remote', url='https://e',
                         headers={'Authorization': 'Bearer ' + token},
                         credential={'header': 'Authorization', 'prefix': 'Bearer ',
                                     'refresh': _REFRESH})


def _entry(url='https://e', token=None, **extra):
    entry = {'type': 'remote', 'url': url, 'enabled': True, **extra}
    if token is not None:
        entry['headers'] = {'Authorization': 'Bearer ' + token}
    return entry


def test_ensure_session_mcp_fresh_aligns_only_stale_managed_entries(tmp_path, monkeypatch):
    import utils.mcp_credentials as mc
    managed = _managed('mcp-test-align', 'v2')               # 库里已是 v2
    from utils.mcp_servers import create_server
    create_server(name='mcp-test-align-plain', type='remote', url='https://p',
                  headers={'X-Plain': 'x'})
    platform = _entry('https://platform/mcp?token=t')
    stale = _entry(token='v1')                               # 工作区还是 v1
    plain = _entry('https://p', headers={'X-Plain': 'older'})
    _write_ws_config(tmp_path, {'check-manage': platform, 'mcp-test-align': stale,
                                'mcp-test-align-plain': plain})
    fake = _FakeOC()
    _runtime(monkeypatch, fake, str(tmp_path))

    aligned = mc.ensure_session_mcp_fresh('sess-1', str(tmp_path))

    assert aligned == ['mcp-test-align']
    assert fake.calls == [{'directory': str(tmp_path), 'name': 'mcp-test-align',
                           'config': mc.server_entry(managed)}]
    cfg = _read_ws_config(tmp_path)
    assert cfg['mcp']['mcp-test-align'] == mc.server_entry(managed)
    assert cfg['mcp']['mcp-test-align-plain'] == plain       # 非托管服务不动
    assert cfg['mcp']['check-manage'] == platform
    assert mc.ensure_session_mcp_fresh('sess-1', str(tmp_path)) == []   # 幂等
    assert len(fake.calls) == 1


def test_ensure_session_mcp_fresh_does_not_add_servers_missing_from_workspace(tmp_path, monkeypatch):
    """存量工作区不带的服务不往里加（沿用「已有工作区不为新增服务改写」的语义）。"""
    import utils.mcp_credentials as mc
    _managed('mcp-test-absent', 'v1')
    _write_ws_config(tmp_path, {'check-manage': _entry('https://platform/mcp?token=t')})
    fake = _FakeOC()
    _runtime(monkeypatch, fake, str(tmp_path))

    assert mc.ensure_session_mcp_fresh('sess-1', str(tmp_path)) == []
    assert fake.calls == []
    assert set(_read_ws_config(tmp_path)['mcp']) == {'check-manage'}


def test_ensure_session_mcp_fresh_never_raises(tmp_path, monkeypatch):
    """回合前对齐是旁路：任何失败都不能挡住发送。"""
    import utils.mcp_credentials as mc
    import utils.mcp_servers
    _managed('mcp-test-boom', 'v2')
    _write_ws_config(tmp_path, {'mcp-test-boom': _entry(token='v1')})
    fake = _FakeOC(raise_exc=ConnectionError('oc down'))
    _runtime(monkeypatch, fake, str(tmp_path))
    assert mc.ensure_session_mcp_fresh('sess-1', str(tmp_path)) == ['mcp-test-boom']
    monkeypatch.setattr(utils.mcp_servers, 'list_servers',
                        lambda: (_ for _ in ()).throw(RuntimeError('db down')))
    assert mc.ensure_session_mcp_fresh('sess-1', str(tmp_path)) == []
    assert mc.ensure_session_mcp_fresh('sess-1', str(tmp_path / 'nope')) == []


def test_refresh_pushes_new_value_to_the_calling_session(tmp_path, monkeypatch):
    import utils.mcp_credentials as mc
    row = _managed_server()
    _script(monkeypatch, ['FRESH'])
    _write_ws_config(tmp_path, {'mcp-test-refresh': _entry(token='stale')})
    fake = _FakeOC()
    _runtime(monkeypatch, fake, str(tmp_path))

    out = mc.refresh_credential(row['id'], by='llm', session_id='sess-1')

    assert out['status'] == 'refreshed'
    assert out['session'] == {'pushed': True, 'status': 'connected', 'error': None}
    assert fake.calls[0]['config']['headers']['Authorization'] == 'Bearer FRESH'
    assert fake.calls[0]['config']['oauth'] is False
    assert _read_ws_config(tmp_path)['mcp']['mcp-test-refresh'] == fake.calls[0]['config']


def test_refresh_in_cooldown_still_reconnects_the_calling_session(tmp_path, monkeypatch):
    """值没变（冷却窗口内复用）也要重连：模型是因为鉴权失败才来的。"""
    import utils.mcp_credentials as mc
    row = _managed_server()
    _script(monkeypatch, ['FRESH'])
    fake = _FakeOC()
    _runtime(monkeypatch, fake, str(tmp_path))
    _write_ws_config(tmp_path, {'mcp-test-refresh': _entry(token='stale')})

    mc.refresh_credential(row['id'], by='scheduler')
    out = mc.refresh_credential(row['id'], by='llm', session_id='sess-1')

    assert out['status'] == 'cooldown'
    assert out['session']['pushed'] is True and len(fake.calls) == 1
    assert fake.calls[0]['config']['headers']['Authorization'] == 'Bearer FRESH'


# ---------------------------------------------------------------- OpenCode 客户端
def _ok(payload):
    from unittest.mock import MagicMock
    resp = MagicMock()
    resp.status_code = 200
    resp.json.return_value = payload
    resp.raise_for_status = MagicMock()
    return resp


def test_opencode_client_push_mcp_is_the_runtime_add_call():
    """POST /mcp（add）：按 directory 作用域，body={name, config}，返回该服务的状态。"""
    from unittest.mock import patch
    with patch('utils.opencode_client.requests.post',
               return_value=_ok({'credprobe': {'status': 'connected'}})) as post:
        from utils.opencode_client import OpenCodeClient
        out = OpenCodeClient('http://127.0.0.1:4096').push_mcp(
            '/tmp/ws', 'credprobe', {'type': 'remote', 'url': 'https://x', 'enabled': True})
    args, kwargs = post.call_args
    assert args[0].endswith('/mcp')
    assert kwargs['params'] == {'directory': '/tmp/ws'}
    assert kwargs['json'] == {'name': 'credprobe',
                              'config': {'type': 'remote', 'url': 'https://x', 'enabled': True}}
    assert kwargs['timeout'] <= 10          # 推送会阻塞在上游连接上，不能拖住发送路径
    assert out == {'status': 'connected'}


def test_opencode_client_push_mcp_returns_failure_status_without_raising():
    from unittest.mock import patch
    failed = {'credprobe': {'status': 'failed', 'error': 'SSE error: Non-200 status code (401)'}}
    with patch('utils.opencode_client.requests.post', return_value=_ok(failed)):
        from utils.opencode_client import OpenCodeClient
        out = OpenCodeClient('http://127.0.0.1:4096').push_mcp('/tmp/ws', 'credprobe', {})
    assert out['status'] == 'failed' and '401' in out['error']


def test_opencode_v2_push_mcp_is_explicitly_unsupported():
    """V2 没有实测过的对应端点：显式报不支持，调用方回落为只改工作区文件。"""
    from utils.opencode_client_v2 import OpenCodeClientV2
    from utils.runtime.base import RuntimeCapabilityError
    with pytest.raises(RuntimeCapabilityError):
        OpenCodeClientV2('http://127.0.0.1:4196').push_mcp('C:/ws', 'credprobe', {})


@pytest.mark.parametrize('url', [
    'ftp://127.0.0.1:4096/mcp',              # 协议
    'http://user:pw@127.0.0.1:4096/mcp',     # userinfo
    'http://10.0.0.5:4096/mcp',              # 私网上的 OpenCode：契约是同机
    'http://169.254.169.254/mcp',            # 云元数据
])
def test_opencode_push_target_rejects_non_loopback(url):
    from utils.opencode_client import push_target_allowed
    assert push_target_allowed(url)[0] is False


def test_opencode_push_target_allows_loopback_only():
    from utils.opencode_client import push_target_allowed
    assert push_target_allowed('http://127.0.0.1:4096/mcp') == (True, '')
    assert push_target_allowed('http://[::1]:4096/mcp')[0] is True


def test_opencode_push_mcp_refuses_non_loopback_without_calling_out():
    from unittest.mock import patch
    from utils.opencode_client import OpenCodeClient, OpenCodeError
    with patch('utils.opencode_client.requests.post') as post:
        with pytest.raises(OpenCodeError):
            OpenCodeClient('http://10.0.0.5:4096').push_mcp('/tmp/ws', 'x', {})
    assert post.called is False

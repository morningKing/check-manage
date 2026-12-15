"""外部 MCP 请求头凭据托管：配置存取 / 刷新脚本 / 热生效 / 定时兜底。

场景：管理员登记的个人 MCP 用请求头携带会过期的凭据。平台把「哪个请求头是凭据、
新值怎么来」挂在服务上；模型在工具调用里看到 Unauthorized 时调用
mcp_credential_refresh，平台跑脚本取新值并让它在当前会话立即生效。
OpenCode 侶为事实见 e2e/manual/mcp-credential-probe/README.md。
"""
import importlib.util
import json
import os
import sys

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

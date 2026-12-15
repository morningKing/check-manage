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

"""外部 MCP 请求头凭据的定时兜底调度器（真库）。

沿用 ai_scan_scheduler 的骨架：每分钟 tick + DB 租约（多实例只跑一份）+ 按服务
加锁。硬约束：只更新库，绝不向运行中的会话推送——推送会让某一步已解析的工具
调用得到 Not connected（探针 S6）；各会话在回合边界自行对齐。
"""
import os
import sys
from datetime import datetime, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

_NOW = datetime(2026, 12, 15, 12, 0, 0, tzinfo=timezone.utc)


def _script(value='FRESH'):
    return {'type': 'command', 'command': [sys.executable, '-c', f'print("{value}")']}


@pytest.fixture(autouse=True)
def _clean(db_conn):
    yield
    with db_conn.cursor() as cur:
        cur.execute("DELETE FROM ai_mcp_servers WHERE name LIKE 'mcp-test-%'")
    db_conn.commit()


def _server(name, **credential):
    from utils.mcp_servers import create_server
    base = {'header': 'X-Api-Key', 'refresh': _script(), 'trigger': 'always',
            'autoRefresh': {'enabled': True, 'intervalMinutes': 10}}
    return create_server(name=name, type='remote', url='https://e',
                         headers={'X-Api-Key': 'old'}, credential={**base, **credential})


def test_is_due_follows_check_interval():
    from utils.mcp_credential_scheduler import _is_due
    cred = {'autoRefresh': {'enabled': True, 'intervalMinutes': 10}}
    assert _is_due(cred, _NOW) is True                                  # 从未检查过
    checked = {**cred, 'lastCheckAt': '2026-12-15T11:55:00+00:00'}
    assert _is_due(checked, _NOW) is False                              # 5 分钟前查过
    assert _is_due({**cred, 'lastCheckAt': '2026-12-15T11:49:00+00:00'}, _NOW) is True
    assert _is_due({'autoRefresh': {'enabled': False}}, _NOW) is False
    assert _is_due({}, _NOW) is False


def test_auto_refresh_runs_script_when_needed():
    from utils.mcp_credential_scheduler import auto_refresh
    from utils.mcp_servers import get_server
    row = _server('mcp-test-sched-run')
    out = auto_refresh(row, now=_NOW)
    assert out == {'server': 'mcp-test-sched-run', 'action': 'refreshed', 'version': 1}
    stored = get_server(row['id'])
    assert stored['headers']['X-Api-Key'] == 'FRESH'
    assert stored['credential']['lastRefreshBy'] == 'scheduler'
    assert stored['credential']['lastCheckAt'].startswith('2026-12-15T12:00:00')


def test_auto_refresh_skips_when_credential_still_valid(monkeypatch):
    import utils.mcp_credentials as mc
    from utils.mcp_credential_scheduler import auto_refresh
    from utils.mcp_servers import get_server
    row = _server('mcp-test-sched-skip', trigger='probe')
    probed = []
    monkeypatch.setattr(mc, 'probe_credential', lambda server: probed.append(server['name']) or 'ok')
    out = auto_refresh(row, now=_NOW)
    assert out['action'] == 'skipped' and probed == ['mcp-test-sched-skip']
    stored = get_server(row['id'])
    assert stored['headers']['X-Api-Key'] == 'old'                      # 没跑脚本
    assert stored['credential']['lastCheckAt']                          # 但记了「上次检查」


def test_auto_refresh_records_failure_without_raising():
    from utils.mcp_credential_scheduler import auto_refresh
    from utils.mcp_servers import get_server
    row = _server('mcp-test-sched-fail',
                  refresh={'type': 'command',
                           'command': [sys.executable, '-c', 'import sys; sys.exit(3)']})
    out = auto_refresh(row, now=_NOW)
    assert out['action'] == 'failed' and '退出码 3' in out['error']
    stored = get_server(row['id'])
    assert stored['headers']['X-Api-Key'] == 'old'
    assert stored['credential']['lastStatus'] == 'failed'


def test_auto_refresh_ignores_disabled():
    from utils.mcp_credential_scheduler import auto_refresh
    row = _server('mcp-test-sched-off', autoRefresh={'enabled': False})
    assert auto_refresh(row, now=_NOW)['action'] == 'disabled'
    assert get_stale(row)


def get_stale(row):
    from utils.mcp_servers import get_server
    return get_server(row['id'])['credential']['lastCheckAt'] is None


def test_auto_refresh_never_pushes_to_sessions(monkeypatch):
    import utils.mcp_credentials as mc
    from utils.mcp_credential_scheduler import auto_refresh
    pushes = []
    monkeypatch.setattr(mc, 'push_session_entry',
                        lambda session_id, server: pushes.append(session_id))
    auto_refresh(_server('mcp-test-sched-nopush'), now=_NOW)
    assert pushes == []


def _lease(monkeypatch, ok):
    import utils.execution_lease as el
    monkeypatch.setattr(el, 'acquire',
                        lambda key, owner, lease_kind=None, **kw: (ok, 1 if ok else 0))


def test_tick_needs_lease_and_runs_only_due_servers(monkeypatch):
    import utils.mcp_credential_scheduler as sched
    from utils.mcp_servers import get_server
    _server('mcp-test-sched-due')
    not_due = _server('mcp-test-sched-notdue', autoRefresh={'enabled': True,
                                                            'intervalMinutes': 600})
    # 用真实当前时刻作为「刚检查过」：_tick 内部取 datetime.now(utc)，
    # 固定 _NOW 在跨天后会超过 600min 间隔而被当成到期（时间依赖测试）。
    sched.auto_refresh(not_due, now=datetime.now(timezone.utc))  # 刚检查过 → 不到期
    assert get_server(not_due['id'])['credential']['lastCheckAt']
    ran = []
    monkeypatch.setattr(sched, 'auto_refresh', lambda server, now=None: ran.append(server['name']))

    _lease(monkeypatch, ok=False)
    sched._tick()
    assert ran == []                                       # 抢不到租约：什么都不做

    _lease(monkeypatch, ok=True)
    sched._tick()
    assert ran == ['mcp-test-sched-due']


def test_tick_continues_when_one_server_fails(monkeypatch):
    import utils.mcp_credential_scheduler as sched
    _server('mcp-test-sched-boom')
    _server('mcp-test-sched-next')
    seen = []

    def fake(server, now=None):
        seen.append(server['name'])
        if server['name'].endswith('boom'):
            raise RuntimeError('unexpected')
    monkeypatch.setattr(sched, 'auto_refresh', fake)
    _lease(monkeypatch, ok=True)
    sched._tick()
    assert sorted(seen) == ['mcp-test-sched-boom', 'mcp-test-sched-next']


def test_start_uses_interval_worker_every_minute_and_needs_lease(monkeypatch):
    import utils.mcp_credential_scheduler as sched

    class _FakeWorker:
        def __init__(self, fn, interval_sec, **kw):
            self.fn, self.interval_sec, self.kwargs, self.started = fn, interval_sec, kw, False

        def start(self):
            self.started = True

    monkeypatch.setattr(sched, 'IntervalWorker', _FakeWorker)
    sched._scheduler = None

    _lease(monkeypatch, ok=False)
    sched.start_mcp_credential_scheduler(None)
    assert sched._scheduler is None                         # 抢不到调度租约：本进程不启动

    _lease(monkeypatch, ok=True)
    sched.start_mcp_credential_scheduler(None)
    worker = sched._scheduler
    assert worker is not None and worker.started
    assert worker.fn is sched._tick and worker.interval_sec == 60
    assert worker.kwargs['name'] == 'mcp-credential-tick'
    sched._scheduler = None

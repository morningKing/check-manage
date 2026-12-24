"""server/scripts/recover_component.py 按角色恢复进程的单元测试。"""
import json
import os
import sys
from types import SimpleNamespace

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from scripts import recover_component as rc  # noqa: E402
from utils import opencode_global  # noqa: E402


class _Proc:
    def __init__(self, pid=101, exit_code=None):
        self.pid = pid
        self._exit_code = exit_code

    def poll(self):
        return self._exit_code


def _fake_proxy(**overrides):
    base = dict(
        BACKEND_URL='http://127.0.0.1:3001',
        MCP_HEALTH_URL='http://127.0.0.1:3003/health',
        _split=True,
        calls=[],
    )

    def wait_for_backend(url, timeout=15):
        base['calls'].append(('wait_backend', url, timeout))
        return base.get('backend_healthy', False)

    def start_backend(append_log=False):
        base['calls'].append(('start_backend', append_log))
        return _Proc(pid=11)

    def wait_for_openapi_backend(timeout=15):
        base['calls'].append(('wait_openapi', timeout))
        return base.get('openapi_healthy', False)

    def start_openapi_backend(append_log=False):
        base['calls'].append(('start_openapi', append_log))
        return _Proc(pid=22)

    def _openapi_split_enabled():
        return base['_split']

    def wait_for_mcp(url, timeout=15):
        base['calls'].append(('wait_mcp', url, timeout))
        return base.get('mcp_healthy', False)

    def start_mcp(append_log=False):
        base['calls'].append(('start_mcp', append_log))
        return None if base.get('mcp_none') else _Proc(pid=33)

    base.update(wait_for_backend=wait_for_backend, start_backend=start_backend,
                wait_for_openapi_backend=wait_for_openapi_backend,
                start_openapi_backend=start_openapi_backend,
                _openapi_split_enabled=_openapi_split_enabled,
                wait_for_mcp=wait_for_mcp, start_mcp=start_mcp)
    base.update(overrides)
    return SimpleNamespace(**base)


def test_backend_already_healthy_does_not_spawn():
    proxy = _fake_proxy(backend_healthy=True)
    res = rc.recover_backend(proxy)
    assert res == {'ok': True, 'alreadyRunning': True}
    assert ('start_backend', True) not in proxy.calls


def test_backend_spawn_and_wait_success_and_failure(monkeypatch):
    proxy = _fake_proxy()
    monkeypatch.setattr(rc, '_READY_TIMEOUT_SEC', 1.0)
    monkeypatch.setattr(rc, '_PROBE_TIMEOUT_SEC', 0.1)
    results = iter([False, True])
    monkeypatch.setattr(proxy, 'wait_for_backend',
                        lambda url, timeout=15: next(results))
    res = rc.recover_backend(proxy)
    assert res == {'ok': True, 'pid': 11}

    # 拉起后未就绪：带 exit 提示
    proxy2 = _fake_proxy()
    monkeypatch.setattr(proxy2, 'start_backend',
                        lambda append_log=False: _Proc(pid=12, exit_code=3))
    monkeypatch.setattr(proxy2, 'wait_for_backend', lambda url, timeout=15: False)
    res2 = rc.recover_backend(proxy2)
    assert res2['ok'] is False and 'exit=3' in res2['message'] and res2['pid'] == 12


def test_openapi_requires_split_flag():
    proxy = _fake_proxy(_split=False)
    res = rc.recover_openapi(proxy)
    assert res['ok'] is False and 'OPENAPI_SPLIT' in res['message']
    assert proxy.calls == []


def test_openapi_spawns_only_when_unhealthy(monkeypatch):
    monkeypatch.setattr(rc, '_READY_TIMEOUT_SEC', 1.0)
    monkeypatch.setattr(rc, '_PROBE_TIMEOUT_SEC', 0.1)
    proxy = _fake_proxy(openapi_healthy=True)
    assert rc.recover_openapi(proxy) == {'ok': True, 'alreadyRunning': True}

    calls = {'wait': 0}

    def wait_openapi(timeout=15):
        calls['wait'] += 1
        return calls['wait'] > 1 and timeout > 0.5

    proxy2 = _fake_proxy()
    monkeypatch.setattr(proxy2, 'wait_for_openapi_backend', wait_openapi)
    res = rc.recover_openapi(proxy2)
    assert res == {'ok': True, 'pid': 22}


def test_mcp_missing_main_and_success(monkeypatch):
    monkeypatch.setattr(rc, '_READY_TIMEOUT_SEC', 1.0)
    monkeypatch.setattr(rc, '_PROBE_TIMEOUT_SEC', 0.1)
    proxy = _fake_proxy(mcp_none=True)
    res = rc.recover_mcp(proxy)
    assert res['ok'] is False and 'main.py' in res['message']

    counts = {'wait': 0}

    def wait_mcp(url, timeout=15):
        counts['wait'] += 1
        return counts['wait'] > 1

    proxy2 = _fake_proxy()
    monkeypatch.setattr(proxy2, 'wait_for_mcp', wait_mcp)
    assert rc.recover_mcp(proxy2) == {'ok': True, 'pid': 33}


def test_opencode_healthy_and_restart_paths(monkeypatch):
    monkeypatch.setattr(opencode_global, 'serve_health',
                        lambda: {'healthy': True, 'version': '1.2.3'})
    res = rc.recover_opencode(_fake_proxy())
    assert res == {'ok': True, 'alreadyRunning': True, 'version': '1.2.3'}

    monkeypatch.setattr(opencode_global, 'serve_health',
                        lambda: {'healthy': False, 'version': None})
    monkeypatch.setattr(opencode_global, 'restart_serve',
                        lambda: {'ok': True, 'pid': 55, 'version': '1.2.4'})
    res2 = rc.recover_opencode(_fake_proxy())
    assert res2 == {'ok': True, 'pid': 55, 'version': '1.2.4'}

    def raise_external():
        raise opencode_global.OpenCodeGlobalError('EXTERNAL_PROCESS', '外部进程占用')

    monkeypatch.setattr(opencode_global, 'restart_serve', raise_external)
    res3 = rc.recover_opencode(_fake_proxy())
    assert res3 == {'ok': False, 'message': '外部进程占用'}


def test_recover_dispatch_and_main_marker(monkeypatch, capsys):
    proxy = _fake_proxy()
    assert rc.recover('bogus', proxy_mod=proxy)['ok'] is False
    monkeypatch.setattr(rc, 'recover_backend', lambda mod: {'ok': True, 'pid': 9})
    assert rc.recover('backend', proxy_mod=proxy) == {'ok': True, 'pid': 9}

    monkeypatch.setattr(rc, 'recover', lambda role: {'ok': True, 'pid': 7})
    code = rc.main(['backend'])
    out = capsys.readouterr().out.strip().splitlines()[-1]
    assert code == 0
    assert out.startswith(rc.MARKER)
    payload = json.loads(out[len(rc.MARKER):])
    assert payload == {'role': 'backend', 'ok': True, 'pid': 7}

    code_bad = rc.main(['nope'])
    out_bad = capsys.readouterr().out.strip().splitlines()[-1]
    assert code_bad == 2
    assert json.loads(out_bad[len(rc.MARKER):])['ok'] is False

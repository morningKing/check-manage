"""proxy.py：对外 AI 接口独立进程的路由、启动器与拒连回退。"""
import inspect
import io
import os
import socket
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import proxy


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    monkeypatch.delenv('OPENAPI_SPLIT', raising=False)
    monkeypatch.setenv('OPENAPI_PORT', '3004')
    proxy._openapi_state.update(up=False, down_logged_at=0.0)
    yield
    proxy._openapi_state.update(up=False, down_logged_at=0.0)


# --- 开关与端口 -----------------------------------------------------------------

def test_split_is_off_by_default_and_env_turns_it_on(monkeypatch):
    assert proxy._openapi_split_enabled() is False
    monkeypatch.setenv('OPENAPI_SPLIT', '1')
    assert proxy._openapi_split_enabled() is True


def test_openapi_url_follows_env_port(monkeypatch):
    monkeypatch.setenv('OPENAPI_PORT', '3011')
    assert proxy._openapi_url() == 'http://127.0.0.1:3011'


def test_port_conflict_is_detected(monkeypatch):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')
    monkeypatch.setenv('OPENAPI_PORT', '3001')
    assert proxy._openapi_port_conflict() == 'BACKEND_URL'
    monkeypatch.setenv('OPENAPI_PORT', '3004')
    assert proxy._openapi_port_conflict() is None


# --- 路由 -----------------------------------------------------------------------

def test_is_openapi_path_only_matches_split_prefixes():
    for p in ('/api/v1/ai-batches', '/api/v1/ai-batches/abc/events?afterSeq=0',
              '/api/v1/ai-sessions/s1/cancel', '/api/v1/prompt-templates'):
        assert proxy._is_openapi_path(p), p
    for p in ('/api/v1/memories', '/api/v1/collections/devices', '/api/v1/ai-approvals',
              '/api/ai/chat/sessions', '/api/v1/ai-batches-extra'):
        assert not proxy._is_openapi_path(p), p


def test_upstream_base_routes_split_prefixes_only_while_up(monkeypatch):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')
    assert proxy._upstream_base('/api/v1/ai-batches') == 'http://127.0.0.1:3001'
    proxy._openapi_state['up'] = True
    assert proxy._upstream_base('/api/v1/ai-batches/x?pageSize=20') == 'http://127.0.0.1:3004'
    assert proxy._upstream_base('/api/v1/memories') == 'http://127.0.0.1:3001'
    assert proxy._upstream_base('/api/ai/chat/sessions') == 'http://127.0.0.1:3001'


# --- 目标校验 -------------------------------------------------------------------

def test_target_allowed_only_accepts_loopback_http():
    ok, _ = proxy._openapi_target_allowed('http://127.0.0.1:3004/v1/ai-batches')
    assert ok
    assert proxy._openapi_target_allowed('https://127.0.0.1:3004/')[0] is False
    assert proxy._openapi_target_allowed('http://10.0.0.5:3004/')[0] is False
    assert proxy._openapi_target_allowed('http://user:pw@127.0.0.1:3004/')[0] is False
    assert proxy._openapi_target_allowed('http://localhost:3004/')[0] is False


# --- 启动器 ---------------------------------------------------------------------

def test_start_openapi_backend_passes_env_and_binds_loopback(monkeypatch, tmp_path):
    captured = {}

    class _Popen:
        def __init__(self, argv, **kw):
            captured['argv'] = argv
            captured['kw'] = kw

    monkeypatch.setattr(proxy.subprocess, 'Popen', _Popen)
    monkeypatch.setattr(proxy.opencode_launch, 'child_env', lambda: {'PATH': 'x'})
    monkeypatch.setattr(proxy, 'OPENAPI_LOG', str(tmp_path / 'proxy-openapi.log'))
    monkeypatch.setenv('OPENAPI_PORT', '3011')
    monkeypatch.setenv('OPENAPI_THREADS', '9')
    monkeypatch.delenv('DB_POOL_MAXCONN', raising=False)

    proxy.start_openapi_backend()

    cmd = ' '.join(captured['argv'])
    assert 'import openapi_app' in cmd and 'port=3011' in cmd
    assert 'threads=9' in cmd and 'host="127.0.0.1"' in cmd
    env = captured['kw']['env']
    assert env['DB_POOL_MAXCONN'] == '14'
    assert env['DB_POOL_MAIN_MAXCONN'] == '72'
    assert env['BACKEND_THREADS'] == '9'
    assert env['FLASK_DEBUG'] == '0'


def test_wait_for_openapi_backend_200_and_probe_path(monkeypatch):
    seen = []

    class _Resp:
        status = 200

        def read(self, n=-1):
            return b'{}'

    class _Conn:
        def __init__(self, host, port, timeout=None):
            seen.append((host, port))

        def request(self, method, path, body=None, headers=None):
            seen.append((method, path))

        def getresponse(self):
            return _Resp()

        def close(self):
            pass

    monkeypatch.setattr(proxy.http.client, 'HTTPConnection', _Conn)
    assert proxy.wait_for_openapi_backend() is True
    assert seen == [('127.0.0.1', 3004), ('GET', '/healthz')]


# --- 拒连回退（真实 ProxyHandler 方法 + 假上游）-----------------------------------

def _handler(path):
    h = proxy.ProxyHandler.__new__(proxy.ProxyHandler)
    h.path, h.command, h.headers = path, 'GET', {}
    h.rfile, h.wfile = io.BytesIO(b''), io.BytesIO()
    h.sent = []
    h.send_response = lambda status, message=None: h.sent.append(status)
    h.send_header = lambda k, v: h.sent.append((k, v))
    h.end_headers = lambda: None
    return h


class _Resp:
    def __init__(self, body, status=200, headers=None):
        self._b, self.status = body, status
        self._h = headers or [('Content-Type', 'application/json')]

    def read(self, n=-1):
        return self._b

    def getheaders(self):
        return list(self._h)

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def _fake_conn_factory(behavior):
    """behavior 为 'refused' / 'timeout'（在 request 时抛）或 _Resp 实例（直接当响应）。
    返回 (假 HTTPConnection 类, 调用记录)。"""
    calls = []

    class _Conn:
        def __init__(self, host, port, timeout=None):
            calls.append(('connect', host, port))

        def request(self, method, path, body=None, headers=None):
            calls.append(('request', method, path))
            if behavior == 'refused':
                raise ConnectionRefusedError(10061, 'refused')
            if behavior == 'timeout':
                raise socket.timeout('timed out')

        def getresponse(self):
            return behavior

        def close(self):
            pass

    return _Conn, calls


def test_connect_refused_falls_back_to_main_and_flips_state(monkeypatch, capsys):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')
    proxy._openapi_state['up'] = True
    h = _handler('/api/v1/ai-batches/abc')
    conn_cls, calls = _fake_conn_factory('refused')
    monkeypatch.setattr(proxy.http.client, 'HTTPConnection', conn_cls)
    main_seen = []

    def fake_urlopen(req, timeout=None):
        main_seen.append(req.full_url)
        return _Resp(b'{"role":"main"}')

    monkeypatch.setattr(proxy.urllib.request, 'urlopen', fake_urlopen)
    h._proxy_to_backend()
    assert calls == [('connect', '127.0.0.1', 3004),
                     ('request', 'GET', '/v1/ai-batches/abc')]
    assert main_seen == ['http://127.0.0.1:3001/v1/ai-batches/abc']
    assert 200 in h.sent
    assert proxy._openapi_state['up'] is False
    assert '[ERROR]' in capsys.readouterr().out


def test_upstream_timeout_does_not_fall_back(monkeypatch):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')
    proxy._openapi_state['up'] = True
    h = _handler('/api/v1/ai-batches/abc')
    conn_cls, calls = _fake_conn_factory('timeout')
    monkeypatch.setattr(proxy.http.client, 'HTTPConnection', conn_cls)
    monkeypatch.setattr(proxy.urllib.request, 'urlopen',
                        lambda *a, **kw: pytest.fail('超时不应回退主后端'))
    h._proxy_to_backend()
    assert calls == [('connect', '127.0.0.1', 3004),
                     ('request', 'GET', '/v1/ai-batches/abc')]
    assert 502 in h.sent
    assert proxy._openapi_state['up'] is True


def test_role_header_passes_through_on_http_errors(monkeypatch):
    proxy._openapi_state['up'] = True
    h = _handler('/api/v1/ai-batches')
    resp = _Resp(b'{"error":"Missing API key"}', status=401,
                 headers=[('Content-Type', 'application/json'),
                          ('X-Backend-Role', 'openapi')])
    conn_cls, _calls = _fake_conn_factory(resp)
    monkeypatch.setattr(proxy.http.client, 'HTTPConnection', conn_cls)
    monkeypatch.setattr(proxy.urllib.request, 'urlopen',
                        lambda *a, **kw: pytest.fail('401 不应回退主后端'))
    h._proxy_to_backend()
    assert 401 in h.sent
    assert ('X-Backend-Role', 'openapi') in h.sent


def test_split_paths_go_to_openapi_through_the_dispatch(monkeypatch):
    """经 _proxy_to_backend 顶部派发进入独立进程（而非主后端）。"""
    proxy._openapi_state['up'] = True
    h = _handler('/api/v1/prompt-templates')
    resp = _Resp(b'{"tasks":[]}')
    conn_cls, calls = _fake_conn_factory(resp)
    monkeypatch.setattr(proxy.http.client, 'HTTPConnection', conn_cls)
    monkeypatch.setattr(proxy.urllib.request, 'urlopen',
                        lambda *a, **kw: pytest.fail('拆分前缀应走独立进程'))
    h._proxy_to_backend()
    assert calls[-1] == ('request', 'GET', '/v1/prompt-templates')
    assert 200 in h.sent


def test_target_check_failure_returns_502_without_connecting(monkeypatch):
    proxy._openapi_state['up'] = True
    h = _handler('/api/v1/ai-batches')
    monkeypatch.setattr(proxy, '_openapi_target_allowed', lambda url: (False, '测试拒绝'))
    monkeypatch.setattr(proxy.http.client, 'HTTPConnection',
                        lambda *a, **kw: pytest.fail('校验失败不应建立连接'))
    h._proxy_to_backend()
    assert 502 in h.sent


def test_source_invariants_that_other_tests_lock():
    src = inspect.getsource(proxy.ProxyHandler._proxy_to_backend)
    assert 'X-Visitor-Id' in src and '_upstream_timeout' in src


# --- 指纹与残留清理 ---------------------------------------------------------------

def test_openapi_fingerprint_is_the_missing_api_key_401():
    assert proxy._FINGERPRINT_PROBE_PATHS['OPENAPI_URL'] == ('/v1/ai-batches',)
    ok, detail = proxy._fingerprint_ok(
        'OPENAPI_URL', 401, b'{"error":"Missing API key"}')
    assert ok, detail
    assert proxy._fingerprint_ok('OPENAPI_URL', 200, b'{}')[0] is False
    # 主后端的「未登录」401 不算独立进程的指纹
    assert proxy._fingerprint_ok(
        'OPENAPI_URL', 401, '{"error":"未登录"}'.encode())[0] is False


def _patch_world_isolated(monkeypatch, *, listeners, procs, probe_results=None):
    """自包含的最小 fake：隔离端口 + 假快照/监听者/树杀/探测。
    listeners 是 {port: [pid]}，会被 fake 树杀就地修改。返回 (probes, kills)。"""
    from types import SimpleNamespace
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3011')
    monkeypatch.setattr(proxy, 'MCP_HEALTH_URL', 'http://127.0.0.1:3013/health')
    monkeypatch.setattr(proxy, 'OPENCODE_BASE_URL', 'http://127.0.0.1:3016')
    monkeypatch.setattr(proxy, 'SE_WS_PORT', 1234)
    monkeypatch.setattr(proxy, 'PROXY_PORT', 8080)
    monkeypatch.setenv('PROXY_AUTOCLEAN', '1')
    monkeypatch.setattr(proxy, '_stale_check', SimpleNamespace(
        snapshot_processes=lambda: dict(procs),
        _cmdline_one=lambda pid: (procs.get(pid) or {}).get('cmd', '')))
    kills, probes = [], []
    plays = list(probe_results or [])

    def fake_kill(pid, snap):
        kills.append(pid)
        for pids in listeners.values():      # /T 树杀：被杀者与其直接子进程一起消失
            pids[:] = [p for p in pids
                       if p != pid and (procs.get(p) or {}).get('parent') != pid]
        return (True, '')

    monkeypatch.setattr(proxy, '_stack_stop', SimpleNamespace(_kill_tree=fake_kill))
    monkeypatch.setattr(proxy, '_probe_fingerprint',
                        lambda role, port: probes.append((role, port))
                        or (plays.pop(0) if plays else (False, '无剧本')))
    monkeypatch.setattr(proxy, 'serve_listener_pids',
                        lambda port: list(listeners.get(port, [])))
    return probes, kills


def _orphan_on_3004():
    return ({3004: [77]},
            {77: {'parent': 0, 'created': 1.0, 'cmd': 'python -c import openapi_app'}})


def test_prestart_cleanup_ignores_openapi_port_when_split_is_off(monkeypatch, capsys):
    listeners, procs = _orphan_on_3004()
    probes, kills = _patch_world_isolated(monkeypatch, listeners=listeners, procs=procs)
    proxy.prestart_cleanup()
    assert kills == [] and probes == []
    assert 'OPENAPI_URL' not in capsys.readouterr().out


def test_prestart_cleanup_kills_orphaned_openapi_process_when_split_is_on(monkeypatch, capsys):
    monkeypatch.setenv('OPENAPI_SPLIT', '1')
    listeners, procs = _orphan_on_3004()
    probes, kills = _patch_world_isolated(monkeypatch, listeners=listeners, procs=procs)
    proxy.prestart_cleanup()
    out = capsys.readouterr().out
    assert kills == [77]                        # 父已死：按孤儿清理，不过指纹
    assert probes == []
    assert '清理孤儿残留 pid=77 :3004（OPENAPI_URL' in out


def test_prestart_cleanup_probes_live_parent_openapi_listener(monkeypatch):
    monkeypatch.setenv('OPENAPI_SPLIT', '1')
    listeners = {3004: [77]}
    procs = {77: {'parent': 76, 'created': 2.0, 'cmd': 'x'},
             76: {'parent': 1, 'created': 1.0, 'cmd': '.venv main.py'}}
    probes, kills = _patch_world_isolated(
        monkeypatch, listeners=listeners, procs=procs,
        probe_results=[(True, '/v1/ai-batches 401 Missing API key 匹配')])
    proxy.prestart_cleanup()
    assert probes == [('OPENAPI_URL', 3004)]    # 父存活：先过行为指纹
    assert kills == [76]                         # 指纹吻合 → 链杀顶层包装
    assert listeners[3004] == []


def test_step_markers_are_unchanged():
    """[N/5] 被单测 / E2E / 提示文案 / 运行手册依赖：每个编号恰好出现一次。"""
    src = inspect.getsource(proxy.main)
    for n in range(1, 6):
        assert src.count(f'[{n}/5]') == 1, f'[{n}/5] 标记数量变了'


def test_openapi_reconcile_restores_routing_when_probe_recovers(monkeypatch, capsys):
    import threading
    import time

    proxy._openapi_state.update(up=False, down_logged_at=0.0)
    monkeypatch.setenv('OPENAPI_SPLIT', '1')
    stop = threading.Event()
    probes = []

    def probe():
        probes.append(1)
        return len(probes) >= 2  # 第 1 次未恢复，第 2 次恢复

    t = threading.Thread(
        target=proxy._openapi_reconcile_loop,
        kwargs=dict(interval=0.01, stop_event=stop, probe=probe),
        daemon=True)
    t.start()
    deadline = time.time() + 2
    while time.time() < deadline and not proxy._openapi_state['up']:
        time.sleep(0.01)
    stop.set()
    t.join(2.0)
    assert proxy._openapi_state['up'] is True
    assert '路由切回独立进程' in capsys.readouterr().out


def test_openapi_reconcile_skips_when_split_disabled(monkeypatch):
    import threading
    import time

    state = {'up': False, 'down_logged_at': 0.0}
    monkeypatch.setenv('OPENAPI_SPLIT', '0')
    stop = threading.Event()
    calls = []

    def probe():
        calls.append(1)
        return True

    t = threading.Thread(
        target=proxy._openapi_reconcile_loop,
        kwargs=dict(interval=0.01, stop_event=stop, probe=probe, state=state),
        daemon=True)
    t.start()
    time.sleep(0.05)
    stop.set()
    t.join(2.0)
    assert calls == [] and state['up'] is False


def test_start_openapi_backend_append_log_preserves_previous_crash(tmp_path, monkeypatch):
    log = tmp_path / 'proxy-openapi.log'
    log.write_text('old crash trace\n', encoding='utf-8')
    monkeypatch.setattr(proxy, 'OPENAPI_LOG', str(log))
    monkeypatch.setattr(proxy.opencode_launch, 'child_env', lambda: {})
    monkeypatch.setattr(proxy.subprocess, 'Popen', lambda *a, **k: object())
    proxy.start_openapi_backend(append_log=True)
    text = log.read_text(encoding='utf-8')
    assert 'old crash trace' in text and 'openapi respawn' in text

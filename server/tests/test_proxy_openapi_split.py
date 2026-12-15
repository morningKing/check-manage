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

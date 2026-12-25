import http.client
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager
from urllib.parse import urlsplit

from monitor.config import Thresholds, StackConfig, MonitorConfig
from monitor.server import create_server, check_token, log_files_payload
from monitor.store import MonitorStore
from monitor.service import MonitorService


class _FakeService:
    def __init__(self, cfg):
        self.cfg = cfg
        self.store = MonitorStore(cfg.db_path)
        self.store.record_alert_event(1000, 'cpu.high', 'warning', 'fired', 'CPU high', 90)
        self.store.record_samples(1_700_000_000_000, {'host.cpu_pct': 20.0})

    def latest_overview(self):
        return {'ts': 1000, 'status': 'ok', 'host': {'cpu_pct': 20.0}, 'alerts': [],
                'meta': {'sampleIntervalSec': 3}}

    def history(self, metrics, range_key):
        return self.store.history(metrics, range_key, now_ms=1_700_000_060_000)


def _cfg(tmp_path):
    server = tmp_path / 'server'
    server.mkdir(exist_ok=True)
    (server / 'ai-chat.log').write_text('hello\n', encoding='utf-8')
    (server / 'oc-serve.log').write_text('serve\n', encoding='utf-8')
    st = StackConfig(
        proxy_port=18080, backend_url='http://127.0.0.1:13001',
        backend_host='127.0.0.1', backend_port=13001, flask_port=13002,
        openapi_split=False, openapi_port=13004,
        mcp_health_url='http://127.0.0.1:13003/health',
        opencode_base_url='http://127.0.0.1:14096',
        db_host='127.0.0.1', db_port=15432, db_name='demo', db_user='u', db_password='p',
        chat_log_path=str(server / 'ai-chat.log'),
        log_files={'chat': str(server / 'ai-chat.log'),
                   'serve': str(server / 'oc-serve.log'),
                   'proxy-backend': str(server / 'missing.log'),
                   'proxy-mcp': str(server / 'missing.log'),
                   'proxy-se': str(server / 'missing.log'),
                   'proxy-openapi': str(server / 'missing.log')},
        log_labels={'chat': 'ai-chat.log', 'serve': 'oc-serve.log',
                    'proxy-backend': 'proxy-backend.log', 'proxy-mcp': 'proxy-mcp.log',
                    'proxy-se': 'proxy-se.log', 'proxy-openapi': 'proxy-openapi.log'},
        workspace_root='', se_ws_port=13580, backend_threads=64)
    return MonitorConfig(
        host='127.0.0.1', port=0, token='A' * 32, db_path=tmp_path / 'm.db',
        deploy_root=tmp_path, stack_env_file=tmp_path / 'server' / '.env',
        sample_interval=3, persist_interval=15, db_interval=10, retention_days=7,
        http_timeout=2, alert_enabled=True, thresholds=Thresholds(), stack=st)


@contextmanager
def _running(cfg):
    service = _FakeService(cfg)
    server = create_server(cfg, service)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f'http://127.0.0.1:{port}', service
    finally:
        server.shutdown()
        server.server_close()


def _get(url, token=None):
    req = urllib.request.Request(url)
    if token is not None:
        req.add_header('Authorization', f'Bearer {token}')
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def _get_raw(base, path, headers):
    parts = urlsplit(base)
    conn = http.client.HTTPConnection(parts.hostname, parts.port, timeout=3)
    try:
        conn.request('GET', path, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.read()
    finally:
        conn.close()


def test_token_helper():
    assert check_token('Bearer ' + 'A' * 32, None, 'A' * 32)
    assert check_token(None, 'A' * 32, 'A' * 32)
    assert not check_token('Bearer wrong', None, 'A' * 32)
    assert not check_token(None, None, 'A' * 32)
    # 非 Bearer Authorization 仍允许 X-Monitor-Token 生效
    assert check_token('Basic abc', 'A' * 32, 'A' * 32)
    assert check_token('Bearer ', 'A' * 32, 'A' * 32)
    # 非 ASCII 头不抛 TypeError，按不匹配处理
    assert not check_token('Bearer ' + 'é' * 32, None, 'A' * 32)
    assert not check_token(None, 'é' * 32, 'A' * 32)
    assert not check_token('Bearer x', None, '')


def test_non_ascii_authorization_returns_401_json(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (base, _):
        status, body = _get_raw(base, '/api/overview',
                                {'Authorization': 'Bearer ' + 'é' * 32})
        assert status == 401
        assert json.loads(body) == {'error': 'unauthorized'}
        # Authorization 非 Bearer 时仍接受 X-Monitor-Token
        status, body = _get_raw(base, '/api/overview', {
            'Authorization': 'Basic abc',
            'X-Monitor-Token': 'A' * 32,
        })
        assert status == 200
        assert json.loads(body)['host']['cpu_pct'] == 20.0
        status, _ = _get_raw(base, '/api/overview', {'X-Monitor-Token': 'wrong'})
        assert status == 401


def test_static_health_auth_and_overview(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (base, _):
        status, headers, body = _get(base + '/')
        assert status == 200 and b'<!doctype html' in body.lower()
        assert 'no-store' in headers.get('Cache-Control', '')
        status, _, body = _get(base + '/api/healthz')
        assert status == 200 and json.loads(body)['ok'] is True
        status, _, _ = _get(base + '/api/overview')
        assert status == 401
        status, _, body = _get(base + '/api/overview', 'A' * 32)
        assert status == 200 and json.loads(body)['host']['cpu_pct'] == 20.0
        status, _, body = _get(base + '/api/alerts?limit=5', 'A' * 32)
        assert status == 200 and json.loads(body)['events'][0]['alert_key'] == 'cpu.high'


def test_crashes_api(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (base, service):
        service.store.record_crash_incident(
            2000, 'proxy', 'unknown', 'proxy gone', {'pid': 1})
        status, _, body = _get(base + '/api/crashes?limit=5', 'A' * 32)
        assert status == 200
        incidents = json.loads(body)['incidents']
        assert incidents[0]['role'] == 'proxy' and incidents[0]['summary'] == 'proxy gone'
        status, _, _ = _get(base + '/api/crashes?limit=0', 'A' * 32)
        assert status == 400
        status, _, _ = _get(base + '/api/crashes?limit=101', 'A' * 32)
        assert status == 400
        status, _, _ = _get(base + '/api/crashes?limit=x', 'A' * 32)
        assert status == 400
        status, _, _ = _get(base + '/api/crashes')
        assert status == 401


def test_history_and_log_api(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (base, _):
        status, _, body = _get(base + '/api/history?metrics=host.cpu_pct&range=1h', 'A' * 32)
        assert status == 200
        data = json.loads(body)
        assert data['range'] == '1h' and 'host.cpu_pct' in data['series']
        status, _, _ = _get(base + '/api/history?metrics=../x&range=1h', 'A' * 32)
        assert status == 400
        status, _, body = _get(base + '/api/logs/files', 'A' * 32)
        files = json.loads(body)['files']
        assert files[0]['name'] == 'chat' and files[0]['exists'] is True
        assert next(f for f in files if f['name'] == 'proxy-backend')['exists'] is False
        status, _, body = _get(base + '/api/logs/tail?file=chat&offset=-1&limit=10', 'A' * 32)
        data = json.loads(body)
        assert status == 200 and data['file'] == 'chat' and data['lines'] == ['hello']
        status, _, _ = _get(base + '/api/logs/tail?file=../secret', 'A' * 32)
        assert status == 400
        status, _, _ = _get(base + '/api/logs/tail?file=chat&limit=0', 'A' * 32)
        assert status == 400
        assert log_files_payload(cfg)['files'][0]['name'] == 'chat'


def test_history_whitelist_and_api_edges(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (base, _):
        # 未知 metric 不再静默 200 空数组
        status, _, body = _get(base + '/api/history?metrics=host.bogus&range=1h', 'A' * 32)
        assert status == 400 and b'host.bogus' in body
        status, _, _ = _get(base + '/api/history?metrics=unknown.metric&range=1h', 'A' * 32)
        assert status == 400
        # 已知固定/动态 metric 通过（含单字母盘符与 proc/svc 生成项）
        for metric in ('host.cpu_pct', 'disk.C.free_pct', 'svc.proxy.latency_ms',
                       'proc.backend.rss_mb', 'batch.running', 'runtime.threads_total'):
            status, _, body = _get(base + f'/api/history?metrics={metric}&range=1h', 'A' * 32)
            assert status == 200, metric
            assert metric in json.loads(body)['series']
        status, _, _ = _get(base + '/api/history?metrics=host.cpu_pct&range=bogus', 'A' * 32)
        assert status == 400
        status, _, _ = _get(base + '/api/history?metrics=' + ','.join(['host.cpu_pct'] * 9), 'A' * 32)
        assert status == 400
        # X-Monitor-Token 访问
        status, _ = _get_raw(base, '/api/history?metrics=host.cpu_pct&range=1h',
                             {'X-Monitor-Token': 'A' * 32})
        assert status == 200
        # logs/tail 参数边界
        status, _, _ = _get(base + '/api/logs/tail?file=chat&offset=-2&limit=10', 'A' * 32)
        assert status == 400
        status, _, _ = _get(base + '/api/logs/tail?file=chat&offset=0&limit=501', 'A' * 32)
        assert status == 400
        status, _, _ = _get(base + '/api/logs/tail?file=chat&offset=-1&limit=500', 'A' * 32)
        assert status == 200
        # 未知 /api/* 鉴权后 404
        status, _, _ = _get(base + '/api/does-not-exist', 'A' * 32)
        assert status == 404
        status, _, _ = _get(base + '/api/does-not-exist')
        assert status == 401

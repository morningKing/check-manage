import http.client
import io
import json
import secrets
import threading
import time
import zipfile
from contextlib import contextmanager

from monitor.config import MonitorConfig, StackConfig, Thresholds
from monitor.server import create_server
from monitor.store import MonitorStore

TOKEN = 'T' * 32
DB_SECRET = secrets.token_hex(12)


class _FakeService:
    reload_calls = 0

    def __init__(self, cfg):
        self.store = MonitorStore(cfg.db_path)

    def reload_stack_config(self):
        type(self).reload_calls += 1
        return True


def _cfg(tmp_path, *, enabled=True, upload_mb=200):
    server_dir = tmp_path / 'server'
    monitor_dir = tmp_path / 'monitor'
    server_dir.mkdir(parents=True, exist_ok=True)
    monitor_dir.mkdir(parents=True, exist_ok=True)
    server_env = server_dir / '.env'
    monitor_env = monitor_dir / '.env'
    server_env.write_text(
        '# server settings\nAI_BATCH_CONCURRENCY=3\n'
        f'DB_PASSWORD={DB_SECRET}\nMCP_INTERNAL_TOKEN=\n',
        encoding='utf-8',
    )
    monitor_env.write_text(
        f'# monitor settings\nMONITOR_TOKEN={TOKEN}\nALERT_ENABLED=1\n',
        encoding='utf-8',
    )
    (server_dir / 'ai-chat.log').write_text('hello\n', encoding='utf-8')
    (server_dir / 'oc-serve.log').write_text('serve\n', encoding='utf-8')
    st = StackConfig(
        proxy_port=18080, backend_url='http://127.0.0.1:13001',
        backend_host='127.0.0.1', backend_port=13001, flask_port=13002,
        openapi_split=False, openapi_port=13004,
        mcp_health_url='http://127.0.0.1:13003/health',
        opencode_base_url='http://127.0.0.1:14096',
        db_host='127.0.0.1', db_port=15432, db_name='demo', db_user='u', db_password='p',
        chat_log_path=str(server_dir / 'ai-chat.log'),
        log_files={'chat': str(server_dir / 'ai-chat.log'),
                   'serve': str(server_dir / 'oc-serve.log'),
                   'proxy-backend': str(server_dir / 'missing.log'),
                   'proxy-mcp': str(server_dir / 'missing.log'),
                   'proxy-se': str(server_dir / 'missing.log'),
                   'proxy-openapi': str(server_dir / 'missing.log')},
        log_labels={'chat': 'ai-chat.log', 'serve': 'oc-serve.log',
                    'proxy-backend': 'proxy-backend.log', 'proxy-mcp': 'proxy-mcp.log',
                    'proxy-se': 'proxy-se.log', 'proxy-openapi': 'proxy-openapi.log'},
        workspace_root='', se_ws_port=13580, backend_threads=64)
    return MonitorConfig(
        host='127.0.0.1', port=0, token=TOKEN, db_path=tmp_path / 'monitor-data' / 'monitor.db',
        deploy_root=tmp_path, stack_env_file=server_env, monitor_env_file=monitor_env,
        deploy_enabled=enabled, deploy_upload_max_mb=upload_mb,
        deploy_dist_max_uncompressed_mb=500, deploy_dist_max_files=5000,
        deploy_git_timeout_sec=30,
        sample_interval=3, persist_interval=15, db_interval=10, retention_days=7,
        http_timeout=2, alert_enabled=True, thresholds=Thresholds(), stack=st)


@contextmanager
def _running(cfg, deploy=None):
    service = _FakeService(cfg)
    server = create_server(cfg, service, deploy=deploy)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield port, server.monitor_deploy
    finally:
        server.shutdown()
        server.server_close()


def _conn(port: int) -> http.client.HTTPConnection:
    return http.client.HTTPConnection('127.0.0.1', port, timeout=8)


def _get(port: int, path: str, token=TOKEN):
    headers = {}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    conn = _conn(port)
    try:
        conn.request('GET', path, headers=headers)
        resp = conn.getresponse()
        return resp.status, resp.headers, resp.read()
    finally:
        conn.close()


def _post_json(port: int, path: str, payload, token=TOKEN):
    data = payload if isinstance(payload, bytes) else json.dumps(payload).encode('utf-8')
    headers = {'Content-Type': 'application/json', 'Content-Length': str(len(data))}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    conn = _conn(port)
    try:
        conn.request('POST', path, body=data, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw)
    finally:
        conn.close()


def _post_raw(port: int, path: str, body: bytes, token=TOKEN):
    headers = {'Content-Type': 'application/zip', 'Content-Length': str(len(body))}
    if token is not None:
        headers['Authorization'] = f'Bearer {token}'
    conn = _conn(port)
    try:
        conn.request('POST', path, body=body, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw)
    finally:
        conn.close()


def _zip(entries: dict[str, bytes]) -> bytes:
    buf = io.BytesIO()
    with zipfile.ZipFile(buf, 'w', zipfile.ZIP_DEFLATED) as zf:
        for name, data in entries.items():
            zf.writestr(name, data)
    return buf.getvalue()


def test_config_get_masks_secrets_and_requires_auth(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (port, _):
        status, _, _ = _get(port, '/api/config/env', token=None)
        assert status == 401
        status, headers, body = _get(port, '/api/config/env')
        assert status == 200
        assert 'no-store' in headers.get('Cache-Control', '')
        text = body.decode('utf-8')
        assert DB_SECRET not in text
        assert TOKEN not in text
        data = json.loads(body)
        by_id = {f['id']: f for f in data['files']}
        assert by_id['server']['label'] == 'server/.env'
        entries = {e['key']: e for e in by_id['server']['entries']}
        assert entries['AI_BATCH_CONCURRENCY'] == {
            'key': 'AI_BATCH_CONCURRENCY', 'value': '3', 'secret': False, 'configured': True}
        assert entries['DB_PASSWORD']['value'] is None
        assert entries['DB_PASSWORD']['secret'] is True
        assert entries['DB_PASSWORD']['configured'] is True
        assert entries['MCP_INTERNAL_TOKEN']['configured'] is False
        mon_entries = {e['key']: e for e in by_id['monitor']['entries']}
        assert mon_entries['MONITOR_TOKEN']['value'] is None
        assert mon_entries['MONITOR_TOKEN']['configured'] is True
        assert mon_entries['ALERT_ENABLED']['value'] == '1'


def test_config_put_updates_preserves_secrets_and_rejects_bad_requests(tmp_path):
    cfg = _cfg(tmp_path)
    _FakeService.reload_calls = 0
    with _running(cfg) as (port, _):
        status, _, body = _get(port, '/api/config/env')
        data = json.loads(body)
        server = next(f for f in data['files'] if f['id'] == 'server')
        monitor = next(f for f in data['files'] if f['id'] == 'monitor')

        status, res = _post_json(port, '/api/config/env', {
            'file': 'server', 'expected_mtime_ms': server['mtime_ms'],
            'updates': {'AI_BATCH_CONCURRENCY': '6'}, 'unset': [],
        })
        assert status == 200 and res['ok'] is True
        assert res['file'] == 'server' and res['restartRequired'] == 'project'
        assert res.get('stackReloaded') is True
        assert _FakeService.reload_calls == 1
        assert DB_SECRET not in json.dumps(res)
        text = cfg.stack_env_file.read_text(encoding='utf-8')
        assert text.startswith('# server settings\n') and 'AI_BATCH_CONCURRENCY=6\n' in text
        assert f'DB_PASSWORD={DB_SECRET}\n' in text
        status, err = _post_json(port, '/api/config/env', {
            'file': 'server', 'expected_mtime_ms': server['mtime_ms'],
            'updates': {'AI_BATCH_CONCURRENCY': '9'}, 'unset': [],
        })
        assert status == 409 and err['code'] == 'ENV_CHANGED'

        new_secret = secrets.token_hex(12)
        new_mtime = res['mtime_ms']
        status, res2 = _post_json(port, '/api/config/env', {
            'file': 'server', 'expected_mtime_ms': new_mtime,
            'updates': {'DB_PASSWORD': new_secret, 'NEW_SETTING': 'x y'},
            'unset': ['MCP_INTERNAL_TOKEN'],
        })
        assert status == 200 and new_secret not in json.dumps(res2)
        assert _FakeService.reload_calls == 2
        assert res2.get('stackReloaded') is True
        text = cfg.stack_env_file.read_text(encoding='utf-8')
        assert 'MCP_INTERNAL_TOKEN' not in text
        assert 'NEW_SETTING="x y"\n' in text
        assert f'DB_PASSWORD={new_secret}\n' in text
        entries = {e['key']: e for e in res2['entries']}
        assert entries['DB_PASSWORD']['value'] is None and entries['DB_PASSWORD']['configured']
        assert entries['NEW_SETTING']['value'] == 'x y'

        status, err = _post_json(port, '/api/config/env', {
            'file': 'monitor', 'expected_mtime_ms': monitor['mtime_ms'],
            'updates': {'MONITOR_TOKEN': 'short'}, 'unset': [],
        })
        assert status == 400 and err['code'] == 'ENV_WEAK_TOKEN'
        status, err = _post_json(port, '/api/config/env', {
            'file': 'monitor', 'expected_mtime_ms': monitor['mtime_ms'],
            'updates': {}, 'unset': ['MONITOR_TOKEN'],
        })
        assert status == 400 and err['code'] == 'ENV_PROTECTED_KEY'
        new_token = 'N' * 32
        status, mon_res = _post_json(port, '/api/config/env', {
            'file': 'monitor', 'expected_mtime_ms': monitor['mtime_ms'],
            'updates': {'MONITOR_TOKEN': new_token, 'ALERT_ENABLED': '0'}, 'unset': [],
        })
        assert status == 200 and mon_res['restartRequired'] == 'monitor'
        assert _FakeService.reload_calls == 2
        assert 'stackReloaded' not in mon_res
        assert new_token not in json.dumps(mon_res)
        assert f'MONITOR_TOKEN={new_token}\n' in cfg.monitor_env_file.read_text(encoding='utf-8')

        status, err = _post_json(port, '/api/config/env', {
            'file': 'server', 'expected_mtime_ms': 0, 'updates': {'A': '1'},
            'unset': [], 'extra': 1,
        })
        assert status == 400 and err['code'] == 'INVALID_PARAMS'
        status, err = _post_json(port, '/api/config/env', {
            'file': '../etc', 'expected_mtime_ms': 0, 'updates': {'A': '1'}, 'unset': [],
        })
        assert status == 400 and err['code'] == 'ENV_INVALID_FILE'
        status, err = _post_json(port, '/api/config/env', {
            'file': 'server', 'expected_mtime_ms': 0,
            'updates': {'A': 'x\ny'}, 'unset': [],
        })
        assert status == 400 and err['code'] == 'ENV_INVALID_VALUE'
        status, err = _post_json(port, '/api/config/env', b'{bad json')
        assert status == 400 and err['code'] == 'INVALID_JSON'
        status, _ = _post_json(port, '/api/config/env', {
            'file': 'server', 'expected_mtime_ms': 0, 'updates': {'A': '1'}, 'unset': [],
        }, token='wrong')
        assert status == 401


def test_config_put_busy_and_disabled(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (port, deploy):
        status, _, body = _get(port, '/api/config/env')
        server = next(f for f in json.loads(body)['files'] if f['id'] == 'server')
        acquired = threading.Event()
        release = threading.Event()

        def holder():
            with deploy.operation():
                acquired.set()
                release.wait(5)

        t = threading.Thread(target=holder)
        t.start()
        assert acquired.wait(3)
        try:
            status, err = _post_json(port, '/api/config/env', {
                'file': 'server', 'expected_mtime_ms': server['mtime_ms'],
                'updates': {'AI_BATCH_CONCURRENCY': '7'}, 'unset': [],
            })
            assert status == 409 and err['code'] == 'DEPLOY_BUSY'
        finally:
            release.set()
            t.join(3)
        status, res = _post_json(port, '/api/config/env', {
            'file': 'server', 'expected_mtime_ms': server['mtime_ms'],
            'updates': {'AI_BATCH_CONCURRENCY': '7'}, 'unset': [],
        })
        assert status == 200 and res['ok'] is True

    disabled_cfg = _cfg(tmp_path / 'disabled', enabled=False)
    with _running(disabled_cfg) as (port, _):
        for path in ('/api/config/env', '/api/deploy/status', '/api/deploy/start-log'):
            status, _, body = _get(port, path)
            assert status == 403 and json.loads(body)['code'] == 'DEPLOY_DISABLED', path
        for path in ('/api/config/env', '/api/deploy/git-pull', '/api/deploy/start',
                     '/api/deploy/dist'):
            status, res = _post_json(port, path, {'file': 'server'})
            assert status == 403 and res['code'] == 'DEPLOY_DISABLED', path


def test_deploy_http_upload_start_and_git_error(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (port, _):
        status, _, _ = _get(port, '/api/deploy/status', token=None)
        assert status == 401
        status, headers, body = _get(port, '/api/deploy/status')
        assert status == 200 and 'no-store' in headers.get('Cache-Control', '')
        st = json.loads(body)
        assert st['enabled'] is True and st['dist']['exists'] is False
        assert st['start']['status'] == 'never'

        status, _, body = _get(port, '/api/deploy/start-log?offset=-1&limit=10')
        assert status == 200 and json.loads(body)['missing'] is True
        status, _, _ = _get(port, '/api/deploy/start-log?limit=0')
        assert status == 400

        (tmp_path / 'start.sh').write_text(
            '#!/usr/bin/env bash\necho "stub args:$*"\nexit 0\n',
            encoding='utf-8', newline='\n')
        status, err = _post_json(port, '/api/deploy/start', {})
        assert status == 409 and err['code'] == 'START_DIST_MISSING'

        status, err = _post_raw(port, '/api/deploy/dist', b'not zip')
        assert status == 400 and err['code'] == 'DIST_INVALID'
        bad = _zip({'index.html': b'x', '../evil.txt': b'evil'})
        status, err = _post_raw(port, '/api/deploy/dist', bad)
        assert status == 400 and err['code'] == 'DIST_INVALID_PATH'
        assert not (tmp_path / 'evil.txt').exists()

        good = _zip({'index.html': b'<html>ok</html>', 'assets/app.js': b'1'})
        status, res = _post_raw(port, '/api/deploy/dist', good)
        assert status == 200 and res['ok'] is True and res['layout'] == 'root'
        assert res['files'] == 2
        assert (tmp_path / 'dist' / 'index.html').read_bytes() == b'<html>ok</html>'
        status, _, body = _get(port, '/api/deploy/status')
        assert json.loads(body)['dist']['index_html'] is True

        status, _ = _post_raw(port, '/api/deploy/dist', good, token=None)
        assert status == 401

        status, err = _post_json(port, '/api/deploy/git-pull', {})
        assert status == 500 and err['code'] == 'GIT_FAILED'

        status, res = _post_json(port, '/api/deploy/start', {})
        assert status == 200 and res['ok'] is True and res['start']['status'] == 'running'
        deadline = time.time() + 8
        final = None
        while time.time() < deadline:
            status, _, body = _get(port, '/api/deploy/status')
            final = json.loads(body)
            if final['start']['status'] != 'running':
                break
            time.sleep(0.05)
        assert final and final['start']['status'] == 'exited'
        assert final['start']['exit_code'] == 0
        status, _, body = _get(port, '/api/deploy/start-log?offset=-1&limit=50')
        tail = json.loads(body)
        assert tail['missing'] is False
        joined = '\n'.join(tail['lines'])
        assert 'deploy start' in joined and 'stub args:--skip-build' in joined

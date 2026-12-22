import types
from monitor.config import StackConfig
from monitor.collectors.services import ServiceCollector
from monitor.collectors.database import DatabaseCollector


def _stack(**over):
    base = dict(
        proxy_port=18080, backend_url='http://127.0.0.1:13001',
        backend_host='127.0.0.1', backend_port=13001, flask_port=13002,
        openapi_split=False, openapi_port=13004,
        mcp_health_url='http://127.0.0.1:13003/health',
        opencode_base_url='http://127.0.0.1:14096',
        db_host='127.0.0.1', db_port=15432, db_name='demo',
        db_user='u', db_password='p', chat_log_path='',
        log_files={}, log_labels={}, workspace_root='', se_ws_port=13580,
        backend_threads=64)
    base.update(over)
    return StackConfig(**base)


class _Resp:
    def __init__(self, status, payload=None, text=''):
        self.status_code = status
        self._payload = payload
        self.text = text
    def json(self):
        return self._payload


def test_service_probes_classify_ok_502_and_opencode_version():
    calls = []

    def fake_get(url, timeout=None, allow_redirects=None, headers=None):
        calls.append(url)
        if url.endswith('/api/ai/chat/sessions/running-states') and ':18080' in url:
            return _Resp(401, text='')
        if url.endswith('/ai/chat/sessions/running-states') and ':13001' in url:
            return _Resp(200, text='')
        if '4096' in url or ':14096' in url:
            return _Resp(200, {'healthy': True, 'version': '1.19.3'})
        if '13003/health' in url:
            return _Resp(200, {'ok': True})
        raise AssertionError(url)

    col = ServiceCollector(_stack(), timeout=2, http_get=fake_get,
                           port_check=lambda host, port, timeout=0.5: True)
    out = col.collect()
    items = out['services']['items']
    assert items['proxy']['status'] == 'ok' and items['proxy']['http_status'] == 401
    assert items['backend']['status'] == 'ok'
    assert items['opencode']['status'] == 'ok' and items['opencode']['detail'] == '1.19.3'
    assert items['openapi']['status'] == 'disabled'

    def fake_502(url, timeout=None, allow_redirects=None, headers=None):
        if ':18080' in url:
            return _Resp(502, text='{"error":"Backend unavailable: refused"}')
        return _Resp(401, text='')

    col2 = ServiceCollector(_stack(), timeout=2, http_get=fake_502,
                            port_check=lambda host, port, timeout=0.5: True)
    items2 = col2.collect()['services']['items']
    assert items2['proxy']['status'] == 'down' and items2['proxy']['http_status'] == 502
    assert '502' in items2['proxy']['detail']


class _FakeCursor:
    def __init__(self):
        self._rows = []
    def execute(self, sql, params=None):
        sql_l = sql.lower()
        if 'show max_connections' in sql_l:
            self._rows = [('100',)]
        elif "wait_event_type = 'lock'" in sql_l:
            self._rows = [(2,)]
        elif 'pg_stat_activity' in sql_l and 'group by state' in sql_l:
            self._rows = [('active', 2, 1.0), ('idle in transaction', 6, 35.0), ('idle', 10, 0.0)]
        elif 'from ai_chat_sessions' in sql_l and "interval '1 hour'" in sql_l:
            self._rows = [(4,)]
        elif 'from ai_chat_sessions' in sql_l:
            self._rows = [('pending', 3), ('running', 2), ('failed', 4), ('needs_review', 1), ('paused', 0)]
        elif 'from ai_execution_attempts' in sql_l:
            self._rows = [(2,)]
        elif 'from ai_delivery_outbox' in sql_l:
            self._rows = [(3, 1)]
        elif 'from ai_batch_worker_leases' in sql_l:
            self._rows = [('batch', 5)]
        elif 'pg_stat_user_tables' in sql_l:
            self._rows = [('dynamic_data', '787 MB', 617, 142, None)]
        else:
            self._rows = [('1',)]
    def fetchone(self):
        return self._rows[0] if self._rows else None
    def fetchall(self):
        return list(self._rows)
    def close(self):
        pass


class _FakeConn:
    def __init__(self):
        self._cur = _FakeCursor()
        self.session_calls = []
    def cursor(self):
        return self._cur
    def set_session(self, **kwargs):
        self.session_calls.append(kwargs)
    def close(self):
        pass


def test_database_collector_shapes(monkeypatch):
    import monitor.collectors.database as dm
    conn_box = {'conn': None}

    connect_kwargs = {}

    def fake_connect(**kwargs):
        conn_box['conn'] = _FakeConn()
        connect_kwargs.update(kwargs)
        return conn_box['conn']

    monkeypatch.setattr(dm.psycopg2, 'connect', fake_connect)
    import time
    monkeypatch.setattr(dm.time, 'perf_counter', lambda: 1.0)
    col = DatabaseCollector(_stack(), timeout=3)
    out = col.collect()
    db = out['database']
    assert db['ok'] is True and db['max_connections'] == 100
    assert db['connections'] >= 18 and db['lock_waiting'] == 2
    assert db['max_xact_sec'] >= 35.0
    assert out['batch']['pending'] == 3 and out['batch']['running'] == 2
    assert out['batch']['failed_1h'] == 4 and out['batch']['outbox_pending'] == 3
    assert out['batch']['lease_age_sec'] == 5
    assert out['tables'][0]['name'] == 'dynamic_data'
    # 会话级只读 + options 默认只读 & statement_timeout 双重防线
    opts = connect_kwargs.get('options', '')
    assert 'statement_timeout=2000' in opts
    assert 'default_transaction_read_only=on' in opts
    assert conn_box['conn'].session_calls == [{'readonly': True}]

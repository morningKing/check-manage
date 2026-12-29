import dataclasses
import http.client
import json
import threading
from types import SimpleNamespace

from monitor.alerts import AlertEngine
from monitor.collectors.threads import (
    ThreadSnapshotCollector, compact_threads, fetch_thread_snapshot, role_detail,
    targets_for_stack,
)
from monitor.config import Thresholds
from monitor.server import create_server
from monitor.service import MonitorService, scalar_metrics
from monitor.store import MonitorStore
from monitor.tests.test_http_api import _cfg as _http_cfg


class _Resp:
    def __init__(self, payload, status_code=200):
        self.status_code = status_code
        self._payload = payload

    def json(self):
        if isinstance(self._payload, Exception):
            raise self._payload
        return self._payload


def _th(ident, name, hash_, kind='other', capture=False, top_func='run'):
    return {
        'ident': ident, 'nativeId': ident + 100, 'name': name, 'daemon': True,
        'prefix': name.split('-', 1)[0], 'isCaptureThread': capture,
        'waitKind': kind, 'top': {'file': 'server/x.py', 'line': 10, 'function': top_func},
        'frames': [{'file': 'server/x.py', 'line': 10, 'function': top_func},
                   {'file': 'server/y.py', 'line': 20, 'function': 'caller'}],
        'frameCount': 2, 'stackHash': hash_,
    }


def _snapshot(role, threads, ts=1000):
    return {
        'ts': ts, 'process': role, 'pid': 4321,
        'threadsTotal': len(threads), 'truncated': False,
        'byPrefix': {}, 'waitKinds': {}, 'capturedMs': 1.2,
        'threads': threads,
    }


def _stack():
    return SimpleNamespace(backend_url='http://127.0.0.1:13001',
                           backend_host='127.0.0.1', backend_port=13001,
                           openapi_split=True, openapi_port=13004, proxy_port=18080)


def test_targets_for_stack_and_fetch_error():
    targets = targets_for_stack(_stack())
    assert [r for r, _ in targets] == ['backend', 'openapi', 'proxy']
    assert targets[0][1] == 'http://127.0.0.1:13001/metrics/threads'
    assert targets[1][1] == 'http://127.0.0.1:13004/metrics/threads'
    assert targets[2][1] == 'http://127.0.0.1:18080/__monitor/threads'

    bad = fetch_thread_snapshot('http://x', 'backend', http_get=lambda *a, **k: _Resp({}, 500))
    assert bad['ok'] is False and 'HTTP 500' in bad['error']
    err = fetch_thread_snapshot('http://x', 'backend',
                                http_get=lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    assert err['ok'] is False and 'OSError' in err['error']
    ok = fetch_thread_snapshot('http://x', 'backend',
                               http_get=lambda *a, **k: _Resp(_snapshot('backend', [_th(1, 'waitress-1', 'h1')])))
    assert ok['ok'] is True and len(ok['threads']) == 1
    assert ok['threads'][0]['top']['function'] == 'run'


def test_collector_tracks_waited_and_stuck_candidates():
    backend_payload = {'value': _snapshot('backend', [
        _th(1, 'waitress-1', 'hash-a', 'other'),
        _th(2, 'waitress-2', 'hash-idle', 'idle'),
        _th(3, 'proxy-thread', 'hash-stream', 'stream_wait'),
        _th(99, 'waitress-9', 'hash-cap', 'capture', capture=True),
    ])}
    proxy_payload = {'value': _snapshot('proxy', [_th(7, 'Thread-1', 'hash-p', 'other')])}

    def fake_get(url, timeout=None, headers=None):
        if url.endswith('/metrics/threads') and ':13001' in url:
            return _Resp(backend_payload['value'])
        if url.endswith('/metrics/threads') and ':13004' in url:
            raise OSError('openapi down')
        if url.endswith('/__monitor/threads'):
            return _Resp(proxy_payload['value'])
        raise AssertionError(url)

    collector = ThreadSnapshotCollector(_stack(), http_get=fake_get, stuck_sec=60)
    d1 = collector.collect(now=1000.0)
    assert set(d1['roles']) == {'backend', 'openapi', 'proxy'}
    assert d1['roles']['openapi']['ok'] is False
    assert 'openapi' in d1['lastError']
    backend1 = d1['roles']['backend']
    by_name = {t['name']: t for t in backend1['threads']}
    assert by_name['waitress-1']['waitedSec'] == 0.0
    assert by_name['waitress-1']['stuckCandidate'] is False
    assert backend1['stuckCount'] == 0
    # 空闲/流等待/采集线程即使栈不变也不算卡死候选
    d2 = collector.collect(now=1061.0)
    backend2 = d2['roles']['backend']
    by_name2 = {t['name']: t for t in backend2['threads']}
    assert by_name2['waitress-1']['waitedSec'] == 61.0
    assert by_name2['waitress-1']['stuckCandidate'] is True
    assert by_name2['waitress-2']['stuckCandidate'] is False
    assert by_name2['proxy-thread']['stuckCandidate'] is False
    assert by_name2['waitress-9']['stuckCandidate'] is False
    assert backend2['stuckCount'] == 1
    assert backend2['threads'][0]['name'] == 'waitress-1'  # 卡死候选排最前
    # 栈变化后等待计时清零
    new_snapshot = _snapshot('backend', [
        _th(1, 'waitress-1', 'hash-b', 'other'),
        _th(2, 'waitress-2', 'hash-idle', 'idle'),
    ])
    backend_payload['value'] = new_snapshot
    d3 = collector.collect(now=1070.0)
    by_name3 = {t['name']: t for t in d3['roles']['backend']['threads']}
    assert by_name3['waitress-1']['waitedSec'] == 0.0
    assert by_name3['waitress-1']['stuckCandidate'] is False
    assert d3['roles']['backend']['stuckCount'] == 0
    # 摘要与角色详情
    summary = compact_threads(d1)
    assert summary['stuckTotal'] == 0
    assert summary['roles']['backend']['threadsTotal'] == 4
    assert summary['roles']['openapi']['ok'] is False
    detail = role_detail(d1, 'backend')
    assert detail['role'] == 'backend' and len(detail['threads']) == 4
    assert role_detail(d1, 'nope') is None
    # 禁用模式不发请求
    disabled = ThreadSnapshotCollector(_stack(), http_get=lambda *a, **k: (_ for _ in ()).throw(
        AssertionError('should not fetch')), enabled=False)
    off = disabled.collect(now=2000.0)
    assert off['enabled'] is False and off['roles'] == {}


def test_store_thread_snapshots_persist_and_prune(tmp_path):
    s = MonitorStore(tmp_path / 'm.db')
    sid = s.record_thread_snapshot(
        1000, 'backend', 'manual', 'backend: 2 线程', {'threads': [{'name': 't1'}]},
        threads_total=2, stuck_count=1)
    newer = s.record_thread_snapshot(
        2000, 'proxy', 'auto:db_lock_wait', 'proxy: 1 线程', {'threads': []},
        threads_total=1, stuck_count=0)
    rows = s.recent_thread_snapshots(10)
    assert [r['id'] for r in rows] == [newer, sid]
    assert rows[1]['role'] == 'backend' and rows[1]['stuck_count'] == 1
    assert [r['id'] for r in s.recent_thread_snapshots(10, role='proxy')] == [newer]
    snap = s.get_thread_snapshot(sid)
    assert snap['payload']['threads'][0]['name'] == 't1'
    assert s.get_thread_snapshot(99999) is None
    # 过期清理（只删 thread_snapshots，不改变 prune 返回值约定）
    counts = s.prune(7.0, now_ms=2000 + 8 * 86_400_000)
    assert counts == (0, 0)
    assert s.recent_thread_snapshots(10) == []
    assert s.get_thread_snapshot(sid) is None


class _Host:
    def collect(self, **kw):
        return {'cpu_pct': 20.0, 'mem_available_pct': 70.0, 'disks': [],
                'net_sent_bps': 0.0, 'net_recv_bps': 0.0, 'last_error': None}


class _Procs:
    def collect(self, **kw):
        return {'roles': {'proxy': {'status': 'running'}, 'backend': {'status': 'running'},
                          'opencode': {'status': 'running'}}, 'last_error': None}


class _Svcs:
    def __init__(self, backend_status='ok', latency=5.0):
        self.backend_status = backend_status
        self.latency = latency

    def collect(self):
        return {'services': {'items': {
            'proxy': {'status': 'ok', 'latency_ms': 5.0},
            'backend': {'status': self.backend_status, 'latency_ms': self.latency},
            'opencode': {'status': 'ok', 'latency_ms': 3.0}}},
            'last_error': None}


class _Db:
    def __init__(self, lock_waiting=0, max_xact_sec=0.0, idle_tx=0):
        self.lock_waiting = lock_waiting
        self.max_xact_sec = max_xact_sec
        self.idle_tx = idle_tx

    def collect(self):
        return {'database': {'ok': True, 'connections': 5, 'max_connections': 100,
                             'ping_ms': 2.0, 'lock_waiting': self.lock_waiting,
                             'idle_in_transaction': self.idle_tx,
                             'max_xact_sec': self.max_xact_sec},
                'batch': {'pending': 0, 'running': 1, 'failed_1h': 0,
                          'needs_review': 0, 'attempts_running': 1,
                          'outbox_pending': 0, 'outbox_failed': 0,
                          'lease_age_sec': 3},
                'tables': [], 'last_error': None}


class _Logs:
    def collect(self, **kw):
        return {'summary': [], 'recent_errors': [], 'last_error': None}


class _Threads:
    def __init__(self, payload=None):
        self.payload = payload or {'ts': 1000, 'enabled': True, 'lastError': None, 'roles': {}}
        self.calls = 0

    def collect(self, now=None):
        self.calls += 1
        return self.payload

    def set_stuck_sec(self, value):
        pass


def _thread_payload(*, stuck_count=0, lock_waited=0.0, role='backend', total=3):
    threads = []
    for i in range(total):
        stuck = i < stuck_count
        threads.append({
            'ident': 10 + i, 'name': f'waitress-{i}', 'prefix': 'waitress',
            'waitKind': 'other', 'top': {'file': 'server/x.py', 'line': 1 + i, 'function': 'handle'},
            'frames': [{'file': 'server/x.py', 'line': 1 + i, 'function': 'handle'}],
            'frameCount': 1, 'stackHash': f'h{i}', 'waitedSec': lock_waited + i,
            'stuckCandidate': stuck, 'isCaptureThread': False,
        })
    return {
        'ts': 1000, 'enabled': True, 'lastError': None,
        'roles': {'backend': {
            'ok': True, 'role': role, 'process': role, 'pid': 4321, 'ts': 1000,
            'threadsTotal': total, 'truncated': False, 'byPrefix': {'waitress': total},
            'waitKinds': {'other': total}, 'threads': threads,
            'stuckCount': stuck_count, 'waitedMaxSec': lock_waited + total - 1,
            'stuckSecThreshold': 60.0,
        }},
    }


def _service_cfg(tmp_path):
    cfg = _http_cfg(tmp_path)
    return dataclasses.replace(
        cfg, db_path=tmp_path / 'svc.db',
        thresholds=Thresholds(), thread_capture_cooldown_sec=60.0)


def test_service_thread_summary_scalar_and_auto_capture(tmp_path, monkeypatch):
    monkeypatch.setattr('monitor.collectors.runtime.requests.get',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    cfg = _service_cfg(tmp_path)
    store = MonitorStore(cfg.db_path)
    clock = {'t': 1000.0}
    threads = _Threads(_thread_payload(stuck_count=1, lock_waited=61.0))
    db = _Db(lock_waiting=1, max_xact_sec=45.0, idle_tx=0)
    svc = MonitorService(cfg, store, host=_Host(), processes=_Procs(),
                         services=_Svcs(), database=db, logs=_Logs(),
                         threads=threads, now_fn=lambda: clock['t'])
    snap = svc.sample_once()
    compact = snap['threads']
    assert compact['stuckTotal'] == 1
    assert compact['roles']['backend']['stuckCount'] == 1
    # 告警引擎识别 thread.stuck
    assert any(a['key'] == 'thread.stuck' for a in snap['alerts'])
    # 标量指标包含新字段
    sm = scalar_metrics(snap)
    assert sm['db.lock_waiting'] == 1.0
    assert sm['db.max_xact_sec'] == 45.0
    assert sm['db.idle_in_transaction'] == 0.0
    assert sm['runtime.threads_stuck'] == 1.0
    # 自动抓取：DB 锁等待 + 线程卡死
    rows = store.recent_thread_snapshots(10)
    assert len(rows) == 1
    assert rows[0]['role'] == 'backend'
    assert rows[0]['trigger'].startswith('auto:')
    assert 'db_lock_wait' in rows[0]['trigger'] and 'thread_stuck' in rows[0]['trigger']
    # 冷却期内同因不重复抓
    clock['t'] = 1030.0
    svc.sample_once()
    assert len(store.recent_thread_snapshots(10)) == 1
    # 过了冷却再抓
    clock['t'] = 1070.0
    svc.sample_once()
    assert len(store.recent_thread_snapshots(10)) == 2
    # 手动抓取可按角色过滤并写入 store
    metas = svc.capture_thread_snapshot(role='backend', trigger='manual')
    assert len(metas) == 1 and metas[0]['trigger'] == 'manual'
    assert store.recent_thread_snapshots(10)[0]['id'] == metas[0]['id']
    # threads_view：全量与单角色
    view = svc.threads_view()
    assert view['enabled'] is True and 'backend' in view['roles']
    detail = svc.threads_view('backend')
    assert detail['role'] == 'backend' and len(detail['threads']) == 3
    missing = svc.threads_view('nope')
    assert missing['ok'] is False


def test_service_capture_reasons_service_down_and_slow(tmp_path, monkeypatch):
    monkeypatch.setattr('monitor.collectors.runtime.requests.get',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    cfg = _service_cfg(tmp_path)
    store = MonitorStore(cfg.db_path)
    svc = MonitorService(cfg, store, host=_Host(), processes=_Procs(),
                         services=_Svcs(backend_status='down', latency=2500.0),
                         database=_Db(), logs=_Logs(), threads=_Threads(_thread_payload()),
                         now_fn=lambda: 2000.0)
    svc.sample_once()
    rows = store.recent_thread_snapshots(10)
    assert len(rows) == 1
    assert 'service_backend_down' in rows[0]['trigger']
    assert 'service_backend_slow' in rows[0]['trigger']


def test_service_thread_snapshot_disabled_skips_capture(tmp_path, monkeypatch):
    monkeypatch.setattr('monitor.collectors.runtime.requests.get',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    cfg = dataclasses.replace(_service_cfg(tmp_path), thread_snapshot_enabled=False)
    store = MonitorStore(cfg.db_path)
    svc = MonitorService(cfg, store, host=_Host(), processes=_Procs(),
                         services=_Svcs(), database=_Db(lock_waiting=3),
                         logs=_Logs(), threads=_Threads(_thread_payload(stuck_count=1)),
                         now_fn=lambda: 1000.0)
    svc.sample_once()
    assert store.recent_thread_snapshots(10) == []
    assert svc.capture_thread_snapshot() == []
    assert svc.threads_view()['enabled'] is False


def test_alert_engine_thread_stuck_condition():
    eng = AlertEngine(Thresholds(), store=None, enabled=True)
    snap = {'host': {}, 'processes': {}, 'services': {}, 'database': {}, 'batch': {},
            'logs': {}, 'runtime': {},
            'threads': {'stuckTotal': 2, 'roles': {'backend': {'stuckCount': 2}}}}
    events = eng.evaluate(snap, 1000.0)
    fired = [e for e in events if e['alert_key'] == 'thread.stuck']
    assert fired and fired[0]['event'] == 'fired' and fired[0]['value'] == 2
    snap['threads'] = {'stuckTotal': 0, 'roles': {'backend': {'stuckCount': 0}}}
    # 需要连续 warmup 采样才 resolved
    events = []
    for i in range(4):
        events += eng.evaluate(snap, 1001.0 + i)
    assert any(e['alert_key'] == 'thread.stuck' and e['event'] == 'resolved' for e in events)


class _HttpSvc:
    def __init__(self, cfg):
        self.cfg = cfg
        self.store = MonitorStore(cfg.db_path)
        self.sid = self.store.record_thread_snapshot(
            5000, 'backend', 'auto:db_lock_wait', 'backend: 1 线程, 卡死候选 1',
            {'threads': [{'name': 'waitress-1', 'waitKind': 'other', 'waitedSec': 70.0,
                          'stuckCandidate': True, 'top': {'file': 'x.py', 'line': 1, 'function': 'f'},
                          'frames': [{'file': 'x.py', 'line': 1, 'function': 'f'}],
                          'stackHash': 'h1'}]},
            threads_total=1, stuck_count=1)

    def latest_overview(self):
        return {'ts': 1000, 'status': 'ok', 'alerts': [], 'meta': {}}

    def threads_view(self, role=None):
        summary = {
            'enabled': True, 'ts': 6000,
            'roles': {'backend': {
                'ok': True, 'role': 'backend', 'process': 'backend', 'pid': 123,
                'threadsTotal': 1, 'truncated': False, 'byPrefix': {'waitress': 1},
                'waitKinds': {'other': 1}, 'stuckCount': 1, 'stuckSecThreshold': 60.0,
                'waitedMaxSec': 70.0, 'latency_ms': 1.0, 'ts': 6000,
                'threads': [{'ident': 1, 'name': 'waitress-1', 'prefix': 'waitress',
                             'waitKind': 'other', 'top': {'file': 'x.py', 'line': 1, 'function': 'f'},
                             'frames': [{'file': 'x.py', 'line': 1, 'function': 'f'}],
                             'frameCount': 1, 'stackHash': 'h1', 'waitedSec': 70.0,
                             'stuckCandidate': True, 'isCaptureThread': False}],
                'stuck': [{'name': 'waitress-1'}],
            }},
            'lastError': None,
            'meta': {'stuckSec': 60.0, 'captureCooldownSec': 60.0, 'captureLatencyMs': 2000.0},
        }
        if role:
            item = summary['roles'].get(role)
            if not item:
                return {'ok': False, 'role': role, 'error': 'missing'}
            out = dict(item)
            out['role'] = role
            out['ts'] = 6000
            return out
        return summary

    def capture_thread_snapshot(self, role=None, trigger='manual', now=None):
        sid = self.store.record_thread_snapshot(
            7000, role or 'backend', trigger, 'manual summary',
            {'threads': []}, threads_total=1, stuck_count=0)
        return [{'id': sid, 'ts_ms': 7000, 'role': role or 'backend',
                 'trigger': trigger, 'summary': 'manual summary',
                 'threads_total': 1, 'stuck_count': 0}]


def _req(port, method, path, token=None, body=None):
    """使用 http.client 直连本机临时监控端口（仅回环地址）。"""
    conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
    headers = {}
    if token:
        headers['Authorization'] = f'Bearer {token}'
    payload = None
    if body is not None:
        payload = json.dumps(body).encode('utf-8')
        headers['Content-Type'] = 'application/json'
    try:
        conn.request(method, path, body=payload, headers=headers)
        resp = conn.getresponse()
        raw = resp.read()
        return resp.status, json.loads(raw.decode() or '{}')
    finally:
        conn.close()


def test_http_threads_api(tmp_path):
    cfg = _http_cfg(tmp_path)
    svc = _HttpSvc(cfg)
    server = create_server(cfg, svc)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    token = cfg.token
    try:
        assert _req(port, 'GET', '/api/threads')[0] == 401
        status, body = _req(port, 'GET', '/api/threads', token)
        assert status == 200
        assert body['roles']['backend']['threadsTotal'] == 1
        assert len(body['roles']['backend']['threads']) == 1
        assert body['snapshots'][0]['id'] == svc.sid
        assert body['meta']['stuckSec'] == 60.0
        status, body = _req(port, 'GET', '/api/threads?role=backend', token)
        assert status == 200 and body['role'] == 'backend'
        assert body['threads'][0]['name'] == 'waitress-1'
        assert _req(port, 'GET', '/api/threads?role=bad', token)[0] == 400
        status, body = _req(port, 'GET', f'/api/threads/snapshots/{svc.sid}', token)
        assert status == 200
        assert body['payload']['threads'][0]['name'] == 'waitress-1'
        assert _req(port, 'GET', '/api/threads/snapshots/99999', token)[0] == 404
        assert _req(port, 'GET', '/api/threads/snapshots/abc', token)[0] == 400
        status, body = _req(port, 'POST', '/api/threads/capture', token, {})
        assert status == 200 and body['ok'] is True and len(body['snapshots']) == 1
        assert body['snapshots'][0]['trigger'] == 'manual'
        status, body = _req(port, 'POST', '/api/threads/capture', token, {'role': 'proxy'})
        assert status == 200 and body['snapshots'][0]['role'] == 'proxy'
        assert _req(port, 'POST', '/api/threads/capture', token, {'role': 'bad'})[0] == 400
        assert _req(port, 'POST', '/api/threads/capture', token, {'x': 1})[0] == 400
    finally:
        server.shutdown()
        server.server_close()

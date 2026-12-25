from pathlib import Path
from monitor.config import Thresholds, StackConfig, MonitorConfig
from monitor.service import MonitorService, scalar_metrics
from monitor.store import MonitorStore
from monitor.alerts import AlertEngine


class _Host:
    def collect(self, **kw):
        return {'cpu_pct': 20.0, 'mem_available_pct': 70.0, 'disks': [],
                'net_sent_bps': 0.0, 'net_recv_bps': 0.0, 'last_error': None}


class _Procs:
    def collect(self, **kw):
        return {'roles': {'proxy': {'status': 'running'}, 'backend': {'status': 'running'},
                          'opencode': {'status': 'running'}}, 'last_error': None}


class _Svcs:
    def collect(self):
        return {'services': {'items': {'proxy': {'status': 'ok', 'latency_ms': 5.0},
                                       'backend': {'status': 'ok', 'latency_ms': 4.0},
                                       'opencode': {'status': 'ok', 'latency_ms': 3.0}}},
                'last_error': None}


class _Db:
    def collect(self):
        return {'database': {'ok': True, 'connections': 5, 'max_connections': 100,
                             'ping_ms': 2.0, 'lock_waiting': 0,
                             'idle_in_transaction': 0, 'max_xact_sec': 0.0},
                'batch': {'pending': 0, 'running': 1, 'failed_1h': 0,
                          'needs_review': 0, 'attempts_running': 1,
                          'outbox_pending': 0, 'outbox_failed': 0,
                          'lease_age_sec': 3},
                'tables': [], 'last_error': None}


class _Logs:
    def collect(self, **kw):
        return {'summary': [], 'recent_errors': [], 'last_error': None}


def _cfg(tmp_path):
    st = StackConfig(
        proxy_port=18080, backend_url='http://127.0.0.1:13001',
        backend_host='127.0.0.1', backend_port=13001, flask_port=13002,
        openapi_split=False, openapi_port=13004,
        mcp_health_url='http://127.0.0.1:13003/health',
        opencode_base_url='http://127.0.0.1:14096',
        db_host='127.0.0.1', db_port=15432, db_name='demo',
        db_user='u', db_password='p', chat_log_path='',
        log_files={'chat': str(tmp_path / 'a.log')},
        log_labels={'chat': 'ai-chat.log'}, workspace_root='', se_ws_port=13580,
        backend_threads=64)
    return MonitorConfig(
        host='127.0.0.1', port=8090, token='T' * 32,
        db_path=tmp_path / 'monitor.db', deploy_root=tmp_path,
        stack_env_file=tmp_path / 'server' / '.env',
        sample_interval=3, persist_interval=15, db_interval=10,
        retention_days=7, http_timeout=2, alert_enabled=True,
        thresholds=Thresholds(), stack=st)


def test_scalar_metrics_and_sample_once(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    store = MonitorStore(cfg.db_path)
    svc = MonitorService(cfg, store, host=_Host(), processes=_Procs(),
                         services=_Svcs(), database=_Db(), logs=_Logs(),
                         now_fn=lambda: 1000.0)
    monkeypatch.setattr('monitor.collectors.runtime.requests.get',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    snap = svc.sample_once()
    assert snap['status'] == 'ok'
    assert snap['host']['cpu_pct'] == 20.0
    assert snap['services']['items']['proxy']['latency_ms'] == 5.0
    assert snap['batch']['running'] == 1
    assert snap['runtime'] is None
    ov = svc.latest_overview()
    assert ov['status'] == 'ok' and ov['alerts'] == []
    assert scalar_metrics(snap)['host.cpu_pct'] == 20.0
    assert scalar_metrics(snap)['batch.running'] == 1.0
    # 持久化与历史
    svc.flush_samples(force=True)
    h = svc.history(['host.cpu_pct'], '15m')
    assert h['series']['host.cpu_pct'][0]['avg'] == 20.0


def test_history_rejects_unknown_metric(tmp_path, monkeypatch):
    import pytest
    cfg = _cfg(tmp_path)
    store = MonitorStore(cfg.db_path)
    svc = MonitorService(cfg, store, host=_Host(), processes=_Procs(),
                         services=_Svcs(), database=_Db(), logs=_Logs(),
                         now_fn=lambda: 1000.0)
    monkeypatch.setattr('monitor.collectors.runtime.requests.get',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    svc.sample_once()
    with pytest.raises(ValueError, match='非法 metric'):
        svc.history(['host.bogus'], '15m')



def test_openapi_threads_merged_into_runtime_and_scalar_metrics(tmp_path, monkeypatch):
    import dataclasses

    base = _cfg(tmp_path)
    cfg = dataclasses.replace(
        base, stack=dataclasses.replace(base.stack, openapi_split=True))

    class Procs:
        def collect(self, **kw):
            return {'roles': {
                'proxy': {'status': 'running'}, 'backend': {'status': 'running'},
                'opencode': {'status': 'running'},
                'openapi': {'status': 'running', 'threads': 13}},
                'last_error': None}

    class Svcs:
        def collect(self):
            return {'services': {'items': {
                'proxy': {'status': 'ok', 'latency_ms': 5.0},
                'backend': {'status': 'ok', 'latency_ms': 4.0},
                'opencode': {'status': 'ok', 'latency_ms': 3.0},
                'openapi': {'status': 'ok', 'latency_ms': 8.0}}},
                'last_error': None}

    runtime = {'threads': {'total': 40, 'byPrefix': {'waitress': 32}},
               'sse': {'active': 1, 'max': 48}, 'opencodeHubs': 1, 'listeners': 1}
    monkeypatch.setattr('monitor.service.fetch_runtime', lambda *a, **k: dict(runtime))
    svc = MonitorService(cfg, MonitorStore(cfg.db_path), host=_Host(),
                         processes=Procs(), services=Svcs(), database=_Db(),
                         logs=_Logs(), now_fn=lambda: 1000.0)
    snap = svc.sample_once()
    rt = snap['runtime']
    assert rt['threads']['mainBackendTotal'] == 40
    assert rt['threads']['openapiProcessThreads'] == 13
    assert rt['threads']['total'] == 53
    assert rt['threads_total'] == 53 and rt['openapiThreads'] == 13
    metrics = scalar_metrics(snap)
    assert metrics['runtime.threads_total'] == 53.0
    assert metrics['runtime.openapi_threads'] == 13.0
    assert 'runtime.openapi_threads' in svc.history(['runtime.openapi_threads'], '15m')['series']

    # 拆分关闭时即使进程仍在也不并入总数
    off_cfg = dataclasses.replace(cfg, stack=dataclasses.replace(cfg.stack, openapi_split=False))
    svc_off = MonitorService(off_cfg, MonitorStore(off_cfg.db_path), host=_Host(),
                             processes=Procs(), services=Svcs(), database=_Db(),
                             logs=_Logs(), now_fn=lambda: 1000.0)
    snap_off = svc_off.sample_once()
    assert snap_off['runtime']['threads']['total'] == 40
    assert snap_off['runtime']['openapiThreads'] == 0


def test_reload_stack_config_updates_stack_and_alerts(tmp_path):
    import dataclasses

    cfg = _cfg(tmp_path)
    svc = MonitorService(cfg, MonitorStore(cfg.db_path), host=_Host(),
                         processes=_Procs(), services=_Svcs(), database=_Db(),
                         logs=_Logs(), now_fn=lambda: 1000.0)
    assert svc.alerts.openapi_split is False
    new_stack = dataclasses.replace(cfg.stack, openapi_split=True, openapi_port=13044)
    new_cfg = dataclasses.replace(cfg, stack=new_stack)
    assert svc.reload_stack_config(new_cfg) is True
    assert svc.cfg.stack.openapi_split is True
    assert svc.cfg.stack.openapi_port == 13044
    assert svc.alerts.openapi_split is True
    assert svc.reload_stack_config(new_cfg) is True


def test_sampler_loop_error_surfaces_in_meta_redacted(tmp_path):
    import dataclasses
    import time

    class BoomHost:
        def __init__(self, token):
            self.token = token

        def collect(self, **kw):
            raise RuntimeError(f'boom {self.token}')

    cfg = dataclasses.replace(_cfg(tmp_path), sample_interval=0.05)
    store = MonitorStore(cfg.db_path)
    svc = MonitorService(cfg, store, host=BoomHost(cfg.token), processes=_Procs(),
                         services=_Svcs(), database=_Db(), logs=_Logs(),
                         now_fn=time.time)
    early = svc.latest_overview()
    assert early['meta']['lastErrors'] == {}
    assert 'collectorErrors' not in early['meta']
    svc.start()
    try:
        deadline = time.time() + 5
        err = None
        while time.time() < deadline:
            err = svc.latest_overview()['meta']['lastErrors'].get('sampler')
            if err:
                break
            time.sleep(0.02)
        assert err and 'RuntimeError: boom' in err
        assert cfg.token not in err and '[redacted]' in err
        ov = svc.latest_overview()
        assert ov['status'] == 'ok' and ov['alerts'] == []
    finally:
        svc.stop()


def test_service_wires_autoheal_into_snapshot_and_overview(tmp_path, monkeypatch):
    import dataclasses

    class FakeHealer:
        def __init__(self):
            self.evals = []
            self.updated = None

        def evaluate(self, snapshot, now):
            self.evals.append((snapshot, now))
            return {'enabled': True, 'roles': {}, 'from': 'eval'}

        def snapshot(self):
            return {'enabled': True, 'roles': {}, 'from': 'snapshot'}

        def update_config(self, new_cfg):
            self.updated = new_cfg

    cfg = _cfg(tmp_path)
    healer = FakeHealer()
    svc = MonitorService(cfg, MonitorStore(cfg.db_path), host=_Host(), processes=_Procs(),
                         services=_Svcs(), database=_Db(), logs=_Logs(),
                         now_fn=lambda: 1000.0, healer=healer)
    monkeypatch.setattr('monitor.collectors.runtime.requests.get',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    snap = svc.sample_once()
    assert snap['autoheal'] == {'enabled': True, 'roles': {}, 'from': 'eval'}
    assert healer.evals and healer.evals[0][0]['processes']['roles']['proxy']['status'] == 'running'
    assert svc.latest_overview()['autoheal']['from'] == 'snapshot'
    new_cfg = dataclasses.replace(
        cfg, stack=dataclasses.replace(cfg.stack, openapi_split=True))
    assert svc.reload_stack_config(new_cfg) is True
    assert healer.updated is svc.cfg


def test_service_wires_crash_diagnostics_into_overview(tmp_path, monkeypatch):
    import dataclasses

    class FakeCrash:
        def __init__(self):
            self.observed = []
            self.updated = None

        def observe(self, snapshot, now):
            self.observed.append((snapshot, now))
            return []

        def recent(self, limit=10):
            return [{'id': 1, 'role': 'proxy', 'category': 'unknown',
                     'summary': 'gone', 'ts_ms': 1000, 'evidence': {}}]

        def update_config(self, new_cfg):
            self.updated = new_cfg

    cfg = _cfg(tmp_path)
    crash = FakeCrash()
    svc = MonitorService(cfg, MonitorStore(cfg.db_path), host=_Host(), processes=_Procs(),
                         services=_Svcs(), database=_Db(), logs=_Logs(),
                         now_fn=lambda: 1000.0, crash_diag=crash)
    monkeypatch.setattr('monitor.collectors.runtime.requests.get',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    svc.sample_once()
    assert crash.observed and crash.observed[0][1] == 1000.0
    ov = svc.latest_overview()
    assert ov['crashes'][0]['summary'] == 'gone'
    assert svc.recent_crashes(5)[0]['id'] == 1
    new_cfg = dataclasses.replace(
        cfg, stack=dataclasses.replace(cfg.stack, openapi_split=True))
    assert svc.reload_stack_config(new_cfg) is True
    assert crash.updated is svc.cfg

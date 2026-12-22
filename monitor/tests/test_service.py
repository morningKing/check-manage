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

from monitor.alerts import AlertEngine
from monitor.config import Thresholds


def _snap(**over):
    base = {
        'host': {'cpu_pct': 5.0, 'mem_available_pct': 80.0,
                 'disks': [{'device': 'C', 'free_pct': 50.0, 'is_deploy_disk': True}]},
        'processes': {'roles': {
            'proxy': {'status': 'running'}, 'backend': {'status': 'running'},
            'opencode': {'status': 'running'}}},
        'services': {'items': {
            'proxy': {'status': 'ok'}, 'backend': {'status': 'ok'},
            'opencode': {'status': 'ok'}}},
        'database': {'ok': True, 'connections': 5, 'max_connections': 100,
                     'lock_waiting': 0, 'idle_in_transaction': 0, 'max_xact_sec': 0.0},
        'batch': {'failed_1h': 0, 'outbox_pending': 0, 'outbox_failed': 0,
                  'lease_age_sec': 5},
        'runtime': {'threads_total': 40, 'sse_active': 1, 'sse_max': 48},
        'logs': {'summary': [], 'recent_errors': []},
    }
    for k, v in over.items():
        base[k] = v
    return base


def test_critical_service_down_fires_immediately_and_recovers():
    events = []
    eng = AlertEngine(Thresholds(warmup_samples=2, cooldown_sec=60),
                      store=None)
    s = _snap()
    s['processes']['roles']['backend'] = {'status': 'missing'}
    e1 = eng.evaluate(s, 1000.0)
    assert any(e['alert_key'] == 'proc.backend' and e['event'] == 'fired' for e in e1)
    assert eng.overall_status() == 'critical'
    e2 = eng.evaluate(_snap(), 1001.0)
    assert e2 == []
    e3 = eng.evaluate(_snap(), 1002.0)
    assert any(e['alert_key'] == 'proc.backend' and e['event'] == 'resolved' for e in e3)
    assert eng.overall_status() == 'ok'


def test_cpu_sustained_debounce_and_cooldown():
    eng = AlertEngine(Thresholds(cpu_pct=85, cpu_sustain_sec=15, warmup_samples=2,
                                 cooldown_sec=60))
    hot = _snap(host={'cpu_pct': 95.0, 'mem_available_pct': 80.0,
                      'disks': [{'device': 'C', 'free_pct': 50.0, 'is_deploy_disk': True}]})
    assert eng.evaluate(hot, 1000.0) == []
    fired = eng.evaluate(hot, 1001.0)
    assert any(e['alert_key'] == 'cpu.high' and e['event'] == 'fired' for e in fired)
    # 恢复需连续 warmup 次
    assert eng.evaluate(_snap(), 1002.0) == []
    resolved = eng.evaluate(_snap(), 1003.0)
    assert any(e['alert_key'] == 'cpu.high' and e['event'] == 'resolved' for e in resolved)
    # 冷却期内再次触发不重复写 fired
    eng.evaluate(hot, 1010.0)
    assert eng.evaluate(hot, 1011.0) == []
    assert eng.overall_status() == 'warning'


def test_disk_memory_db_batch_path_conditions():
    eng = AlertEngine(Thresholds(warmup_samples=1))
    s = _snap(
        host={'cpu_pct': 5.0, 'mem_available_pct': 5.0,
              'disks': [{'device': 'C', 'free_pct': 5.0, 'is_deploy_disk': True}]},
        database={'ok': True, 'connections': 95, 'max_connections': 100,
                  'lock_waiting': 2, 'idle_in_transaction': 6, 'max_xact_sec': 35.0},
        batch={'failed_1h': 9, 'outbox_pending': 3, 'outbox_failed': 1,
               'lease_age_sec': 120},
        logs={'summary': [{'error_count': 8}], 'recent_errors': []},
    )
    keys = {e['alert_key'] for e in eng.evaluate(s, 1000.0) if e['event'] == 'fired'}
    assert {'mem.crit', 'disk.free.crit.C', 'db.conn.high', 'db.lock_wait',
            'batch.failed', 'batch.outbox', 'batch.lease', 'log.errors'} <= keys

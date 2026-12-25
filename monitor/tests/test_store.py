from monitor.store import MonitorStore, RANGES


def test_record_history_downsample_and_prune(tmp_path):
    s = MonitorStore(tmp_path / 'm.db')
    base = 1_700_000_000_000
    s.record_samples(base, {'host.cpu_pct': 10.0, 'batch.running': 1.0})
    s.record_samples(base + 15_000, {'host.cpu_pct': 30.0, 'batch.running': 2.0})
    s.record_samples(base + 30_000, {'host.cpu_pct': 50.0, 'batch.running': 3.0})
    h = s.history(['host.cpu_pct'], '15m', now_ms=base + 60_000)
    series = h['series']['host.cpu_pct']
    assert set(h) == {'range', 'stepSec', 'series'}
    assert h['range'] == '15m' and h['stepSec'] == 15
    assert len(series) == 3
    assert series[0]['avg'] == 10.0 and series[1]['avg'] == 30.0
    assert series[0]['ts'] == (base // 15_000) * 15_000
    assert RANGES['7d'][1] == 900_000
    counts = s.prune(7.0, now_ms=base + 8 * 86_400_000)
    # 3 timestamps x 2 metrics = 6 metric_samples rows deleted; no alert events.
    assert counts == (6, 0)


def test_alert_events_persist_and_order(tmp_path):
    s = MonitorStore(tmp_path / 'm.db')
    s.record_alert_event(2000, 'cpu.high', 'warning', 'fired', 'CPU high', 91.0)
    s.record_alert_event(1000, 'proc.backend', 'critical', 'resolved', 'backend ok')
    rows = s.recent_alert_events(10)
    assert [r['alert_key'] for r in rows] == ['cpu.high', 'proc.backend']
    assert rows[0]['event'] == 'fired' and rows[0]['value'] == 91.0


def test_crash_incidents_persist_update_order_and_prune(tmp_path):
    s = MonitorStore(tmp_path / 'm.db')
    first = s.record_crash_incident(1000, 'proxy', 'unknown', 'first', {'k': 1})
    second = s.record_crash_incident(2000, 'backend', 'python_exception', 'second',
                                     {'evidence': [1]})
    s.update_crash_incident(first, 'native_crash', 'updated', {'k': 2},
                            updated_at_ms=3000)
    rows = s.recent_crash_incidents(10)
    assert [r['id'] for r in rows] == [second, first]
    assert rows[1]['category'] == 'native_crash'
    assert rows[1]['summary'] == 'updated'
    assert rows[1]['evidence'] == {'k': 2}
    assert rows[1]['updated_at_ms'] == 3000
    counts = s.prune(7.0, now_ms=2000 + 8 * 86_400_000)
    assert counts == (0, 0)
    assert s.recent_crash_incidents(10) == []

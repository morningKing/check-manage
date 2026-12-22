"""采样编排：周期采集 → 告警 → 内存快照 + SQLite 持久化。"""
from __future__ import annotations

import threading
import time
from collections import deque

from monitor.alerts import AlertEngine
from monitor.collectors.database import DatabaseCollector
from monitor.collectors.host import HostCollector
from monitor.collectors.logs import LogCollector
from monitor.collectors.processes import ProcessCollector
from monitor.collectors.runtime import fetch_runtime
from monitor.collectors.services import ServiceCollector


def scalar_metrics(snapshot: dict) -> dict[str, float]:
    out: dict[str, float] = {}
    h = snapshot.get('host') or {}
    for src, dst in (('cpu_pct', 'host.cpu_pct'),
                     ('mem_available_pct', 'host.mem_available_pct'),
                     ('swap_pct', 'host.swap_pct'),
                     ('net_sent_bps', 'host.net_sent_bps'),
                     ('net_recv_bps', 'host.net_recv_bps')):
        v = h.get(src)
        if isinstance(v, (int, float)):
            out[dst] = float(v)
    for d in h.get('disks') or []:
        dev, free = d.get('device'), d.get('free_pct')
        if dev and isinstance(free, (int, float)):
            out[f'disk.{dev}.free_pct'] = float(free)
    for key, item in ((snapshot.get('services') or {}).get('items') or {}).items():
        if isinstance((item or {}).get('latency_ms'), (int, float)):
            out[f'svc.{key}.latency_ms'] = float(item['latency_ms'])
    db = snapshot.get('database') or {}
    if isinstance(db.get('ping_ms'), (int, float)):
        out['db.ping_ms'] = float(db['ping_ms'])
    if isinstance(db.get('connections'), (int, float)):
        out['db.connections'] = float(db['connections'])
    for k in ('pending', 'running', 'failed_1h', 'needs_review',
              'attempts_running', 'outbox_pending', 'outbox_failed', 'lease_age_sec'):
        v = (snapshot.get('batch') or {}).get(k)
        if isinstance(v, (int, float)):
            out[f'batch.{k}'] = float(v)
    rt = snapshot.get('runtime') or {}
    if isinstance(rt, dict):
        threads = rt.get('threads') if isinstance(rt.get('threads'), dict) else {}
        tval = threads.get('total')
        if not isinstance(tval, (int, float)):
            tval = rt.get('threads_total')
        if isinstance(tval, (int, float)):
            out['runtime.threads_total'] = float(tval)
        sse = rt.get('sse') if isinstance(rt.get('sse'), dict) else {}
        sval = sse.get('active')
        if not isinstance(sval, (int, float)):
            sval = rt.get('sse_active')
        if isinstance(sval, (int, float)):
            out['runtime.sse_active'] = float(sval)
        if isinstance(rt.get('opencodeHubs'), (int, float)):
            out['runtime.hub_count'] = float(rt['opencodeHubs'])
    for role, item in ((snapshot.get('processes') or {}).get('roles') or {}).items():
        for src, dst in (('threads', 'threads'), ('rss_mb', 'rss_mb'), ('cpu_pct', 'cpu_pct')):
            v = (item or {}).get(src)
            if isinstance(v, (int, float)):
                out[f'proc.{role}.{dst}'] = float(v)
    return out


def _runtime_for_alerts(runtime) -> dict | None:
    """Add flattened runtime aliases expected by AlertEngine without mutating payload."""
    if not isinstance(runtime, dict):
        return runtime
    rt = dict(runtime)
    threads = rt.get('threads') if isinstance(rt.get('threads'), dict) else {}
    sse = rt.get('sse') if isinstance(rt.get('sse'), dict) else {}
    if not isinstance(rt.get('threads_total'), (int, float)) and isinstance(threads.get('total'), (int, float)):
        rt['threads_total'] = threads['total']
    if not isinstance(rt.get('sse_active'), (int, float)) and isinstance(sse.get('active'), (int, float)):
        rt['sse_active'] = sse['active']
    if not isinstance(rt.get('sse_max'), (int, float)) and isinstance(sse.get('max'), (int, float)):
        rt['sse_max'] = sse['max']
    return rt


class MonitorService:
    def __init__(self, cfg, store, *, host=None, processes=None, services=None,
                 database=None, logs=None, now_fn=time.time):
        self.cfg = cfg
        self.store = store
        st = cfg.stack
        self.host = host or HostCollector(str(cfg.deploy_root))
        self.processes = processes or ProcessCollector()
        self.services = services or ServiceCollector(st, cfg.http_timeout)
        self.database = database or DatabaseCollector(st)
        self.logs = logs or LogCollector(st.log_files)
        self.now = now_fn
        self.alerts = AlertEngine(cfg.thresholds, store=store, enabled=cfg.alert_enabled)
        self._lock = threading.Lock()
        self._latest: dict | None = None
        self._ring: deque = deque(maxlen=200)
        self._last_db: dict | None = None
        self._last_db_at = 0.0
        self._last_persist = 0.0
        self._last_prune = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._collector_errors: dict[str, str] = {}

    def _collect_database(self, now: float) -> dict:
        if self._last_db is not None and now - self._last_db_at < self.cfg.db_interval:
            return self._last_db
        db = self.database.collect()
        self._last_db, self._last_db_at = db, now
        return db

    def sample_once(self) -> dict:
        from concurrent.futures import ThreadPoolExecutor

        now = float(self.now())
        # 各采集器互不依赖：并发执行，避免本地探测/进程扫描串行累加拖慢首屏与采样周期
        with ThreadPoolExecutor(max_workers=6, thread_name_prefix='monitor-collect') as pool:
            f_host = pool.submit(self.host.collect)
            f_processes = pool.submit(self.processes.collect)
            f_services = pool.submit(self.services.collect)
            f_db = pool.submit(self._collect_database, now)
            f_logs = pool.submit(self.logs.collect, now=now)
            f_runtime = pool.submit(fetch_runtime, self.cfg.stack.backend_url, self.cfg.http_timeout)
            host = f_host.result()
            processes = f_processes.result()
            services = f_services.result()
            db = f_db.result()
            logs = f_logs.result()
            runtime = f_runtime.result()
        snapshot = {
            'ts': int(now * 1000),
            'host': host,
            'processes': processes,
            'services': services.get('services') or {'items': {}},
            'database': db.get('database') or {},
            'batch': db.get('batch') or {},
            'tables': db.get('tables') or [],
            'runtime': runtime,
            'logs': logs,
        }
        # 记录采集器 last_error（供 overview.meta.lastErrors）
        errors = {}
        for name, raw in (('host', host), ('processes', processes),
                          ('services', services), ('database', db), ('logs', logs)):
            err = raw.get('last_error') if isinstance(raw, dict) else None
            if err:
                errors[name] = err
        self._collector_errors = errors
        alert_snapshot = snapshot
        if isinstance(runtime, dict):
            alert_snapshot = dict(snapshot)
            alert_snapshot['runtime'] = _runtime_for_alerts(runtime)
        events = self.alerts.evaluate(alert_snapshot, now)
        snapshot['events'] = events
        snapshot['alerts'] = self.alerts.active_alerts()
        snapshot['status'] = self.alerts.overall_status()
        snapshot['meta'] = {
            'sampleIntervalSec': self.cfg.sample_interval,
            'persistIntervalSec': self.cfg.persist_interval,
            'retentionDays': self.cfg.retention_days,
            'lastErrors': errors,
        }
        with self._lock:
            self._latest = snapshot
            self._ring.append(snapshot)
        self.flush_samples(now=now)
        return snapshot

    def flush_samples(self, *, now: float | None = None, force: bool = False) -> None:
        now = float(self.now() if now is None else now)
        if not force and self._latest is not None and now - self._last_persist < self.cfg.persist_interval:
            return
        if self._latest is None:
            return
        self.store.record_samples(self._latest['ts'], scalar_metrics(self._latest))
        self._last_persist = now
        if now - self._last_prune >= 3600 or self._last_prune == 0.0:
            try:
                self.store.prune(self.cfg.retention_days, now_ms=int(now * 1000))
            except Exception:
                pass
            self._last_prune = now

    def latest_overview(self) -> dict:
        with self._lock:
            if self._latest is None:
                return {'ts': int(self.now() * 1000), 'status': 'ok', 'alerts': [],
                        'meta': {'collectorErrors': {}}}
            snap = dict(self._latest)
            snap['alerts'] = self.alerts.active_alerts()
            snap['status'] = self.alerts.overall_status()
        snap.pop('events', None)
        return snap

    def history(self, metrics: list[str], range_key: str) -> dict:
        return self.store.history(metrics, range_key, now_ms=int(self.now() * 1000))

    def start(self) -> None:
        if self._thread and self._thread.is_alive():
            return
        self._stop.clear()
        self._thread = threading.Thread(target=self._loop, daemon=True,
                                        name='monitor-sampler')
        self._thread.start()

    def _loop(self) -> None:
        while not self._stop.is_set():
            try:
                self.sample_once()
            except Exception:
                # 单轮异常不得终止采样线程；下一次继续
                pass
            self._stop.wait(self.cfg.sample_interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

"""采样编排：周期采集 → 告警 → 内存快照 + SQLite 持久化。"""
from __future__ import annotations

import dataclasses
import logging
import threading
import time
from collections import deque

from monitor.alerts import AlertEngine
from monitor.config import known_history_metrics
from monitor.collectors.database import DatabaseCollector
from monitor.collectors.host import HostCollector
from monitor.collectors.logs import LogCollector
from monitor.collectors.processes import ProcessCollector
from monitor.collectors.runtime import fetch_runtime
from monitor.collectors.services import ServiceCollector
from monitor.collectors.threads import (
    ThreadSnapshotCollector, compact_threads, role_detail,
)
from monitor.crash_diag import CrashDiagnostics
from monitor.healer import AutoHealer

logger = logging.getLogger('monitor.service')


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
    if db.get('ok'):
        for key, dst in (('lock_waiting', 'db.lock_waiting'),
                         ('max_xact_sec', 'db.max_xact_sec'),
                         ('idle_in_transaction', 'db.idle_in_transaction')):
            v = db.get(key)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                out[dst] = float(v)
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
        if isinstance(rt.get('openapiThreads'), (int, float)):
            out['runtime.openapi_threads'] = float(rt['openapiThreads'])
    for role, item in ((snapshot.get('processes') or {}).get('roles') or {}).items():
        for src, dst in (('threads', 'threads'), ('rss_mb', 'rss_mb'), ('cpu_pct', 'cpu_pct')):
            v = (item or {}).get(src)
            if isinstance(v, (int, float)):
                out[f'proc.{role}.{dst}'] = float(v)
    stuck_total = (snapshot.get('threads') or {}).get('stuckTotal')
    if isinstance(stuck_total, (int, float)) and not isinstance(stuck_total, bool):
        out['runtime.threads_stuck'] = float(stuck_total)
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


def _attach_openapi_threads(runtime, processes, openapi_split: bool) -> dict | None:
    """把 OpenAPI 独立进程线程数并入 runtime 线程总数（不修改入参）。"""
    if not isinstance(runtime, dict):
        return runtime
    out = dict(runtime)
    threads = dict(out.get('threads') or {})
    main_total = threads.get('total')
    if not isinstance(main_total, (int, float)):
        main_total = out.get('threads_total')
    openapi_threads = 0
    if openapi_split:
        role = (((processes or {}).get('roles') or {}).get('openapi') or {})
        if role.get('status') == 'running':
            try:
                openapi_threads = max(0, int(role.get('threads') or 0))
            except (TypeError, ValueError):
                openapi_threads = 0
    out['openapiThreads'] = openapi_threads
    if isinstance(main_total, (int, float)):
        threads['mainBackendTotal'] = main_total
        threads['openapiProcessThreads'] = openapi_threads
        threads['total'] = int(main_total) + openapi_threads
        out['threads'] = threads
        out['threads_total'] = threads['total']
    return out


class MonitorService:
    def __init__(self, cfg, store, *, host=None, processes=None, services=None,
                 database=None, logs=None, now_fn=time.time, deploy=None, healer=None,
                 crash_diag=None, threads=None):
        self.cfg = cfg
        self.store = store
        self.deploy = deploy
        st = cfg.stack
        self._injected = {
            'host': host is not None,
            'processes': processes is not None,
            'services': services is not None,
            'database': database is not None,
            'logs': logs is not None,
            'threads': threads is not None,
        }
        self.host = host or HostCollector(str(cfg.deploy_root))
        self.processes = processes or ProcessCollector(getattr(st, 'backend_port', None))
        self.services = services or ServiceCollector(st, cfg.http_timeout)
        self.database = database or DatabaseCollector(st)
        self.logs = logs or LogCollector(st.log_files)
        self.threads = threads or ThreadSnapshotCollector(
            st, timeout=cfg.http_timeout,
            stuck_sec=cfg.thresholds.thread_stuck_sec,
            enabled=cfg.thread_snapshot_enabled)
        self.now = now_fn
        self.alerts = AlertEngine(cfg.thresholds, store=store, enabled=cfg.alert_enabled,
                                  openapi_split=cfg.stack.openapi_split)
        self.healer = healer if healer is not None else AutoHealer(
            cfg, deploy=deploy, now_fn=now_fn)
        self.crash_diag = crash_diag if crash_diag is not None else CrashDiagnostics(
            cfg, store, now_fn=now_fn)
        self._lock = threading.Lock()
        self._latest: dict | None = None
        self._ring: deque = deque(maxlen=200)
        self._last_db: dict | None = None
        self._last_db_at = 0.0
        self._last_persist = 0.0
        self._last_prune = 0.0
        self._threads_raw: dict = {}
        self._last_thread_capture_at = 0.0
        self._last_thread_capture_reasons: frozenset = frozenset()
        self._loop_error: str | None = None
        self._last_loop_log = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None

    def reload_stack_config(self, new_cfg=None) -> bool:
        """重新读取 server/.env 派生的栈配置并刷新采集器/探针与告警开关。

        Dashboard 环境配置保存 server/.env 后调用，避免 OPENAPI_SPLIT/端口/
        后端地址等改动必须重启监控进程才能被探测；monitor/.env 的端口/token/
        采样参数仍按文档要求重启监控生效。
        """
        try:
            if new_cfg is None:
                from monitor.config import load_config as _load_config
                new_cfg = _load_config()
            new_stack = new_cfg.stack
            self.cfg = dataclasses.replace(
                self.cfg, stack=new_stack, thresholds=new_cfg.thresholds)
            self.alerts.t = new_cfg.thresholds
            self.alerts.openapi_split = bool(new_stack.openapi_split)
            if self.healer is not None:
                self.healer.update_config(self.cfg)
            if self.crash_diag is not None:
                self.crash_diag.update_config(self.cfg)
            if not self._injected['host']:
                self.host = HostCollector(str(self.cfg.deploy_root))
            if not self._injected['processes']:
                self.processes = ProcessCollector(getattr(new_stack, 'backend_port', None))
            if not self._injected['services']:
                self.services = ServiceCollector(new_stack, self.cfg.http_timeout)
            if not self._injected['database']:
                self.database = DatabaseCollector(new_stack)
            if not self._injected['logs']:
                self.logs = LogCollector(new_stack.log_files)
            if not self._injected['threads']:
                self.threads = ThreadSnapshotCollector(
                    new_stack, timeout=self.cfg.http_timeout,
                    stuck_sec=self.cfg.thresholds.thread_stuck_sec,
                    enabled=self.cfg.thread_snapshot_enabled)
            elif hasattr(self.threads, 'set_stuck_sec'):
                self.threads.set_stuck_sec(self.cfg.thresholds.thread_stuck_sec)
            self._threads_raw = {}
            self._last_thread_capture_at = 0.0
            self._last_thread_capture_reasons = frozenset()
            self._last_db = None
            self._last_db_at = 0.0
            logger.info('monitor stack config reloaded: openapi_split=%s',
                        new_stack.openapi_split)
            return True
        except Exception as exc:  # noqa: BLE001
            logger.warning('monitor stack config reload failed: %s', exc)
            return False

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
        with ThreadPoolExecutor(max_workers=7, thread_name_prefix='monitor-collect') as pool:
            f_host = pool.submit(self.host.collect)
            f_processes = pool.submit(self.processes.collect)
            f_services = pool.submit(self.services.collect)
            f_db = pool.submit(self._collect_database, now)
            f_logs = pool.submit(self.logs.collect, now=now)
            f_runtime = pool.submit(fetch_runtime, self.cfg.stack.backend_url, self.cfg.http_timeout)
            f_threads = pool.submit(self.threads.collect, now)
            host = f_host.result()
            processes = f_processes.result()
            services = f_services.result()
            db = f_db.result()
            logs = f_logs.result()
            runtime = f_runtime.result()
            try:
                threads_data = f_threads.result()
            except Exception as exc:  # noqa: BLE001 —— 线程快照失败不拖垮主采样
                threads_data = {'ts': int(now * 1000), 'enabled': True, 'roles': {},
                                'lastError': self._sanitize_error(f'{type(exc).__name__}: {exc}')}
        runtime = _attach_openapi_threads(
            runtime, processes, self.cfg.stack.openapi_split)
        threads_compact = compact_threads(threads_data)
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
            'threads': threads_compact,
        }
        # 记录采集器 last_error（供 overview.meta.lastErrors；脱敏后截断）
        errors = {}
        for name, raw in (('host', host), ('processes', processes),
                          ('services', services), ('database', db), ('logs', logs)):
            err = raw.get('last_error') if isinstance(raw, dict) else None
            if err:
                errors[name] = self._sanitize_error(err)
        if isinstance(threads_compact, dict) and threads_compact.get('lastError'):
            errors['threads'] = self._sanitize_error(threads_compact['lastError'])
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
        if self.healer is not None:
            snapshot['autoheal'] = self.healer.evaluate(snapshot, now)
        if self.crash_diag is not None:
            try:
                self.crash_diag.observe(snapshot, now)
            except Exception as exc:  # noqa: BLE001 —— 诊断失败不影响采样
                logger.warning('crash diagnostics observe failed: %s', exc)
        with self._lock:
            self._latest = snapshot
            self._threads_raw = threads_data
            self._ring.append(snapshot)
        self._maybe_auto_capture_threads(now, snapshot)
        self.flush_samples(now=now)
        return snapshot

    def _thread_capture_reasons(self, snapshot: dict) -> list[str]:
        reasons: list[str] = []
        db = snapshot.get('database') or {}
        try:
            if (db.get('lock_waiting') or 0) > 0:
                reasons.append('db_lock_wait')
            if (db.get('idle_in_transaction') or 0) > 5:
                reasons.append('db_idle_in_tx')
            if (db.get('max_xact_sec') or 0) > 30:
                reasons.append('db_long_xact')
        except (TypeError, ValueError):
            pass
        for key, item in ((snapshot.get('services') or {}).get('items') or {}).items():
            if not isinstance(item, dict):
                continue
            status = item.get('status')
            if status and status not in ('ok', 'disabled'):
                reasons.append(f'service_{key}_down')
            lat = item.get('latency_ms')
            if (isinstance(lat, (int, float)) and not isinstance(lat, bool)
                    and lat >= self.cfg.thresholds.thread_capture_latency_ms):
                reasons.append(f'service_{key}_slow')
        rt = snapshot.get('runtime')
        if isinstance(rt, dict):
            threads = rt.get('threads') if isinstance(rt.get('threads'), dict) else {}
            total = threads.get('total')
            if not isinstance(total, (int, float)):
                total = rt.get('threads_total')
            if (isinstance(total, (int, float)) and not isinstance(total, bool)
                    and total > self.cfg.thresholds.backend_threads_warn):
                reasons.append('threads_high')
            ot = rt.get('openapiThreads')
            if (isinstance(ot, (int, float)) and not isinstance(ot, bool)
                    and ot > self.cfg.thresholds.openapi_threads_warn):
                reasons.append('openapi_threads_high')
            sse = rt.get('sse') if isinstance(rt.get('sse'), dict) else {}
            active, max_sse = sse.get('active'), sse.get('max')
            if (isinstance(active, (int, float)) and isinstance(max_sse, (int, float))
                    and not isinstance(active, bool) and max_sse > 0
                    and active / max_sse > 0.9):
                reasons.append('sse_saturated')
        if ((snapshot.get('threads') or {}).get('stuckTotal') or 0) > 0:
            reasons.append('thread_stuck')
        return reasons

    def _store_thread_snapshots(self, threads_data: dict, *, trigger: str,
                                now: float, role: str | None = None) -> list[dict]:
        metas: list[dict] = []
        for r, item in (threads_data.get('roles') or {}).items():
            if role and r != role:
                continue
            if not isinstance(item, dict) or not item.get('ok'):
                continue
            threads = item.get('threads') or []
            stuck = int(item.get('stuckCount') or 0)
            total = int(item.get('threadsTotal') or len(threads))
            summary = f'{r}: {total} 线程, 卡死候选 {stuck}'
            if item.get('waitedMaxSec'):
                summary += f", 最长等待 {item.get('waitedMaxSec')}s"
            ts_ms = int(item.get('ts') or threads_data.get('ts') or now * 1000)
            payload = {
                'ts': ts_ms, 'role': r, 'process': item.get('process'),
                'pid': item.get('pid'), 'threadsTotal': total, 'stuckCount': stuck,
                'stuckSecThreshold': item.get('stuckSecThreshold'),
                'waitedMaxSec': item.get('waitedMaxSec'),
                'byPrefix': item.get('byPrefix') or {},
                'waitKinds': item.get('waitKinds') or {},
                'threads': threads,
            }
            sid = self.store.record_thread_snapshot(
                ts_ms, r, trigger, summary, payload,
                threads_total=total, stuck_count=stuck)
            metas.append({'id': sid, 'ts_ms': ts_ms, 'role': r, 'trigger': trigger,
                          'summary': summary, 'threads_total': total,
                          'stuck_count': stuck})
        return metas

    def _maybe_auto_capture_threads(self, now: float, snapshot: dict) -> list[dict]:
        if not self.cfg.thread_snapshot_enabled:
            return []
        reasons = self._thread_capture_reasons(snapshot)
        if not reasons:
            self._last_thread_capture_reasons = frozenset()
            return []
        reasons_set = frozenset(reasons)
        cooldown = max(0.0, float(self.cfg.thread_capture_cooldown_sec))
        if (self._last_thread_capture_at > 0
                and now - self._last_thread_capture_at < cooldown
                and not (reasons_set - self._last_thread_capture_reasons)):
            return []
        with self._lock:
            threads_data = self._threads_raw
        trigger = 'auto:' + ','.join(sorted(reasons_set))
        metas = self._store_thread_snapshots(threads_data, trigger=trigger, now=now)
        if metas:
            self._last_thread_capture_at = now
            self._last_thread_capture_reasons = reasons_set
        return metas

    def capture_thread_snapshot(self, role: str | None = None,
                                trigger: str = 'manual',
                                now: float | None = None) -> list[dict]:
        now = float(self.now() if now is None else now)
        if not self.cfg.thread_snapshot_enabled:
            return []
        try:
            threads_data = self.threads.collect(now)
        except Exception:  # noqa: BLE001
            threads_data = self._threads_raw if isinstance(self._threads_raw, dict) else {}
        compact = compact_threads(threads_data)
        with self._lock:
            self._threads_raw = threads_data
            if isinstance(self._latest, dict):
                latest = dict(self._latest)
                latest['threads'] = compact
                self._latest = latest
        return self._store_thread_snapshots(threads_data, trigger=trigger, now=now,
                                            role=role)

    def threads_view(self, role: str | None = None) -> dict:
        with self._lock:
            raw = self._threads_raw if isinstance(self._threads_raw, dict) else {}
        if role:
            detail = role_detail(raw, role)
            if detail is None:
                return {'ts': raw.get('ts'), 'role': role, 'ok': False,
                        'error': '尚未采集到该进程线程快照'}
            return detail
        return {
            'ts': raw.get('ts'),
            'enabled': bool(self.cfg.thread_snapshot_enabled),
            'roles': raw.get('roles') or {},
            'lastError': raw.get('lastError'),
            'meta': {
                'stuckSec': self.cfg.thresholds.thread_stuck_sec,
                'captureCooldownSec': self.cfg.thread_capture_cooldown_sec,
                'captureLatencyMs': self.cfg.thresholds.thread_capture_latency_ms,
            },
        }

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

    def _sanitize_error(self, value) -> str:
        text = str(value)
        for secret in (self.cfg.token, getattr(self.cfg.stack, 'db_password', '')):
            if secret and len(secret) >= 4:
                text = text.replace(secret, '[redacted]')
        return text[:300]

    def recent_crashes(self, limit: int = 10) -> list[dict]:
        if self.crash_diag is not None:
            return self.crash_diag.recent(limit)
        return self.store.recent_crash_incidents(limit)

    def latest_overview(self) -> dict:
        healer_view = self.healer.snapshot() if self.healer is not None else None
        crashes_view = self.recent_crashes(10)
        with self._lock:
            meta = {'sampleIntervalSec': self.cfg.sample_interval,
                    'persistIntervalSec': self.cfg.persist_interval,
                    'retentionDays': self.cfg.retention_days,
                    'lastErrors': {}}
            if self._loop_error:
                meta['lastErrors']['sampler'] = self._loop_error
            if self._latest is None:
                return {'ts': int(self.now() * 1000), 'status': 'ok', 'alerts': [],
                        'meta': meta, 'autoheal': healer_view, 'crashes': crashes_view}
            snap = dict(self._latest)
            snap_meta = dict(snap.get('meta') or {})
            errs = dict(snap_meta.get('lastErrors') or {})
            if self._loop_error:
                errs['sampler'] = self._loop_error
            snap_meta['lastErrors'] = errs
            snap['meta'] = snap_meta
            snap['alerts'] = self.alerts.active_alerts()
            snap['status'] = self.alerts.overall_status()
            if healer_view is not None:
                snap['autoheal'] = healer_view
            snap['crashes'] = crashes_view
        snap.pop('events', None)
        return snap

    def history(self, metrics: list[str], range_key: str) -> dict:
        with self._lock:
            snapshot = self._latest
        allowed = known_history_metrics(self.cfg, snapshot)
        for metric in metrics:
            if not isinstance(metric, str) or len(metric) > 80 or metric not in allowed:
                raise ValueError(f'非法 metric: {metric}')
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
            except Exception as exc:  # noqa: BLE001
                # 单轮异常不得终止采样线程；错误信息脱敏后进入 overview.meta.lastErrors
                try:
                    now = float(self.now())
                except Exception:  # noqa: BLE001
                    now = time.time()
                msg = self._sanitize_error(f'{type(exc).__name__}: {exc}')
                with self._lock:
                    self._loop_error = msg
                    should_log = (self._last_loop_log == 0.0 or
                                  now - self._last_loop_log >= 60)
                    if should_log:
                        self._last_loop_log = now
                if should_log:
                    logger.exception('monitor sampler loop failed: %s', msg)
            self._stop.wait(self.cfg.sample_interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)

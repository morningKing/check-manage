"""阈值告警引擎：持续去抖、临界立即触发、冷却、自动恢复。"""
from __future__ import annotations

import threading
import time

from monitor.config import Thresholds


class AlertEngine:
    def __init__(self, thresholds: Thresholds, store=None, enabled: bool = True,
                 openapi_split: bool = False):
        self.t = thresholds
        self.store = store
        self.enabled = enabled
        self.openapi_split = openapi_split
        self._states: dict[str, dict] = {}
        # 采样线程 evaluate 与 HTTP 线程 active_alerts/overall_status 并发访问；
        # RLock 覆盖所有 _states 读写，evaluate 内部读取快照后再调用本类方法也可重入。
        self._lock = threading.RLock()

    def reset(self) -> None:
        with self._lock:
            self._states.clear()

    def _emit(self, now_ms: int, key: str, severity: str, event: str,
              message: str, value) -> dict | None:
        evt = {'ts_ms': now_ms, 'alert_key': key, 'severity': severity,
               'event': event, 'message': message, 'value': value}
        if self.store is not None:
            self.store.record_alert_event(now_ms, key, severity, event, message, value)
        return evt

    def evaluate(self, snapshot: dict, now: float) -> list[dict]:
        with self._lock:
            return self._evaluate_locked(snapshot, now)

    def _evaluate_locked(self, snapshot: dict, now: float) -> list[dict]:
        if not self.enabled:
            return []
        now_ms = int(now * 1000)
        conditions = self._conditions(snapshot)
        events = []
        seen_keys = set()
        for key, severity, active, message, value, sustained in conditions:
            seen_keys.add(key)
            st = self._states.setdefault(key, {
                'active': False, 'true_streak': 0, 'false_streak': 0,
                'since': None, 'first_ts': None, 'last_seen': None, 'last_fired': None,
                'severity': severity, 'message': message, 'value': value,
            })
            st['severity'] = severity
            st['message'] = message
            st['value'] = value
            if st['active']:
                st['last_seen'] = now_ms
            if active:
                st['true_streak'] += 1
                st['false_streak'] = 0
                if st['since'] is None:
                    st['since'] = now
                enough = (st['true_streak'] >= self.t.warmup_samples or
                          (not sustained and st['true_streak'] >= 1) or
                          (sustained and now - st['since'] >= self.t.cpu_sustain_sec))
                if not st['active'] and enough:
                    st['active'] = True
                    st['first_ts'] = now_ms
                    st['last_seen'] = now_ms
                    st['false_streak'] = 0
                    in_cooldown = (st['last_fired'] is not None and
                                   now - st['last_fired'] < self.t.cooldown_sec)
                    if not in_cooldown:
                        st['last_fired'] = now
                        ev = self._emit(now_ms, key, severity, 'fired', message, value)
                        if ev:
                            events.append(ev)
            else:
                st['true_streak'] = 0
                st['since'] = None
                if st['active']:
                    st['false_streak'] += 1
                    if st['false_streak'] >= self.t.warmup_samples:
                        st['active'] = False
                        st['false_streak'] = 0
                        st['first_ts'] = None
                        st['last_seen'] = None
                        ev = self._emit(now_ms, key, 'info', 'resolved',
                                        f'{st["message"]}（已恢复）', value)
                        if ev:
                            events.append(ev)
        # 条件消失的键（例如被监控对象被移除）按恢复正常处理
        for key, st in list(self._states.items()):
            if key in seen_keys:
                continue
            if st['active']:
                st['active'] = False
                st['true_streak'] = 0
                st['false_streak'] = 0
                st['first_ts'] = None
                st['last_seen'] = None
                ev = self._emit(now_ms, key, 'info', 'resolved',
                                f'{st["message"]}（已恢复）', st.get('value'))
                if ev:
                    events.append(ev)
        return events

    def _conditions(self, s: dict):
        t = self.t
        host = s.get('host') or {}
        procs = (s.get('processes') or {}).get('roles') or {}
        svcs = (s.get('services') or {}).get('items') or {}
        db = s.get('database') or {}
        batch = s.get('batch') or {}
        runtime = s.get('runtime') or {}
        logs = s.get('logs') or {}
        out = []
        for role, label in (('proxy', 'Proxy 进程'), ('backend', '主后端进程'),
                            ('opencode', 'OpenCode 进程')):
            st = (procs.get(role) or {}).get('status')
            out.append((f'proc.{role}', 'critical', st != 'running',
                        f'{label}不可用', st, False))
        for key, label in (('proxy', 'Proxy 健康探针'), ('backend', '主后端健康探针'),
                           ('opencode', 'OpenCode 健康探针')):
            item = svcs.get(key) or {}
            enabled = item.get('status') != 'disabled'
            out.append((f'svc.{key}', 'critical',
                        bool(enabled and item.get('status') not in ('ok',)),
                        f'{label}异常: {item.get("detail") or "不可达"}',
                        item.get('http_status'), False))
        if self.openapi_split:
            st = (procs.get('openapi') or {}).get('status')
            out.append(('proc.openapi', 'critical', st != 'running',
                        'OpenAPI 后端进程不可用', st, False))
            item = svcs.get('openapi') or {}
            out.append(('svc.openapi', 'critical', item.get('status') != 'ok',
                        f'OpenAPI 后端健康探针异常: {item.get("detail") or "不可达"}',
                        item.get('http_status'), False))
            ot = (procs.get('openapi') or {}).get('threads')
            if isinstance(ot, (int, float)):
                out.append(('runtime.openapi_threads', 'warning',
                            ot > t.openapi_threads_warn,
                            f'OpenAPI 后端线程数 {ot} 偏高', ot, False))
        out.append(('db.connection', 'critical', not bool(db.get('ok')),
                    f'PostgreSQL 不可用: {db.get("error") or "连接失败"}',
                    db.get('ping_ms'), False))
        mem = host.get('mem_available_pct')
        if isinstance(mem, (int, float)):
            out.append(('mem.crit', 'critical', mem < t.mem_available_crit_pct,
                        f'可用内存 {mem:.1f}% 低于严重阈值', mem, False))
            out.append(('mem.warn', 'warning',
                        t.mem_available_crit_pct <= mem < t.mem_available_warn_pct,
                        f'可用内存 {mem:.1f}% 偏低', mem, False))
        for disk in host.get('disks') or []:
            dev = str(disk.get('device') or disk.get('mount') or '?')
            free = disk.get('free_pct')
            if not isinstance(free, (int, float)):
                continue
            out.append((f'disk.free.crit.{dev}', 'critical', free < t.disk_free_crit_pct,
                        f'磁盘 {dev} 剩余 {free:.1f}% 严重不足', free, False))
            out.append((f'disk.free.warn.{dev}', 'warning',
                        t.disk_free_crit_pct <= free < t.disk_free_warn_pct,
                        f'磁盘 {dev} 剩余 {free:.1f}% 偏低', free, False))
        cpu = host.get('cpu_pct')
        if isinstance(cpu, (int, float)):
            out.append(('cpu.high', 'warning', cpu >= t.cpu_pct,
                        f'CPU 使用率 {cpu:.1f}% 偏高', cpu, True))
        conns, maxc = db.get('connections'), db.get('max_connections')
        if isinstance(conns, (int, float)) and isinstance(maxc, (int, float)) and maxc > 0:
            pct = conns / maxc * 100
            out.append(('db.conn.high', 'warning', pct > t.db_conn_warn_pct,
                        f'PG 连接使用率 {pct:.1f}%', pct, False))
        if bool(db.get('ok')):
            lock_bad = ((db.get('lock_waiting') or 0) > 0 or
                        (db.get('idle_in_transaction') or 0) > 5 or
                        (db.get('max_xact_sec') or 0) > 30)
            out.append(('db.lock_wait', 'warning', lock_bad,
                        'PG 存在锁等待或长事务',
                        db.get('max_xact_sec'), False))
            out.append(('batch.failed', 'warning',
                        (batch.get('failed_1h') or 0) >= t.batch_failed_warn,
                        f'最近 1 小时失败子任务 {batch.get("failed_1h") or 0}',
                        batch.get('failed_1h'), False))
            outbox_bad = ((batch.get('outbox_pending') or 0) +
                          (batch.get('outbox_failed') or 0)) > 0
            out.append(('batch.outbox', 'warning', outbox_bad,
                        '完成回调 outbox 存在积压/失败', batch.get('outbox_pending'), False))
            age = batch.get('lease_age_sec')
            out.append(('batch.lease', 'warning',
                        age is None or age > t.lease_heartbeat_warn_sec,
                        '批 worker 租约心跳过期或缺失', age, False))
        total_err = sum(int((x or {}).get('error_count') or 0)
                        for x in (logs.get('summary') or []))
        out.append(('log.errors', 'warning', total_err >= t.log_error_warn_count,
                    f'最近日志错误 {total_err} 条', total_err, False))
        if runtime:
            threads = runtime.get('threads_total')
            if isinstance(threads, (int, float)):
                out.append(('runtime.threads', 'warning', threads > t.backend_threads_warn,
                            f'后端线程数 {threads} 偏高', threads, False))
            max_sse = runtime.get('sse_max')
            if isinstance(max_sse, (int, float)) and max_sse > 0:
                pct = (runtime.get('sse_active') or 0) / max_sse * 100
                out.append(('runtime.sse', 'warning', pct > 90,
                            f'SSE 槽位使用率 {pct:.1f}%', pct, False))
        threads = s.get('threads') or {}
        stuck_total = threads.get('stuckTotal')
        if isinstance(stuck_total, (int, float)):
            parts = []
            for role, item in (threads.get('roles') or {}).items():
                cnt = (item or {}).get('stuckCount') if isinstance(item, dict) else None
                if isinstance(cnt, (int, float)) and cnt > 0:
                    parts.append(f'{role}×{int(cnt)}')
            detail = '、'.join(parts) if parts else '无'
            out.append(('thread.stuck', 'warning', stuck_total > 0,
                        f'线程长时间未推进（卡死候选 {int(stuck_total)}）: {detail}',
                        stuck_total, False))
        return [c for c in out if c is not None]

    def active_alerts(self) -> list[dict]:
        with self._lock:
            items = list(self._states.items())
            out = []
            for key, st in items:
                if not st['active']:
                    continue
                out.append({'key': key, 'severity': st['severity'],
                            'message': st['message'], 'value': st.get('value'),
                            'first_ts': st.get('first_ts'),
                            'last_seen': st.get('last_seen') or st.get('first_ts')})
        return sorted(out, key=lambda x: (x['severity'] != 'critical', x['key']))

    def overall_status(self) -> str:
        sev = {a['severity'] for a in self.active_alerts()}
        if 'critical' in sev:
            return 'critical'
        if 'warning' in sev:
            return 'warning'
        return 'ok'

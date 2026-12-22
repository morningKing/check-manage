"""PostgreSQL 只读采集：连接/锁/批任务/租约/outbox/表膨胀。"""
from __future__ import annotations

import time
import psycopg2


class DatabaseCollector:
    def __init__(self, stack, timeout: float = 3.0, connect_fn=None):
        self.stack = stack
        self.timeout = timeout
        self.connect_fn = connect_fn or psycopg2.connect

    def _connect(self):
        return self.connect_fn(
            host=self.stack.db_host, port=self.stack.db_port,
            dbname=self.stack.db_name, user=self.stack.db_user,
            password=self.stack.db_password, connect_timeout=int(self.timeout),
            options='-c statement_timeout=2000 -c default_transaction_read_only=on',
            application_name='check_manage_monitor')

    def collect(self) -> dict:
        out = {
            'database': {'ok': False, 'ping_ms': None, 'connections': 0,
                         'max_connections': 0, 'active': 0, 'idle': 0,
                         'idle_in_transaction': 0, 'max_xact_sec': 0.0,
                         'lock_waiting': 0, 'error': None},
            'batch': {'pending': 0, 'running': 0, 'failed_1h': 0,
                      'needs_review': 0, 'paused': 0, 'attempts_running': 0,
                      'outbox_pending': 0, 'outbox_failed': 0,
                      'lease_age_sec': None, 'lease_key': None},
            'tables': [], 'last_error': None,
        }
        t0 = time.perf_counter()
        conn = None
        try:
            conn = self._connect()
            # 双重只读防线：连接 options 启用 default_transaction_read_only，
            # 并在 session 级再声明只读（只读账号缺省也可防止误写）。
            conn.set_session(readonly=True)
            db = out['database']
            db['ok'] = True
            db['ping_ms'] = round((time.perf_counter() - t0) * 1000, 1)
            cur = conn.cursor()
            cur.execute('SHOW max_connections')
            row = cur.fetchone()
            db['max_connections'] = int(row[0]) if row else 0
            cur.execute(
                "SELECT state, count(*), coalesce(max(EXTRACT(EPOCH FROM (NOW()-xact_start))), 0) "
                "FROM pg_stat_activity WHERE datname = current_database() GROUP BY state")
            states = {str(r[0]): (int(r[1]), float(r[2] or 0)) for r in cur.fetchall()}
            db['active'] = states.get('active', (0, 0.0))[0]
            db['idle'] = states.get('idle', (0, 0.0))[0]
            db['idle_in_transaction'] = states.get('idle in transaction', (0, 0.0))[0]
            db['connections'] = sum(v[0] for v in states.values())
            db['max_xact_sec'] = max([v[1] for v in states.values()] + [0.0])
            cur.execute("SELECT count(*) FROM pg_stat_activity WHERE wait_event_type = 'Lock'")
            r = cur.fetchone()
            db['lock_waiting'] = int(r[0]) if r else 0
            batch = out['batch']
            cur.execute(
                "SELECT status, count(*) FROM ai_chat_sessions "
                "WHERE deleted_at IS NULL AND batch_id IS NOT NULL "
                "AND status IN ('pending','running','failed','needs_review','paused') "
                "GROUP BY status")
            counts = {str(r[0]): int(r[1]) for r in cur.fetchall()}
            batch['pending'] = counts.get('pending', 0)
            batch['running'] = counts.get('running', 0)
            batch['failed_1h'] = 0
            batch['needs_review'] = counts.get('needs_review', 0)
            batch['paused'] = counts.get('paused', 0)
            cur.execute(
                "SELECT count(*) FROM ai_chat_sessions WHERE deleted_at IS NULL "
                "AND batch_id IS NOT NULL AND status='failed' "
                "AND created_at > NOW() - interval '1 hour'")
            r = cur.fetchone()
            batch['failed_1h'] = int(r[0]) if r else 0
            cur.execute(
                "SELECT count(*) FROM ai_execution_attempts "
                "WHERE status IN ('claimed','running','recovering')")
            r = cur.fetchone()
            batch['attempts_running'] = int(r[0]) if r else 0
            cur.execute(
                "SELECT count(*) FILTER (WHERE status='pending'), "
                "count(*) FILTER (WHERE status='failed') FROM ai_delivery_outbox")
            r = cur.fetchone()
            if r:
                batch['outbox_pending'], batch['outbox_failed'] = int(r[0] or 0), int(r[1] or 0)
            cur.execute(
                "SELECT lease_key, EXTRACT(EPOCH FROM (NOW()-heartbeat_at))::int "
                "FROM ai_batch_worker_leases ORDER BY heartbeat_at DESC LIMIT 1")
            r = cur.fetchone()
            if r:
                batch['lease_key'], batch['lease_age_sec'] = str(r[0]), int(r[1]) if r[1] is not None else None
            cur.execute(
                "SELECT relname, pg_size_pretty(pg_total_relation_size(relid)), "
                "n_live_tup, n_dead_tup, coalesce(last_autovacuum::text, '') "
                "FROM pg_stat_user_tables ORDER BY pg_total_relation_size(relid) DESC LIMIT 5")
            out['tables'] = [
                {'name': r[0], 'size': r[1], 'live': int(r[2] or 0),
                 'dead': int(r[3] or 0), 'last_autovacuum': r[4] or ''}
                for r in cur.fetchall()
            ]
            try:
                cur.close()
            except Exception:
                pass
        except Exception as exc:  # noqa: BLE001
            out['database']['ok'] = False
            out['database']['error'] = f'{type(exc).__name__}: {exc}'[:300]
            out['last_error'] = out['database']['error']
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass
        return out

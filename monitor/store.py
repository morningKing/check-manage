"""独立 SQLite 历史库（WAL，采样标量 + 告警事件，保留期清理）。"""
from __future__ import annotations

import json
import sqlite3
import time
from pathlib import Path

RANGES = {
    '15m': (900_000, 15_000),
    '1h': (3_600_000, 15_000),
    '6h': (21_600_000, 60_000),
    '24h': (86_400_000, 300_000),
    '7d': (604_800_000, 900_000),
}

_SCHEMA = """
CREATE TABLE IF NOT EXISTS metric_samples (
  metric TEXT NOT NULL,
  ts_ms INTEGER NOT NULL,
  value REAL NOT NULL,
  PRIMARY KEY (metric, ts_ms)
) WITHOUT ROWID;
CREATE TABLE IF NOT EXISTS alert_events (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_ms INTEGER NOT NULL,
  alert_key TEXT NOT NULL,
  severity TEXT NOT NULL,
  event TEXT NOT NULL,
  message TEXT NOT NULL,
  value REAL,
  meta_json TEXT
);
CREATE INDEX IF NOT EXISTS idx_alert_events_ts ON alert_events(ts_ms DESC);
CREATE TABLE IF NOT EXISTS crash_incidents (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_ms INTEGER NOT NULL,
  updated_at_ms INTEGER NOT NULL,
  role TEXT NOT NULL,
  category TEXT NOT NULL,
  summary TEXT NOT NULL,
  evidence_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_crash_incidents_ts ON crash_incidents(ts_ms DESC);
CREATE TABLE IF NOT EXISTS thread_snapshots (
  id INTEGER PRIMARY KEY AUTOINCREMENT,
  ts_ms INTEGER NOT NULL,
  role TEXT NOT NULL,
  trigger TEXT NOT NULL,
  threads_total INTEGER NOT NULL DEFAULT 0,
  stuck_count INTEGER NOT NULL DEFAULT 0,
  summary TEXT NOT NULL,
  payload_json TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_thread_snapshots_ts ON thread_snapshots(ts_ms DESC);
"""
MAX_THREAD_SNAPSHOTS = 200


class MonitorStore:
    def __init__(self, db_path: str | Path):
        self.db_path = Path(db_path)
        self.db_path.parent.mkdir(parents=True, exist_ok=True)
        with self._connect() as conn:
            conn.executescript(_SCHEMA)

    def _connect(self) -> sqlite3.Connection:
        conn = sqlite3.connect(str(self.db_path), timeout=5)
        conn.row_factory = sqlite3.Row
        conn.execute('PRAGMA journal_mode=WAL')
        conn.execute('PRAGMA busy_timeout=5000')
        return conn

    def record_samples(self, ts_ms: int, values: dict[str, float]) -> None:
        if not values:
            return
        rows = [(str(metric), int(ts_ms), float(value)) for metric, value in values.items()
                if isinstance(value, (int, float)) and not isinstance(value, bool)]
        if not rows:
            return
        with self._connect() as conn:
            conn.executemany(
                'INSERT OR REPLACE INTO metric_samples(metric, ts_ms, value) VALUES (?, ?, ?)',
                rows)

    def record_alert_event(self, ts_ms: int, alert_key: str, severity: str, event: str,
                           message: str, value: float | None = None,
                           meta: dict | None = None) -> None:
        with self._connect() as conn:
            conn.execute(
                'INSERT INTO alert_events(ts_ms, alert_key, severity, event, message, value, meta_json) '
                'VALUES (?, ?, ?, ?, ?, ?, ?)',
                (int(ts_ms), alert_key, severity, event, message,
                 value, json.dumps(meta or {}, ensure_ascii=False)))

    def recent_alert_events(self, limit: int = 100) -> list[dict]:
        limit = max(1, min(int(limit), 1000))
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT ts_ms, alert_key, severity, event, message, value, meta_json '
                'FROM alert_events ORDER BY ts_ms DESC, id DESC LIMIT ?', (limit,)).fetchall()
        out = []
        for row in rows:
            try:
                meta = json.loads(row['meta_json'] or '{}')
            except (TypeError, ValueError):
                meta = {}
            out.append({'ts_ms': row['ts_ms'], 'alert_key': row['alert_key'],
                        'severity': row['severity'], 'event': row['event'],
                        'message': row['message'], 'value': row['value'], 'meta': meta})
        return out

    def history(self, metrics: list[str], range_key: str,
                now_ms: int | None = None) -> dict:
        if range_key not in RANGES:
            raise ValueError(f'unsupported range: {range_key}')
        window_ms, bucket_ms = RANGES[range_key]
        now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        since = now_ms - window_ms
        series: dict[str, list[dict]] = {}
        with self._connect() as conn:
            for metric in metrics:
                rows = conn.execute(
                    'SELECT (ts_ms / ?) * ? AS bucket, AVG(value) AS avg, '
                    'MIN(value) AS min, MAX(value) AS max '
                    'FROM metric_samples WHERE metric = ? AND ts_ms >= ? '
                    'GROUP BY bucket ORDER BY bucket',
                    (bucket_ms, bucket_ms, metric, since)).fetchall()
                series[metric] = [
                    {'ts': int(r['bucket']), 'avg': float(r['avg']),
                     'min': float(r['min']), 'max': float(r['max'])}
                    for r in rows
                ]
        return {'range': range_key, 'stepSec': int(bucket_ms // 1000), 'series': series}

    def record_crash_incident(self, ts_ms: int, role: str, category: str,
                              summary: str, evidence: dict,
                              updated_at_ms: int | None = None) -> int:
        now_ms = int(updated_at_ms if updated_at_ms is not None else ts_ms)
        payload = json.dumps(evidence or {}, ensure_ascii=False)
        with self._connect() as conn:
            cur = conn.execute(
                'INSERT INTO crash_incidents(ts_ms, updated_at_ms, role, category, '
                'summary, evidence_json) VALUES (?, ?, ?, ?, ?, ?)',
                (int(ts_ms), now_ms, str(role), str(category), str(summary), payload))
            return int(cur.lastrowid)

    def update_crash_incident(self, incident_id: int, category: str, summary: str,
                              evidence: dict, updated_at_ms: int | None = None) -> None:
        now_ms = int(updated_at_ms if updated_at_ms is not None else time.time() * 1000)
        with self._connect() as conn:
            conn.execute(
                'UPDATE crash_incidents SET category = ?, summary = ?, evidence_json = ?, '
                'updated_at_ms = ? WHERE id = ?',
                (str(category), str(summary),
                 json.dumps(evidence or {}, ensure_ascii=False), now_ms, int(incident_id)))

    def recent_crash_incidents(self, limit: int = 20) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        with self._connect() as conn:
            rows = conn.execute(
                'SELECT id, ts_ms, updated_at_ms, role, category, summary, evidence_json '
                'FROM crash_incidents ORDER BY ts_ms DESC, id DESC LIMIT ?', (limit,)).fetchall()
        out = []
        for row in rows:
            try:
                evidence = json.loads(row['evidence_json'] or '{}')
            except (TypeError, ValueError):
                evidence = {}
            if not isinstance(evidence, dict):
                evidence = {}
            out.append({
                'id': row['id'], 'ts_ms': row['ts_ms'],
                'updated_at_ms': row['updated_at_ms'], 'role': row['role'],
                'category': row['category'], 'summary': row['summary'],
                'evidence': evidence,
            })
        return out

    def record_thread_snapshot(self, ts_ms: int, role: str, trigger: str,
                               summary: str, payload: dict,
                               threads_total: int = 0,
                               stuck_count: int = 0) -> int:
        with self._connect() as conn:
            cur = conn.execute(
                'INSERT INTO thread_snapshots(ts_ms, role, trigger, threads_total, '
                'stuck_count, summary, payload_json) VALUES (?, ?, ?, ?, ?, ?, ?)',
                (int(ts_ms), str(role), str(trigger), int(threads_total),
                 int(stuck_count), str(summary),
                 json.dumps(payload or {}, ensure_ascii=False)))
            return int(cur.lastrowid)

    def recent_thread_snapshots(self, limit: int = 30,
                                role: str | None = None) -> list[dict]:
        limit = max(1, min(int(limit), 200))
        sql = ('SELECT id, ts_ms, role, trigger, threads_total, stuck_count, summary '
               'FROM thread_snapshots')
        params: list = []
        if role:
            sql += ' WHERE role = ?'
            params.append(str(role))
        sql += ' ORDER BY ts_ms DESC, id DESC LIMIT ?'
        params.append(limit)
        with self._connect() as conn:
            rows = conn.execute(sql, tuple(params)).fetchall()
        return [{'id': r['id'], 'ts_ms': r['ts_ms'], 'role': r['role'],
                 'trigger': r['trigger'], 'threads_total': r['threads_total'],
                 'stuck_count': r['stuck_count'], 'summary': r['summary']}
                for r in rows]

    def get_thread_snapshot(self, snapshot_id: int) -> dict | None:
        with self._connect() as conn:
            row = conn.execute(
                'SELECT id, ts_ms, role, trigger, threads_total, stuck_count, '
                'summary, payload_json FROM thread_snapshots WHERE id = ?',
                (int(snapshot_id),)).fetchone()
        if not row:
            return None
        try:
            payload = json.loads(row['payload_json'] or '{}')
        except (TypeError, ValueError):
            payload = {}
        if not isinstance(payload, dict):
            payload = {}
        return {'id': row['id'], 'ts_ms': row['ts_ms'], 'role': row['role'],
                'trigger': row['trigger'], 'threads_total': row['threads_total'],
                'stuck_count': row['stuck_count'], 'summary': row['summary'],
                'payload': payload}

    def prune(self, retention_days: float, now_ms: int | None = None) -> tuple[int, int]:
        now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        cutoff = now_ms - int(retention_days * 86_400_000)
        with self._connect() as conn:
            c1 = conn.execute('DELETE FROM metric_samples WHERE ts_ms < ?', (cutoff,)).rowcount
            c2 = conn.execute('DELETE FROM alert_events WHERE ts_ms < ?', (cutoff,)).rowcount
            conn.execute('DELETE FROM crash_incidents WHERE ts_ms < ?', (cutoff,))
            conn.execute('DELETE FROM thread_snapshots WHERE ts_ms < ?', (cutoff,))
            conn.execute(
                'DELETE FROM thread_snapshots WHERE id NOT IN ('
                '  SELECT id FROM thread_snapshots ORDER BY ts_ms DESC, id DESC LIMIT ?)',
                (MAX_THREAD_SNAPSHOTS,))
        return c1, c2

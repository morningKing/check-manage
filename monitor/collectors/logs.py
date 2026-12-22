"""日志增量摘要：按字节 offset 读新增完整行，统计 ERROR/CRITICAL/异常。"""
from __future__ import annotations

import os
import re
import time

_ERROR_RE = re.compile(r'\b(ERROR|CRITICAL|Traceback|Exception|Timeout|MaxListenersExceeded|Backend unavailable|502)\b', re.I)
_MAX_READ = 256 * 1024
_MAX_RECENT = 20


class LogCollector:
    def __init__(self, log_files: dict[str, str]):
        self.log_files = dict(log_files)
        self._offsets: dict[str, int] = {}
        self._counts: dict[str, int] = {}

    def _read_new(self, source: str, path: str) -> list[tuple[int, str]]:
        try:
            size = os.path.getsize(path)
        except OSError:
            return []
        prev = self._offsets.get(source, 0)
        if size < prev:
            prev = 0
        if size == prev:
            return []
        try:
            with open(path, 'rb') as f:
                f.seek(prev)
                raw = f.read(_MAX_READ)
        except OSError:
            return []
        # 只消费完整行，half-line 留待下次
        end = raw.rfind(b'\n')
        if end < 0:
            return []
        consumed = end + 1
        self._offsets[source] = prev + consumed
        lines = []
        for line in raw[:consumed].decode('utf-8', errors='replace').splitlines():
            if line:
                lines.append((prev, line[:2000]))
        return lines

    def collect(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        now_ms = int(now * 1000)
        summary = []
        recent = []
        last_error = None
        try:
            for source, path in self.log_files.items():
                lines = self._read_new(source, path)
                err_count = 0
                for _, line in lines:
                    if _ERROR_RE.search(line):
                        err_count += 1
                        recent.append({'ts_ms': now_ms, 'source': source, 'line': line})
                self._counts[source] = self._counts.get(source, 0) + err_count
                summary.append({'source': source, 'window_sec': 0,
                                'error_count': self._counts[source]})
            recent = recent[-_MAX_RECENT:]
        except Exception as exc:  # noqa: BLE001
            last_error = f'{type(exc).__name__}: {exc}'[:300]
        return {'summary': summary, 'recent_errors': recent,
                'last_error': last_error}

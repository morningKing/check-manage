"""日志增量摘要：按 inode+offset 读新增完整行，滚动窗口统计错误。"""
from __future__ import annotations

import os
import re
import time
from collections import deque

_ERROR_RE = re.compile(
    r'(?<![A-Za-z0-9])(?:ERROR|CRITICAL|Traceback|Exception|Timeout|'
    r'EventTarget|MaxListeners|Sse capacity full|Backend unavailable)|'
    r'(?<!\d)502(?!\d)',
    re.I,
)
_MAX_READ = 256 * 1024
_MAX_RECENT = 20
_MAX_LINE_CHARS = 2000
_SKIP_MARKER_TPL = '…[超长行已跳过 {n} 字节]'
DEFAULT_WINDOW_SEC = 300


class LogCollector:
    def __init__(self, log_files: dict[str, str],
                 window_sec: float = DEFAULT_WINDOW_SEC):
        self.log_files = dict(log_files)
        self.window_sec = window_sec
        self._files: dict[str, dict] = {}
        self._error_times: dict[str, deque[float]] = {}
        self._recent: deque[dict] = deque(maxlen=_MAX_RECENT)

    def _read_new(self, source: str, path: str) -> list[str]:
        try:
            st = os.stat(path)
        except OSError:
            return []
        inode = (st.st_dev, st.st_ino)
        state = self._files.get(source)
        offset = 0
        if state and state['inode'] == inode:
            offset = state['offset']
            if st.st_size < offset:
                offset = 0
        if st.st_size == offset:
            self._files[source] = {'inode': inode, 'size': st.st_size,
                                   'offset': offset}
            return []
        try:
            with open(path, 'rb') as f:
                f.seek(offset)
                raw = f.read(_MAX_READ)
        except OSError:
            return []
        # 只消费完整行，half-line 留待下次
        end = raw.rfind(b'\n')
        if end < 0:
            if len(raw) == _MAX_READ:
                # 整块无换行 = 超长行：跳读防活锁
                self._files[source] = {
                    'inode': inode, 'size': st.st_size,
                    'offset': offset + len(raw),
                }
                return [_SKIP_MARKER_TPL.format(n=len(raw))]
            self._files[source] = {'inode': inode, 'size': st.st_size,
                                   'offset': offset}
            return []
        consumed = end + 1
        self._files[source] = {'inode': inode, 'size': st.st_size,
                               'offset': offset + consumed}
        lines = []
        for line in raw[:consumed].decode('utf-8', errors='replace').splitlines():
            if line:
                lines.append(line[:_MAX_LINE_CHARS])
        return lines

    def _prune(self, stamps: deque[float], now: float) -> None:
        cutoff = now - self.window_sec
        while stamps and stamps[0] < cutoff:
            stamps.popleft()

    def collect(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        now_ms = int(now * 1000)
        summary = []
        last_error = None
        for source, path in self.log_files.items():
            stamps = self._error_times.setdefault(source, deque())
            try:
                for line in self._read_new(source, path):
                    if _ERROR_RE.search(line):
                        stamps.append(now)
                        self._recent.append({'ts_ms': now_ms,
                                             'source': source, 'line': line})
            except Exception as exc:  # noqa: BLE001
                last_error = f'{type(exc).__name__}: {exc}'[:300]
            self._prune(stamps, now)
            summary.append({'source': source, 'window_sec': self.window_sec,
                            'error_count': len(stamps)})
        return {'summary': summary, 'recent_errors': list(self._recent),
                'last_error': last_error}

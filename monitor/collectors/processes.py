"""关键进程识别与指标采集（psutil，按命令行特征识别角色）。"""
from __future__ import annotations

import time
import psutil

ROLE_META = {
    'proxy': 'Proxy',
    'backend': '主后端',
    'openapi': 'OpenAPI 后端',
    'mcp': 'MCP 服务',
    'opencode': 'OpenCode',
    'suggest-editor': '智能写作',
    'postgres': 'PostgreSQL',
}


def classify_role(name: str, cmdline: list[str] | None) -> str | None:
    cmd = ' '.join(cmdline or [])
    line = f'{name or ""} {cmd}'.lower()
    if 'monitor/server.py' in line or 'monitor.server' in line:
        return None
    if 'proxy.py' in line:
        return 'proxy'
    if 'openapi_app' in line:
        return 'openapi'
    if 'import app' in line and 'waitress' in line:
        return 'backend'
    if 'mcp-server' in line and 'main.py' in line:
        return 'mcp'
    if 'suggest-editor-server' in line:
        return 'suggest-editor'
    if 'opencode' in (name or '').lower():
        return 'opencode'
    if 'postgres' in (name or '').lower():
        return 'postgres'
    return None


class ProcessCollector:
    def __init__(self):
        self._prev_cpu: dict[int, tuple[float, float, float]] = {}

    def collect(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        out = {'roles': {}, 'last_error': None}
        buckets: dict[str, dict] = {}
        extra_attrs = ['create_time', 'num_threads', 'memory_info', 'cpu_times']
        if getattr(psutil, 'WINDOWS', False):
            extra_attrs.append('num_handles')
        try:
            # 先只取轻量字段筛角色，避免为全部系统进程读取内存/CPU 等昂贵属性
            for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
                info = getattr(proc, 'info', {}) or {}
                role = classify_role(info.get('name') or '', info.get('cmdline') or [])
                if not role:
                    continue
                if not all(key in info for key in extra_attrs):
                    try:
                        info = {**info, **proc.as_dict(attrs=extra_attrs)}
                    except Exception:  # noqa: BLE001
                        pass
                pid = int(info.get('pid') or 0)
                ct = info.get('cpu_times')
                cpu_pct = 0.0
                if ct is not None:
                    user = float(getattr(ct, 'user', 0.0) or 0.0)
                    system = float(getattr(ct, 'system', 0.0) or 0.0)
                    total = user + system
                    prev = self._prev_cpu.get(pid)
                    if prev and now > prev[0]:
                        cpu_pct = max(0.0, (total - prev[1]) / (now - prev[0]) * 100)
                    self._prev_cpu[pid] = (now, total, 0.0)
                mem = info.get('memory_info')
                rss_mb = round((getattr(mem, 'rss', 0) or 0) / 1024 / 1024, 1)
                b = buckets.setdefault(role, {
                    'label': ROLE_META.get(role, role), 'status': 'running',
                    'pids': [], 'count': 0, 'cpu_pct': 0.0, 'rss_mb': 0.0,
                    'threads': 0, 'handles': 0,
                    'started_at': None, 'uptime_sec': None,
                })
                b['pids'].append(pid)
                b['count'] += 1
                b['cpu_pct'] = round(b['cpu_pct'] + cpu_pct, 1)
                b['rss_mb'] = round(b['rss_mb'] + rss_mb, 1)
                b['threads'] += int(info.get('num_threads') or 0)
                b['handles'] += int(info.get('num_handles') or 0)
                started = info.get('create_time')
                if started:
                    b['started_at'] = started if b['started_at'] is None else min(b['started_at'], started)
                    b['uptime_sec'] = round(max(0.0, now - started), 0)
            for role, meta in ROLE_META.items():
                if role not in buckets:
                    buckets[role] = {
                        'label': meta, 'status': 'missing', 'pids': [], 'count': 0,
                        'cpu_pct': 0.0, 'rss_mb': 0.0, 'threads': 0, 'handles': 0,
                        'started_at': None, 'uptime_sec': None,
                    }
            out['roles'] = buckets
        except Exception as exc:  # noqa: BLE001
            out['last_error'] = f'{type(exc).__name__}: {exc}'[:300]
        return out

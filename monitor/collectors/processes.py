"""关键进程识别与指标采集（psutil，按命令行特征识别角色）。"""
from __future__ import annotations

import os
import re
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


_APP_PY_RE = re.compile(r'(?:^|[\\/])app\.py$', re.I)
_MAIN_PY_RE = re.compile(r'(?:^|[\\/])main\.py$', re.I)


def _is_mcp_cwd(cwd: str | None) -> bool:
    c = str(cwd or '').replace('\\', '/').lower()
    return 'mcp-server' in [part for part in c.split('/') if part]


def _matches_mcp_python(exe_token: str, mcp_python: str) -> bool:
    if not mcp_python or not exe_token:
        return False
    try:
        return (os.path.normcase(os.path.normpath(os.path.expanduser(exe_token))) ==
                os.path.normcase(os.path.normpath(os.path.expanduser(mcp_python))))
    except (OSError, ValueError):
        return False


def _is_npm_run_mcp(tokens: list[str]) -> bool:
    # npm run mcp 的包装进程（cmd.exe/node npm-cli.js/npm）也标记为 mcp，
    # 实际 python main.py 子进程由命令行+cwd 规则识别。
    for i in range(len(tokens) - 1):
        if tokens[i] == 'run' and tokens[i + 1] == 'mcp':
            if 'npm' in ' '.join(tokens[:i + 1]):
                return True
    return False


def classify_role(name: str, cmdline: list[str] | None, cwd: str | None = '') -> str | None:
    raw_cmdline = [str(x) for x in (cmdline or [])]
    cmd = ' '.join(raw_cmdline)
    line = f'{name or ""} {cmd}'.lower()
    tokens = [t.lower().replace('\\', '/') for t in raw_cmdline]
    if 'monitor/server.py' in line or 'monitor.server' in line:
        return None
    if 'proxy.py' in line:
        return 'proxy'
    if 'openapi_app' in line:
        return 'openapi'
    if 'import app' in line and 'waitress' in line:
        return 'backend'
    # 边界匹配 app.py，避免误伤 openapi_app.py / myapp.py 等脚本
    if any(_APP_PY_RE.search(tok) for tok in tokens):
        return 'backend'
    if any(_MAIN_PY_RE.search(tok) for tok in tokens):
        mcp_python = os.environ.get('MCP_PYTHON', '').strip()
        if ('mcp-server' in line or _is_mcp_cwd(cwd)
                or (raw_cmdline and _matches_mcp_python(raw_cmdline[0], mcp_python))):
            return 'mcp'
    if _is_npm_run_mcp(tokens):
        return 'mcp'
    if 'suggest-editor-server' in line:
        return 'suggest-editor'
    if 'opencode' in (name or '').lower():
        return 'opencode'
    if 'postgres' in (name or '').lower():
        return 'postgres'
    return None


def _listener_pids_on_port(port: int | None) -> set[int]:
    if not port:
        return set()
    pids: set[int] = set()
    try:
        conns = psutil.net_connections(kind='tcp')
    except Exception:  # noqa: BLE001
        return pids
    for conn in conns or []:
        try:
            if getattr(conn, 'status', None) != getattr(psutil, 'CONN_LISTEN', 'LISTEN'):
                continue
            laddr = getattr(conn, 'laddr', None)
            lport = getattr(laddr, 'port', None)
            if lport is None and isinstance(laddr, (tuple, list)) and len(laddr) > 1:
                lport = laddr[1]
            pid = getattr(conn, 'pid', None)
            if lport is not None and int(lport) == int(port) and pid:
                pids.add(int(pid))
        except Exception:  # noqa: BLE001
            continue
    return pids


class ProcessCollector:
    def __init__(self, backend_port: int | None = None):
        self._prev_cpu: dict[int, tuple[float, float, float]] = {}
        self.backend_port = int(backend_port) if backend_port else None

    def collect(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        out = {'roles': {}, 'last_error': None}
        buckets: dict[str, dict] = {}
        extra_attrs = ['create_time', 'num_threads', 'memory_info', 'cpu_times']
        if getattr(psutil, 'WINDOWS', False):
            extra_attrs.append('num_handles')
        listener_pids = _listener_pids_on_port(self.backend_port)
        try:
            # 先只取轻量字段筛角色，避免为全部系统进程读取内存/CPU 等昂贵属性
            for proc in psutil.process_iter(['pid', 'name', 'cmdline']):
                info = getattr(proc, 'info', {}) or {}
                raw_name = info.get('name') or ''
                raw_cmdline = info.get('cmdline') or []
                line_l = f'{raw_name} {" ".join(str(x) for x in raw_cmdline)}'.lower()
                if 'monitor/server.py' in line_l or 'monitor.server' in line_l:
                    continue
                cwd = ''
                if any(_MAIN_PY_RE.search(str(x).lower().replace('\\', '/'))
                       for x in raw_cmdline):
                    try:
                        cwd = proc.cwd() or ''
                    except Exception:  # noqa: BLE001
                        cwd = ''
                role = classify_role(raw_name, raw_cmdline, cwd=cwd)
                pid = int(info.get('pid') or 0)
                if not role and pid and pid in listener_pids:
                    # 端口归属兜底：监听后端端口的进程归为 backend
                    role = 'backend'
                if not role:
                    continue
                if not all(key in info for key in extra_attrs):
                    try:
                        info = {**info, **proc.as_dict(attrs=extra_attrs)}
                    except Exception:  # noqa: BLE001
                        pass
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

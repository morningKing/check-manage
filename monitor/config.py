"""监控配置：monitor/.env + 只读解析 server/.env，不把凭据返回给 API。"""
from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path
from urllib.parse import urlsplit, urlunsplit

from dotenv import dotenv_values

LOG_FILE_ORDER = ('chat', 'serve', 'proxy', 'proxy-backend', 'proxy-mcp',
                  'proxy-se', 'proxy-openapi')
LOG_FILE_NAMES = {
    'chat': 'ai-chat.log',
    'serve': 'oc-serve.log',
    'proxy': 'proxy.log',
    'proxy-backend': 'proxy-backend.log',
    'proxy-mcp': 'proxy-mcp.log',
    'proxy-se': 'proxy-se.log',
    'proxy-openapi': 'proxy-openapi.log',
}
_PLACEHOLDER_TOKENS = {'change-me', 'changeme', 'your-token-here', 'monitor-token'}


def validate_monitor_token(token: str) -> None:
    """MONITOR_TOKEN 强度校验（配置加载与 Web 配置修改器共用）。"""
    normalized_token = str(token).strip().lower()
    if (token != token.strip() or len(token.encode('utf-8')) < 16
            or any(p in normalized_token for p in _PLACEHOLDER_TOKENS)):
        raise ValueError('MONITOR_TOKEN 必须配置为长度 >=16、无首尾空白的非占位随机令牌（只从环境/密钥注入）')

FIXED_HISTORY_METRICS = frozenset({
    'host.cpu_pct', 'host.mem_available_pct', 'host.swap_pct',
    'host.net_sent_bps', 'host.net_recv_bps',
    'db.ping_ms', 'db.connections', 'db.lock_waiting', 'db.max_xact_sec',
    'db.idle_in_transaction',
    'batch.pending', 'batch.running', 'batch.failed_1h', 'batch.needs_review',
    'batch.attempts_running', 'batch.outbox_pending', 'batch.outbox_failed',
    'batch.lease_age_sec',
    'runtime.sse_active', 'runtime.hub_count', 'runtime.threads_total',
    'runtime.openapi_threads', 'runtime.threads_stuck',
})
SERVICE_METRIC_KEYS = ('proxy', 'backend', 'openapi', 'mcp', 'opencode')
PROC_METRIC_ROLES = ('proxy', 'backend', 'openapi', 'mcp', 'opencode',
                     'suggest-editor', 'postgres')
_PROC_METRIC_SUFFIXES = ('threads', 'rss_mb', 'cpu_pct')
AUTOHEAL_DEFAULT_ROLES = ('proxy', 'backend', 'openapi', 'mcp', 'opencode')


def known_history_metrics(cfg, snapshot: dict | None = None) -> set[str]:
    """已知可查询历史指标白名单（固定标量 + 配置/最新快照生成的动态名称）。"""
    out: set[str] = set(FIXED_HISTORY_METRICS)
    for key in SERVICE_METRIC_KEYS:
        out.add(f'svc.{key}.latency_ms')
    for role in PROC_METRIC_ROLES:
        for suffix in _PROC_METRIC_SUFFIXES:
            out.add(f'proc.{role}.{suffix}')
    for letter in 'ABCDEFGHIJKLMNOPQRSTUVWXYZabcdefghijklmnopqrstuvwxyz':
        out.add(f'disk.{letter}.free_pct')
    host = (snapshot or {}).get('host') if isinstance(snapshot, dict) else {}
    for disk in (host or {}).get('disks') or []:
        dev = str((disk or {}).get('device') or '').strip()
        if dev:
            out.add(f'disk.{dev}.free_pct')
    try:
        drive = Path(cfg.deploy_root).drive.rstrip(':')
        if drive:
            out.add(f'disk.{drive}.free_pct')
    except Exception:  # noqa: BLE001
        pass
    return out


@dataclass(frozen=True)
class Thresholds:
    cpu_pct: float = 85.0
    cpu_sustain_sec: float = 15.0
    mem_available_warn_pct: float = 20.0
    mem_available_crit_pct: float = 10.0
    disk_free_warn_pct: float = 20.0
    disk_free_crit_pct: float = 10.0
    db_conn_warn_pct: float = 80.0
    lease_heartbeat_warn_sec: float = 60.0
    batch_failed_warn: float = 5.0
    log_error_warn_count: float = 5.0
    log_error_window_sec: float = 300.0
    warmup_samples: int = 3
    cooldown_sec: float = 60.0
    backend_threads_warn: float = 128.0
    openapi_threads_warn: float = 76.0
    thread_stuck_sec: float = 60.0
    thread_capture_latency_ms: float = 2000.0


@dataclass(frozen=True)
class StackConfig:
    proxy_port: int
    backend_url: str
    backend_host: str
    backend_port: int
    flask_port: int
    openapi_split: bool
    openapi_port: int
    mcp_health_url: str
    opencode_base_url: str
    db_host: str
    db_port: int
    db_name: str
    db_user: str
    db_password: str = field(repr=False)
    chat_log_path: str
    log_files: dict[str, str]
    log_labels: dict[str, str]
    workspace_root: str
    se_ws_port: int
    backend_threads: int
    backend_watchdog_enabled: bool = True
    crash_events_file: str = ''


@dataclass(frozen=True)
class MonitorConfig:
    host: str
    port: int
    token: str = field(repr=False)
    db_path: Path
    deploy_root: Path
    stack_env_file: Path
    sample_interval: float
    persist_interval: float
    db_interval: float
    retention_days: float
    http_timeout: float
    alert_enabled: bool
    thresholds: Thresholds
    stack: StackConfig
    monitor_env_file: Path | None = None
    deploy_enabled: bool = True
    deploy_upload_max_mb: int = 200
    deploy_dist_max_uncompressed_mb: int = 500
    deploy_dist_max_files: int = 5000
    deploy_git_timeout_sec: int = 120
    autoheal_enabled: bool = True
    autoheal_missing_threshold: int = 3
    autoheal_cooldown_sec: float = 30.0
    autoheal_max_backoff_sec: float = 300.0
    autoheal_stable_sec: float = 60.0
    autoheal_action_timeout_sec: float = 120.0
    autoheal_roles: tuple[str, ...] = AUTOHEAL_DEFAULT_ROLES
    thread_capture_cooldown_sec: float = 60.0
    thread_snapshot_enabled: bool = True


def monitor_env_path(cfg) -> Path:
    """配置修改器管理的 monitor/.env 实际路径（测试可用 MONITOR_ENV_FILE 隔离）。"""
    raw = getattr(cfg, 'monitor_env_file', None)
    if raw:
        return Path(raw)
    return (Path(cfg.deploy_root) / 'monitor' / '.env')


def _read_dotenv(path: Path) -> dict[str, str]:
    if not path.is_file():
        return {}
    return {k: v for k, v in dotenv_values(path).items() if v is not None}


def _get(key: str, monitor_env: dict[str, str], os_env: dict[str, str],
         stack_env: dict[str, str], default: str = '') -> str:
    if key in os_env and str(os_env[key]) != '':
        return str(os_env[key])
    if key in monitor_env and monitor_env[key] != '':
        return str(monitor_env[key])
    if key in stack_env and stack_env[key] != '':
        return str(stack_env[key])
    return default


def _num(key: str, monitor_env: dict[str, str], os_env: dict[str, str],
         stack_env: dict[str, str], default: float) -> float:
    raw = _get(key, monitor_env, os_env, stack_env, '')
    try:
        return float(raw) if raw != '' else float(default)
    except ValueError:
        return float(default)


def _int(key: str, monitor_env: dict[str, str], os_env: dict[str, str],
         stack_env: dict[str, str], default: int) -> int:
    raw = _get(key, monitor_env, os_env, stack_env, '')
    try:
        return int(raw) if raw != '' else int(default)
    except ValueError:
        return int(default)


def _bool(key: str, monitor_env: dict[str, str], os_env: dict[str, str],
          default: bool) -> bool:
    raw = _get(key, monitor_env, os_env, {}, '')
    if raw == '':
        return default
    return raw.strip().lower() not in ('0', 'false', 'no', 'off')


def _positive_int(key: str, monitor_env: dict[str, str], os_env: dict[str, str],
                  default: int, lo: int, hi: int) -> int:
    value = _int(key, monitor_env, os_env, {}, default)
    return max(lo, min(hi, value))


def _parse_url_port(url: str, default_port: int) -> tuple[str, int]:
    parts = urlsplit(url if '//' in url else f'http://{url}')
    return (parts.hostname or '127.0.0.1'), (parts.port or default_port)


def _override_url_port(url: str, raw_port: str) -> str:
    """Apply a valid OPENCODE_PORT override to the URL's port (keeps host/path)."""
    text = str(raw_port or '').strip()
    if not text:
        return url
    try:
        port = int(text)
    except ValueError:
        return url
    if not 1 <= port <= 65535:
        return url
    try:
        parts = urlsplit(url)
    except ValueError:
        return url
    host = parts.hostname or '127.0.0.1'
    if ':' in host and not host.startswith('['):
        host = f'[{host}]'
    return urlunsplit((parts.scheme or 'http', f'{host}:{port}',
                       parts.path, parts.query, parts.fragment))


def load_config(env: dict | None = None, monitor_dir: Path | None = None) -> MonitorConfig:
    monitor_dir = (Path(monitor_dir) if monitor_dir else Path(__file__).resolve().parent).expanduser().resolve()
    os_env = dict(os.environ if env is None else env)
    default_monitor_env_file = monitor_dir / '.env'
    bootstrap_env = _read_dotenv(default_monitor_env_file)
    raw_monitor_env_file = os_env.get('MONITOR_ENV_FILE') or bootstrap_env.get('MONITOR_ENV_FILE') or ''
    if raw_monitor_env_file:
        candidate = Path(str(raw_monitor_env_file)).expanduser()
        if not candidate.is_absolute():
            candidate = (monitor_dir / candidate).resolve()
        monitor_env_file = candidate
        monitor_env = bootstrap_env if candidate == default_monitor_env_file else _read_dotenv(candidate)
    else:
        monitor_env_file = default_monitor_env_file
        monitor_env = bootstrap_env
    # 测试/进程环境变量优先级：os_environ > monitor/.env > stack/.env > 默认
    deploy_root_raw = _get('MONITOR_DEPLOY_ROOT', monitor_env, os_env, {}, str(monitor_dir.parent))
    deploy_root = Path(deploy_root_raw).expanduser().resolve()
    stack_env_file = Path(_get('MONITOR_STACK_ENV_FILE', monitor_env, os_env, {},
                               str(deploy_root / 'server' / '.env'))).expanduser()
    if not stack_env_file.is_absolute():
        # 相对路径先按 monitor/ 目录解析（.env.example 的 ../server/.env 即相对 monitor/），
        # 再兼容相对部署根（server/.env）；避免依赖进程 cwd。
        candidates = [(monitor_dir / stack_env_file).resolve(),
                      (deploy_root / stack_env_file).resolve()]
        stack_env_file = next((c for c in candidates if c.is_file()), candidates[0])
    stack_env = _read_dotenv(stack_env_file)

    token = _get('MONITOR_TOKEN', monitor_env, os_env, {}, '')
    validate_monitor_token(token)

    host = _get('MONITOR_HOST', monitor_env, os_env, {}, '127.0.0.1')
    port = _int('MONITOR_PORT', monitor_env, os_env, {}, 8090)
    if not 1 <= port <= 65535:
        raise ValueError(f'MONITOR_PORT 非法: {port}')
    db_raw = _get('MONITOR_DB_PATH', monitor_env, os_env, {}, str(monitor_dir / 'data' / 'monitor.db'))
    db_path = Path(db_raw).expanduser()
    if not db_path.is_absolute():
        db_path = (monitor_dir / db_path).resolve()

    proxy_port = _int('PROXY_PORT', monitor_env, os_env, stack_env, 8080)
    backend_url = _get('BACKEND_URL', monitor_env, os_env, stack_env,
                       'http://127.0.0.1:3001').rstrip('/')
    backend_host, backend_port = _parse_url_port(backend_url, 3001)
    flask_port = _int('FLASK_PORT', monitor_env, os_env, stack_env, 3002)
    openapi_split = _get('OPENAPI_SPLIT', monitor_env, os_env, stack_env, '0').strip().lower() in (
        '1', 'true', 'yes', 'on')
    openapi_port = _int('OPENAPI_PORT', monitor_env, os_env, stack_env, 3004)
    mcp_health_url = _get('MCP_HEALTH_URL', monitor_env, os_env, stack_env,
                          'http://127.0.0.1:3003/health')
    opencode_base_url = _get('OPENCODE_BASE_URL', monitor_env, os_env, stack_env,
                             'http://127.0.0.1:4096').rstrip('/')
    opencode_port = _get('OPENCODE_PORT', monitor_env, os_env, stack_env, '')
    opencode_base_url = _override_url_port(opencode_base_url, opencode_port).rstrip('/')
    db_host = _get('DB_HOST', monitor_env, os_env, stack_env, 'localhost')
    db_port = _int('DB_PORT', monitor_env, os_env, stack_env, 5432)
    db_name = _get('DB_NAME', monitor_env, os_env, stack_env, 'casemanage')
    db_user = _get('DB_USER', monitor_env, os_env, stack_env, 'postgres')
    db_password = _get('DB_PASSWORD', monitor_env, os_env, stack_env, '')
    server_dir = deploy_root / 'server'
    chat_log = _get('AI_CHAT_LOG_FILE', monitor_env, os_env, stack_env,
                    str(server_dir / 'ai-chat.log'))
    log_files = {key: (chat_log if key == 'chat' else str(server_dir / LOG_FILE_NAMES[key]))
                 for key in LOG_FILE_ORDER}
    log_labels = {key: LOG_FILE_NAMES[key] for key in LOG_FILE_ORDER}
    crash_events_file = str(Path(_get('CRASH_EVENTS_FILE', monitor_env, os_env, stack_env,
                                      str(server_dir / 'crash-events.jsonl'))).expanduser())
    if not Path(crash_events_file).is_absolute():
        crash_events_file = str((server_dir / crash_events_file).resolve())
    workspace_root = _get('AI_WORKSPACE_ROOT', monitor_env, os_env, stack_env,
                          str(Path.home() / '.check-manage' / 'ai-workspaces'))
    se_ws_port = _int('SE_WS_PORT', monitor_env, os_env, stack_env, 3580)
    backend_threads = _int('BACKEND_THREADS', monitor_env, os_env, stack_env, 64)
    backend_threads_warn = _num('ALERT_BACKEND_THREADS_WARN', monitor_env, os_env, {}, backend_threads + 64)
    backend_watchdog_interval = _num('BACKEND_WATCHDOG_INTERVAL_SEC', monitor_env, os_env, stack_env, 3)
    openapi_threads = _int('OPENAPI_THREADS', monitor_env, os_env, stack_env, 12)
    openapi_threads_warn = _num('ALERT_OPENAPI_THREADS_WARN', monitor_env, os_env, {},
                                openapi_threads + 64)

    thresholds = Thresholds(
        cpu_pct=_num('ALERT_CPU_PCT', monitor_env, os_env, {}, 85),
        cpu_sustain_sec=_num('ALERT_CPU_SUSTAIN_SEC', monitor_env, os_env, {}, 15),
        mem_available_warn_pct=_num('ALERT_MEM_AVAILABLE_WARN_PCT', monitor_env, os_env, {}, 20),
        mem_available_crit_pct=_num('ALERT_MEM_AVAILABLE_CRIT_PCT', monitor_env, os_env, {}, 10),
        disk_free_warn_pct=_num('ALERT_DISK_FREE_WARN_PCT', monitor_env, os_env, {}, 20),
        disk_free_crit_pct=_num('ALERT_DISK_FREE_CRIT_PCT', monitor_env, os_env, {}, 10),
        db_conn_warn_pct=_num('ALERT_DB_CONN_WARN_PCT', monitor_env, os_env, {}, 80),
        lease_heartbeat_warn_sec=_num('ALERT_LEASE_HEARTBEAT_WARN_SEC', monitor_env, os_env, {}, 60),
        batch_failed_warn=_num('ALERT_BATCH_FAILED_WARN', monitor_env, os_env, {}, 5),
        log_error_warn_count=_num('ALERT_LOG_ERROR_WARN_COUNT', monitor_env, os_env, {}, 5),
        log_error_window_sec=_num('ALERT_LOG_ERROR_WINDOW_SEC', monitor_env, os_env, {}, 300),
        warmup_samples=max(1, _int('ALERT_WARMUP_SAMPLES', monitor_env, os_env, {}, 3)),
        cooldown_sec=_num('ALERT_COOLDOWN_SEC', monitor_env, os_env, {}, 60),
        backend_threads_warn=backend_threads_warn,
        openapi_threads_warn=openapi_threads_warn,
        thread_stuck_sec=_num('ALERT_THREAD_STUCK_SEC', monitor_env, os_env, {}, 60),
        thread_capture_latency_ms=_num('ALERT_THREAD_CAPTURE_LATENCY_MS', monitor_env, os_env, {}, 2000),
    )
    alert_enabled = _get('ALERT_ENABLED', monitor_env, os_env, {}, '1').strip().lower() not in (
        '0', 'false', 'no', 'off')
    stack = StackConfig(
        proxy_port=proxy_port, backend_url=backend_url, backend_host=backend_host,
        backend_port=backend_port, flask_port=flask_port, openapi_split=openapi_split,
        openapi_port=openapi_port, mcp_health_url=mcp_health_url,
        opencode_base_url=opencode_base_url, db_host=db_host, db_port=db_port,
        db_name=db_name, db_user=db_user, db_password=db_password,
        chat_log_path=chat_log, log_files=log_files, log_labels=log_labels,
        workspace_root=workspace_root, se_ws_port=se_ws_port,
        backend_threads=backend_threads,
        backend_watchdog_enabled=backend_watchdog_interval > 0,
        crash_events_file=crash_events_file,
    )
    autoheal_cooldown = max(0.0, _num('AUTOHEAL_COOLDOWN_SEC', monitor_env, os_env, {}, 30))
    raw_autoheal_roles = _get('AUTOHEAL_ROLES', monitor_env, os_env, {}, '')
    autoheal_roles = AUTOHEAL_DEFAULT_ROLES
    if raw_autoheal_roles.strip():
        wanted = {part.strip() for part in raw_autoheal_roles.split(',') if part.strip()}
        autoheal_roles = tuple(r for r in AUTOHEAL_DEFAULT_ROLES if r in wanted)
    return MonitorConfig(
        host=host, port=port, token=token, db_path=db_path, deploy_root=deploy_root,
        stack_env_file=stack_env_file,
        monitor_env_file=monitor_env_file,
        deploy_enabled=_bool('DEPLOY_ENABLED', monitor_env, os_env, True),
        deploy_upload_max_mb=_positive_int('DEPLOY_UPLOAD_MAX_MB', monitor_env, os_env, 200, 1, 4096),
        deploy_dist_max_uncompressed_mb=_positive_int('DEPLOY_DIST_MAX_UNCOMPRESSED_MB', monitor_env, os_env, 500, 1, 8192),
        deploy_dist_max_files=_positive_int('DEPLOY_DIST_MAX_FILES', monitor_env, os_env, 5000, 1, 100000),
        deploy_git_timeout_sec=_positive_int('DEPLOY_GIT_TIMEOUT_SEC', monitor_env, os_env, 120, 5, 3600),
        autoheal_enabled=_bool('AUTOHEAL_ENABLED', monitor_env, os_env, True),
        autoheal_missing_threshold=max(1, _int('AUTOHEAL_MISSING_THRESHOLD', monitor_env, os_env, {}, 3)),
        autoheal_cooldown_sec=autoheal_cooldown,
        autoheal_max_backoff_sec=max(
            autoheal_cooldown,
            _num('AUTOHEAL_MAX_BACKOFF_SEC', monitor_env, os_env, {}, 300)),
        autoheal_stable_sec=max(
            0.0, _num('AUTOHEAL_STABLE_SEC', monitor_env, os_env, {}, 60)),
        autoheal_action_timeout_sec=max(
            5.0, _num('AUTOHEAL_ACTION_TIMEOUT_SEC', monitor_env, os_env, {}, 120)),
        autoheal_roles=autoheal_roles,
        sample_interval=_num('MONITOR_SAMPLE_INTERVAL_SEC', monitor_env, os_env, {}, 3),
        persist_interval=_num('MONITOR_PERSIST_INTERVAL_SEC', monitor_env, os_env, {}, 15),
        db_interval=_num('MONITOR_DB_SAMPLE_INTERVAL_SEC', monitor_env, os_env, {}, 10),
        retention_days=_num('MONITOR_RETENTION_DAYS', monitor_env, os_env, {}, 7),
        http_timeout=_num('MONITOR_HTTP_TIMEOUT_SEC', monitor_env, os_env, {}, 2),
        alert_enabled=alert_enabled, thresholds=thresholds, stack=stack,
        thread_capture_cooldown_sec=_num('MONITOR_THREAD_CAPTURE_COOLDOWN_SEC', monitor_env, os_env, {}, 60),
        thread_snapshot_enabled=_bool('MONITOR_THREAD_SNAPSHOT_ENABLED', monitor_env, os_env, True),
    )

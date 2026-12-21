"""监控配置：monitor/.env + 只读解析 server/.env，不把凭据返回给 API。"""
from __future__ import annotations

import os
from dataclasses import dataclass
from pathlib import Path
from urllib.parse import urlsplit

from dotenv import dotenv_values

LOG_FILE_ORDER = ('chat', 'serve', 'proxy-backend', 'proxy-mcp', 'proxy-se', 'proxy-openapi')
LOG_FILE_NAMES = {
    'chat': 'ai-chat.log',
    'serve': 'oc-serve.log',
    'proxy-backend': 'proxy-backend.log',
    'proxy-mcp': 'proxy-mcp.log',
    'proxy-se': 'proxy-se.log',
    'proxy-openapi': 'proxy-openapi.log',
}
_PLACEHOLDER_TOKENS = {'change-me', 'changeme', 'your-token-here', 'monitor-token'}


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
    db_password: str
    chat_log_path: str
    log_files: dict[str, str]
    log_labels: dict[str, str]
    workspace_root: str
    se_ws_port: int
    backend_threads: int


@dataclass(frozen=True)
class MonitorConfig:
    host: str
    port: int
    token: str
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


def _parse_url_port(url: str, default_port: int) -> tuple[str, int]:
    parts = urlsplit(url if '//' in url else f'http://{url}')
    return (parts.hostname or '127.0.0.1'), (parts.port or default_port)


def load_config(env: dict | None = None, monitor_dir: Path | None = None) -> MonitorConfig:
    monitor_dir = Path(monitor_dir) if monitor_dir else Path(__file__).resolve().parent
    os_env = dict(os.environ if env is None else env)
    monitor_env = _read_dotenv(monitor_dir / '.env')
    # 测试/进程环境变量优先级：os_environ > monitor/.env > stack/.env > 默认
    deploy_root_raw = _get('MONITOR_DEPLOY_ROOT', monitor_env, os_env, {}, str(monitor_dir.parent))
    deploy_root = Path(deploy_root_raw).expanduser().resolve()
    stack_env_file = Path(_get('MONITOR_STACK_ENV_FILE', monitor_env, os_env, {},
                               str(deploy_root / 'server' / '.env'))).expanduser()
    stack_env = _read_dotenv(stack_env_file)

    token = _get('MONITOR_TOKEN', monitor_env, os_env, {}, '')
    normalized_token = token.strip().lower()
    if len(token.encode('utf-8')) < 16 or any(p in normalized_token for p in _PLACEHOLDER_TOKENS):
        raise ValueError('MONITOR_TOKEN 必须配置为长度 >=16 的非占位随机令牌（只从环境/密钥注入）')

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
    workspace_root = _get('AI_WORKSPACE_ROOT', monitor_env, os_env, stack_env,
                          str(Path.home() / '.check-manage' / 'ai-workspaces'))
    se_ws_port = _int('SE_WS_PORT', monitor_env, os_env, stack_env, 3580)
    backend_threads = _int('BACKEND_THREADS', monitor_env, os_env, stack_env, 64)
    backend_threads_warn = _num('ALERT_BACKEND_THREADS_WARN', monitor_env, os_env, {}, backend_threads + 64)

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
    )
    return MonitorConfig(
        host=host, port=port, token=token, db_path=db_path, deploy_root=deploy_root,
        stack_env_file=stack_env_file,
        sample_interval=_num('MONITOR_SAMPLE_INTERVAL_SEC', monitor_env, os_env, {}, 3),
        persist_interval=_num('MONITOR_PERSIST_INTERVAL_SEC', monitor_env, os_env, {}, 15),
        db_interval=_num('MONITOR_DB_SAMPLE_INTERVAL_SEC', monitor_env, os_env, {}, 10),
        retention_days=_num('MONITOR_RETENTION_DAYS', monitor_env, os_env, {}, 7),
        http_timeout=_num('MONITOR_HTTP_TIMEOUT_SEC', monitor_env, os_env, {}, 2),
        alert_enabled=alert_enabled, thresholds=thresholds, stack=stack,
    )

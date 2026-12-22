# System Monitor Dashboard Implementation Plan

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 构建独立常驻的系统监控 Dashboard（主机/进程/服务探针/PG/批任务/日志/告警/历史 + 迁移后台运行日志页），主后端不可用时仍可查看现场。

**Architecture:** 新增独立 `monitor/` Python 进程：采样线程按周期调用 `psutil`/HTTP/PG/日志采集器，生成内存最新快照，按周期写入独立 SQLite，告警引擎产生/恢复告警；标准库 `ThreadingHTTPServer` 提供 token 鉴权 JSON API、日志跟尾 API 和单页静态前端（无构建/CDN）。主管理端只移除「运行日志」页面入口，主后端保留 `/ai/logs/*` 兼容 MCP；另新增只读 `/metrics/runtime` 计数端点供监控可选读取。

**Tech Stack:** Python 3.12（stdlib + `psutil`、`psycopg2-binary`、`requests`、`python-dotenv`）、SQLite、原生 HTML/CSS/JS + SVG、pytest、Playwright。

**Spec:** `docs/superpowers/specs/2026-12-21-system-monitor-dashboard-design.md`

## Global Constraints

- `monitor/` 不得 `import app`、`db` 或任何主后端业务模块；只能读取 `server/.env` 与日志文件、发 HTTP 探测、独立只读连接 PostgreSQL。
- 源码/文档/测试/示例不得写入可用凭据字面量；`MONITOR_TOKEN` 只来自环境变量/密钥注入；API/日志/报错不得回显 token、DB 密码、完整环境变量。
- 非回环监听必须配置长度 ≥16 字节且非占位值的 `MONITOR_TOKEN`，否则启动失败；除静态资源与 `/api/healthz` 外所有 `/api/*` 必须校验 token（`secrets.compare_digest`）。
- 监控静态页不使用 npm 构建、不使用 CDN/外链资源，仅原生 HTML/CSS/JS；默认监听 `127.0.0.1:8090`。
- 监控进程不随 `proxy.py` 启停，由独立命令 `python monitor/server.py`（或 `python -m monitor.server`）启动。
- PostgreSQL 查询全部只读参数化，设置 `connect_timeout=3` 与 `statement_timeout=2000ms`，不得修改业务数据。
- 日志查看白名单固定为 `chat, serve, proxy-backend, proxy-mcp, proxy-se, proxy-openapi`；不接受用户提供的路径，非法 file/offset/limit 返回 400。
- 每个任务遵循 TDD：先写失败测试 → 确认失败 → 最小实现 → 确认通过 → 提交；保持提交粒度按任务。
- 工作目录使用已隔离的 worktree `E:\wsl\check\check-manage-monitor`（分支 `feat/system-monitor`），不要改动主工作区并行会话的文件。

---

### Task 1: Monitor 配置加载与项目骨架

**Files:**
- Create: `monitor/__init__.py`
- Create: `monitor/config.py`
- Create: `monitor/.env.example`
- Create: `monitor/requirements.txt`
- Create: `monitor/tests/__init__.py`
- Create: `monitor/tests/test_config.py`
- Modify: `.gitignore`（追加 `monitor/data/` 与 `monitor/*.log`）

**Interfaces:**
- Produces:
  - `monitor.config.Thresholds`（frozen dataclass：`cpu_pct, cpu_sustain_sec, mem_available_warn_pct, mem_available_crit_pct, disk_free_warn_pct, disk_free_crit_pct, db_conn_warn_pct, lease_heartbeat_warn_sec, batch_failed_warn, log_error_warn_count, log_error_window_sec, warmup_samples, cooldown_sec, backend_threads_warn`）
  - `monitor.config.StackConfig`（frozen dataclass：`proxy_port, backend_url, backend_host, backend_port, flask_port, openapi_split, openapi_port, mcp_health_url, opencode_base_url, db_host, db_port, db_name, db_user, db_password, chat_log_path, log_files: dict[str, str], log_labels: dict[str, str], workspace_root, se_ws_port, backend_threads`）
  - `monitor.config.MonitorConfig`（`host, port, token, db_path, deploy_root, stack_env_file, sample_interval, persist_interval, db_interval, retention_days, http_timeout, alert_enabled, thresholds, stack`）
  - `monitor.config.load_config(env: dict | None = None, monitor_dir: Path | None = None) -> MonitorConfig`
  - `monitor.config.LOG_FILE_ORDER = ('chat','serve','proxy-backend','proxy-mcp','proxy-se','proxy-openapi')`

- [ ] **Step 1: Write failing config tests**

Create `monitor/tests/test_config.py`:

```python
from pathlib import Path
from monitor.config import LOG_FILE_ORDER, load_config


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding='utf-8')
    return path


def test_load_defaults_and_log_paths(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    _write(server / '.env', 'PROXY_PORT=18080\nBACKEND_URL=http://127.0.0.1:13001\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'T' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.host == '127.0.0.1'
    assert cfg.port == 8090
    assert cfg.sample_interval == 3.0
    assert cfg.persist_interval == 15.0
    assert cfg.db_interval == 10.0
    assert cfg.retention_days == 7.0
    assert cfg.stack.proxy_port == 18080
    assert cfg.stack.backend_port == 13001
    assert cfg.stack.log_files['chat'] == str(server / 'ai-chat.log')
    assert tuple(cfg.stack.log_files) == LOG_FILE_ORDER
    assert cfg.stack.log_labels['serve'] == 'oc-serve.log'


def test_monitor_env_overrides_stack_and_chat_log(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    server = root / 'server'
    custom = tmp_path / 'custom-chat.log'
    _write(server / '.env', 'AI_CHAT_LOG_FILE=' + str(custom) + '\nPROXY_PORT=18080\n')
    _write(mon / '.env', 'MONITOR_PORT=18091\nPROXY_PORT=19090\nALERT_CPU_PCT=70\n')
    # 模拟环境变量优先级高于 monitor/.env（与 config.py load_dotenv(override=False) 同口径）
    cfg = load_config(env={'MONITOR_TOKEN': 'X' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.port == 18091
    assert cfg.stack.proxy_port == 19090
    assert cfg.thresholds.cpu_pct == 70.0
    assert cfg.stack.chat_log_path == str(custom)
    assert cfg.stack.log_files['chat'] == str(custom)


def test_missing_or_weak_token_rejected(tmp_path):
    import pytest
    root = tmp_path / 'repo'
    for token in (None, '', 'short', 'change-me-change-me'):
        env = {'MONITOR_DEPLOY_ROOT': str(root)}
        if token is not None:
            env['MONITOR_TOKEN'] = token
        with pytest.raises(ValueError, match='MONITOR_TOKEN'):
            load_config(env=env, monitor_dir=root / 'monitor')


def test_outbox_alert_threshold_defaults_and_overrides(tmp_path):
    root = tmp_path / 'repo'
    mon = root / 'monitor'
    _write(mon / '.env', 'ALERT_DISK_FREE_CRIT_PCT=8\nALERT_BATCH_FAILED_WARN=2\n')
    cfg = load_config(env={'MONITOR_TOKEN': 'Y' * 32, 'MONITOR_DEPLOY_ROOT': str(root)},
                      monitor_dir=mon)
    assert cfg.thresholds.disk_free_crit_pct == 8.0
    assert cfg.thresholds.batch_failed_warn == 2.0
    assert cfg.thresholds.backend_threads_warn == 128.0
```

- [ ] **Step 2: Run config tests to verify failure**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_config.py -q`
Expected: FAIL with `ModuleNotFoundError` / `ImportError: cannot import name 'load_config'`.

- [ ] **Step 3: Implement config and support files**

Create `monitor/__init__.py`:

```python
"""独立系统监控程序（不依赖主后端运行）。"""
```

Create `monitor/requirements.txt`:

```text
psutil>=5.9
psycopg2-binary>=2.9
requests>=2.31
python-dotenv>=1.0
```

Create `monitor/.env.example`（占位值不是可用凭据，部署时从密钥系统注入真实值）：

```dotenv
# 独立系统监控（python monitor/server.py）
MONITOR_HOST=127.0.0.1
MONITOR_PORT=8090
# 内网访问时设 0.0.0.0 并必须配置长度 >=16 的随机令牌（从密钥服务注入）
MONITOR_TOKEN=
MONITOR_DB_PATH=./data/monitor.db
# 默认取 monitor/ 上一级作为部署根；可用绝对路径覆盖
# MONITOR_DEPLOY_ROOT=
# MONITOR_STACK_ENV_FILE=../server/.env
MONITOR_SAMPLE_INTERVAL_SEC=3
MONITOR_PERSIST_INTERVAL_SEC=15
MONITOR_DB_SAMPLE_INTERVAL_SEC=10
MONITOR_RETENTION_DAYS=7
MONITOR_HTTP_TIMEOUT_SEC=2
ALERT_ENABLED=1
ALERT_CPU_PCT=85
ALERT_CPU_SUSTAIN_SEC=15
ALERT_MEM_AVAILABLE_WARN_PCT=20
ALERT_MEM_AVAILABLE_CRIT_PCT=10
ALERT_DISK_FREE_WARN_PCT=20
ALERT_DISK_FREE_CRIT_PCT=10
ALERT_DB_CONN_WARN_PCT=80
ALERT_LEASE_HEARTBEAT_WARN_SEC=60
ALERT_BATCH_FAILED_WARN=5
ALERT_LOG_ERROR_WARN_COUNT=5
ALERT_LOG_ERROR_WINDOW_SEC=300
ALERT_WARMUP_SAMPLES=3
ALERT_COOLDOWN_SEC=60
# ALERT_BACKEND_THREADS_WARN=128
```

Create `monitor/config.py`：

```python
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
    if key in monitor_env and monitor_env[key] != '':
        return str(monitor_env[key])
    if key in os_env and str(os_env[key]) != '':
        return str(os_env[key])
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
    if len(token.encode('utf-8')) < 16 or token.strip().lower() in _PLACEHOLDER_TOKENS:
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
```

Modify `.gitignore` 末尾追加：

```gitignore
# 独立监控运行时数据（monitor/）
monitor/data/
monitor/*.log
```

- [ ] **Step 4: Run config tests to verify pass**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_config.py -q`
Expected: PASS (5 passed).

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/__init__.py monitor/config.py monitor/.env.example monitor/requirements.txt monitor/tests/__init__.py monitor/tests/test_config.py .gitignore
git commit -m "feat(monitor): 配置加载与独立程序骨架"
```

---

### Task 2: 独立日志跟尾模块（复用旧契约）

**Files:**
- Create: `monitor/log_tail.py`（复制 `server/utils/log_tail.py` 纯函数实现）
- Create: `monitor/tests/test_log_tail.py`

**Interfaces:**
- Consumes: 无。
- Produces: `monitor.log_tail.read_tail(path: str, offset: int = -1, limit: int = 300) -> dict`；常量 `DEFAULT_LIMIT=300`、`MAX_LIMIT=500`、`TAIL_WINDOW_BYTES=256*1024`、`MAX_READ_BYTES=256*1024`、`MAX_LINE_CHARS=4000`；响应键固定 `{offset,size,rotated,truncated,missing,lines}`。

- [ ] **Step 1: 写失败测试**

Create `monitor/tests/test_log_tail.py`:

```python
from monitor.log_tail import read_tail


def _write(path, data: bytes) -> None:
    path.write_bytes(data)


def test_initial_tail_window_and_offset(tmp_path):
    p = tmp_path / 'a.log'
    _write(p, b'line1\nline2\nline3\n')
    r = read_tail(str(p), offset=-1, limit=2)
    assert r == {'offset': len(b'line1\nline2\nline3\n'), 'size': 18,
                 'rotated': False, 'truncated': False, 'missing': False,
                 'lines': ['line2', 'line3']}


def test_incremental_read_keeps_partial_line_for_next_poll(tmp_path):
    p = tmp_path / 'a.log'
    _write(p, b'one\n')
    r1 = read_tail(str(p), offset=-1, limit=10)
    assert r1['lines'] == ['one']
    with p.open('ab') as f:
        f.write(b'two\npart')
    r2 = read_tail(str(p), offset=r1['offset'], limit=10)
    assert r2['lines'] == ['two']
    assert r2['offset'] == len(b'one\ntwo\n')
    r3 = read_tail(str(p), offset=r2['offset'], limit=10)
    assert r3['lines'] == []
    with p.open('ab') as f:
        f.write(b'ial\n')
    r4 = read_tail(str(p), offset=r2['offset'], limit=10)
    assert r4['lines'] == ['partial']


def test_rotation_detected_when_offset_exceeds_size(tmp_path):
    p = tmp_path / 'a.log'
    _write(p, b'first line\nsecond line\n')
    r = read_tail(str(p), offset=100, limit=10)
    assert r['rotated'] is True
    assert r['lines'] == ['first line', 'second line']


def test_truncated_and_missing(tmp_path):
    p = tmp_path / 'a.log'
    _write(p, b'a\n' * 10)
    r = read_tail(str(p), offset=0, limit=3)
    assert r['lines'] == ['a', 'a', 'a'] and r['truncated'] is True
    missing = read_tail(str(tmp_path / 'none.log'), offset=-1)
    assert missing['missing'] is True and missing['lines'] == []


def test_long_line_truncated_and_skip_marker(tmp_path):
    p = tmp_path / 'a.log'
    p.write_bytes(b'x' * 4500 + b'\n')
    r = read_tail(str(p), offset=-1, limit=10)
    assert r['lines'][0].endswith(' …[已截断]')
    assert len(r['lines'][0]) == 4000 + len(' …[已截断]')
    p2 = tmp_path / 'b.log'
    p2.write_bytes(b'y' * (256 * 1024))
    r2 = read_tail(str(p2), offset=0, limit=10)
    assert r2['lines'] == ['…[超长行已跳过 262144 字节]']
    assert r2['truncated'] is True
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_log_tail.py -q`
Expected: FAIL `ModuleNotFoundError: No module named 'monitor.log_tail'`.

- [ ] **Step 3: 实现（与旧模块保持逐行一致语义）**

执行复制并检查：

```bash
cd /e/wsl/check/check-manage-monitor
cp server/utils/log_tail.py monitor/log_tail.py
```

`monitor/log_tail.py` 必须保留原文件所有常量与 `read_tail` 实现（纯标准库、无 Flask 依赖），并新增模块头注释说明“监控独立进程内的契约复制，修改需与 server/utils/log_tail.py 同步并由两侧测试锁定”。

- [ ] **Step 4: 运行测试**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_log_tail.py -q`
Expected: PASS (5 passed).

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/log_tail.py monitor/tests/test_log_tail.py
git commit -m "feat(monitor): 独立日志跟尾读取契约"
```

---

### Task 3: SQLite 历史存储与降采样

**Files:**
- Create: `monitor/store.py`
- Create: `monitor/tests/test_store.py`

**Interfaces:**
- Produces:
  - `class MonitorStore(db_path: str | Path)`：
    - `record_samples(ts_ms: int, values: dict[str, float]) -> None`
    - `record_alert_event(ts_ms: int, alert_key: str, severity: str, event: str, message: str, value: float | None = None, meta: dict | None = None) -> None`
    - `recent_alert_events(limit: int = 100) -> list[dict]`
    - `history(metrics: list[str], range_key: str, now_ms: int | None = None) -> dict`
    - `prune(retention_days: float, now_ms: int | None = None) -> tuple[int, int]`
  - 常量 `RANGES = {'15m': (900_000, 15_000), '1h': (3_600_000, 15_000), '6h': (21_600_000, 60_000), '24h': (86_400_000, 300_000), '7d': (604_800_000, 900_000)}`（窗口毫秒, 聚合桶毫秒）。

- [ ] **Step 1: 写失败测试**

Create `monitor/tests/test_store.py`:

```python
from monitor.store import MonitorStore, RANGES


def test_record_history_downsample_and_prune(tmp_path):
    s = MonitorStore(tmp_path / 'm.db')
    base = 1_700_000_000_000
    s.record_samples(base, {'host.cpu_pct': 10.0, 'batch.running': 1.0})
    s.record_samples(base + 15_000, {'host.cpu_pct': 30.0, 'batch.running': 2.0})
    s.record_samples(base + 30_000, {'host.cpu_pct': 50.0, 'batch.running': 3.0})
    h = s.history(['host.cpu_pct'], '15m', now_ms=base + 60_000)
    series = h['series']['host.cpu_pct']
    assert set(h) == {'range', 'stepSec', 'series'}
    assert h['range'] == '15m' and h['stepSec'] == 15
    assert len(series) == 3
    assert series[0]['avg'] == 10.0 and series[1]['avg'] == 30.0
    assert series[0]['ts'] == (base // 15_000) * 15_000
    assert RANGES['7d'][1] == 900_000
    counts = s.prune(7.0, now_ms=base + 8 * 86_400_000)
    assert counts == (3, 0)


def test_alert_events_persist_and_order(tmp_path):
    s = MonitorStore(tmp_path / 'm.db')
    s.record_alert_event(2000, 'cpu.high', 'warning', 'fired', 'CPU high', 91.0)
    s.record_alert_event(1000, 'proc.backend', 'critical', 'resolved', 'backend ok')
    rows = s.recent_alert_events(10)
    assert [r['alert_key'] for r in rows] == ['cpu.high', 'proc.backend']
    assert rows[0]['event'] == 'fired' and rows[0]['value'] == 91.0
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_store.py -q`
Expected: FAIL `ModuleNotFoundError: No module named 'monitor.store'`.

- [ ] **Step 3: 实现 `monitor/store.py`**

```python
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
"""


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

    def prune(self, retention_days: float, now_ms: int | None = None) -> tuple[int, int]:
        now_ms = int(now_ms if now_ms is not None else time.time() * 1000)
        cutoff = now_ms - int(retention_days * 86_400_000)
        with self._connect() as conn:
            c1 = conn.execute('DELETE FROM metric_samples WHERE ts_ms < ?', (cutoff,)).rowcount
            c2 = conn.execute('DELETE FROM alert_events WHERE ts_ms < ?', (cutoff,)).rowcount
        return c1, c2
```

- [ ] **Step 4: 运行测试**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_store.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/store.py monitor/tests/test_store.py
git commit -m "feat(monitor): SQLite 历史存储与降采样"
```

---

### Task 4: 告警引擎（去抖/冷却/自动恢复）

**Files:**
- Create: `monitor/alerts.py`
- Create: `monitor/tests/test_alerts.py`

**Interfaces:**
- Consumes: `MonitorConfig.thresholds`, `MonitorStore.record_alert_event`（可选）。
- Produces:
  - `class AlertEngine(thresholds, store=None, enabled=True)`
  - `evaluate(snapshot: dict, now: float) -> list[dict]`（返回本次新产生的事件，每项 `{ts_ms,alert_key,severity,event,message,value}`）
  - `active_alerts() -> list[dict]`（`{key,severity,message,value,first_ts,last_seen}`）
  - `overall_status() -> str`（`ok|warning|critical`）
  - `reset() -> None`

- [ ] **Step 1: 写失败测试**

Create `monitor/tests/test_alerts.py`:

```python
from monitor.alerts import AlertEngine
from monitor.config import Thresholds


def _snap(**over):
    base = {
        'host': {'cpu_pct': 5.0, 'mem_available_pct': 80.0,
                 'disks': [{'device': 'C', 'free_pct': 50.0, 'is_deploy_disk': True}]},
        'processes': {'roles': {
            'proxy': {'status': 'running'}, 'backend': {'status': 'running'},
            'opencode': {'status': 'running'}}},
        'services': {'items': {
            'proxy': {'status': 'ok'}, 'backend': {'status': 'ok'},
            'opencode': {'status': 'ok'}}},
        'database': {'ok': True, 'connections': 5, 'max_connections': 100,
                     'lock_waiting': 0, 'idle_in_transaction': 0, 'max_xact_sec': 0.0},
        'batch': {'failed_1h': 0, 'outbox_pending': 0, 'outbox_failed': 0,
                  'lease_age_sec': 5},
        'runtime': {'threads_total': 40, 'sse_active': 1, 'sse_max': 48},
        'logs': {'summary': [], 'recent_errors': []},
    }
    for k, v in over.items():
        base[k] = v
    return base


def test_critical_service_down_fires_immediately_and_recovers():
    events = []
    eng = AlertEngine(Thresholds(warmup_samples=2, cooldown_sec=60),
                      store=None)
    s = _snap()
    s['processes']['roles']['backend'] = {'status': 'missing'}
    e1 = eng.evaluate(s, 1000.0)
    assert any(e['alert_key'] == 'proc.backend' and e['event'] == 'fired' for e in e1)
    assert eng.overall_status() == 'critical'
    e2 = eng.evaluate(_snap(), 1001.0)
    assert e2 == []
    e3 = eng.evaluate(_snap(), 1002.0)
    assert any(e['alert_key'] == 'proc.backend' and e['event'] == 'resolved' for e in e3)
    assert eng.overall_status() == 'ok'


def test_cpu_sustained_debounce_and_cooldown():
    eng = AlertEngine(Thresholds(cpu_pct=85, cpu_sustain_sec=15, warmup_samples=2,
                                 cooldown_sec=60))
    hot = _snap(host={'cpu_pct': 95.0, 'mem_available_pct': 80.0,
                      'disks': [{'device': 'C', 'free_pct': 50.0, 'is_deploy_disk': True}]})
    assert eng.evaluate(hot, 1000.0) == []
    fired = eng.evaluate(hot, 1001.0)
    assert any(e['alert_key'] == 'cpu.high' and e['event'] == 'fired' for e in fired)
    # 恢复需连续 warmup 次
    assert eng.evaluate(_snap(), 1002.0) == []
    resolved = eng.evaluate(_snap(), 1003.0)
    assert any(e['alert_key'] == 'cpu.high' and e['event'] == 'resolved' for e in resolved)
    # 冷却期内再次触发不重复写 fired
    eng.evaluate(hot, 1010.0)
    assert eng.evaluate(hot, 1011.0) == []
    assert eng.overall_status() == 'warning'


def test_disk_memory_db_batch_path_conditions():
    eng = AlertEngine(Thresholds(warmup_samples=1))
    s = _snap(
        host={'cpu_pct': 5.0, 'mem_available_pct': 5.0,
              'disks': [{'device': 'C', 'free_pct': 5.0, 'is_deploy_disk': True}]},
        database={'ok': True, 'connections': 95, 'max_connections': 100,
                  'lock_waiting': 2, 'idle_in_transaction': 6, 'max_xact_sec': 35.0},
        batch={'failed_1h': 9, 'outbox_pending': 3, 'outbox_failed': 1,
               'lease_age_sec': 120},
        logs={'summary': [{'error_count': 8}], 'recent_errors': []},
    )
    keys = {e['alert_key'] for e in eng.evaluate(s, 1000.0) if e['event'] == 'fired'}
    assert {'mem.crit', 'disk.free.crit.C', 'db.conn.high', 'db.lock_wait',
            'batch.failed', 'batch.outbox', 'batch.lease', 'log.errors'} <= keys
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_alerts.py -q`
Expected: FAIL `ModuleNotFoundError`.

- [ ] **Step 3: 实现 `monitor/alerts.py`**

```python
"""阈值告警引擎：持续去抖、临界立即触发、冷却、自动恢复。"""
from __future__ import annotations

import time

from monitor.config import Thresholds


class AlertEngine:
    def __init__(self, thresholds: Thresholds, store=None, enabled: bool = True):
        self.t = thresholds
        self.store = store
        self.enabled = enabled
        self._states: dict[str, dict] = {}

    def reset(self) -> None:
        self._states.clear()

    def _emit(self, now_ms: int, key: str, severity: str, event: str,
              message: str, value) -> dict | None:
        evt = {'ts_ms': now_ms, 'alert_key': key, 'severity': severity,
               'event': event, 'message': message, 'value': value}
        if self.store is not None:
            self.store.record_alert_event(now_ms, key, severity, event, message, value)
        return evt

    def evaluate(self, snapshot: dict, now: float) -> list[dict]:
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
                'since': None, 'first_ts': None, 'last_fired': None,
                'severity': severity, 'message': message, 'value': value,
            })
            st['severity'] = severity
            st['message'] = message
            st['value'] = value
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
        return [c for c in out if c is not None]

    def active_alerts(self) -> list[dict]:
        out = []
        for key, st in self._states.items():
            if not st['active']:
                continue
            out.append({'key': key, 'severity': st['severity'],
                        'message': st['message'], 'value': st.get('value'),
                        'first_ts': st.get('first_ts'), 'last_seen': st.get('first_ts')})
        return sorted(out, key=lambda x: (x['severity'] != 'critical', x['key']))

    def overall_status(self) -> str:
        sev = {a['severity'] for a in self.active_alerts()}
        if 'critical' in sev:
            return 'critical'
        if 'warning' in sev:
            return 'warning'
        return 'ok'
```

- [ ] **Step 4: 运行测试**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_alerts.py -q`
Expected: PASS (3 passed). 若 `cpu.high` 冷却测试失败，检查 `evaluate` 中 `sustained` 首次触发条件：持续类应由 `true_streak >= warmup_samples` 触发（与测试断言一致），`cpu_sustain_sec` 仅作为额外提前触发条件。

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/alerts.py monitor/tests/test_alerts.py
git commit -m "feat(monitor): 阈值告警引擎"
```

---

### Task 5: 主机与关键进程采集器

**Files:**
- Create: `monitor/collectors/__init__.py`
- Create: `monitor/collectors/host.py`
- Create: `monitor/collectors/processes.py`
- Create: `monitor/tests/test_collectors_host_process.py`

**Interfaces:**
- Produces:
  - `collectors.host.HostCollector(deploy_root: str).collect() -> dict`
    - 字段：`cpu_pct, cpu_count, load1, mem_total_mb, mem_available_mb, mem_available_pct, swap_pct, disks:[{device,mount,total_gb,free_gb,free_pct,is_deploy_disk}], net_sent_bps, net_recv_bps, uptime_sec, last_error`
  - `collectors.processes.ProcessCollector().collect() -> dict`
    - 字段：`roles: {role: {label,status,pids,count,cpu_pct,rss_mb,threads,handles,uptime_sec}}, last_error`
    - 角色：`proxy, backend, openapi, mcp, opencode, suggest-editor, postgres`
  - `collectors.processes.classify_role(name: str, cmdline: list[str]) -> str | None`

- [ ] **Step 1: 写失败测试**

Create `monitor/tests/test_collectors_host_process.py`:

```python
import types
from pathlib import Path

from monitor.collectors.host import HostCollector
from monitor.collectors.processes import ProcessCollector, classify_role


def test_classify_roles():
    assert classify_role('python.exe', ['python', 'server/proxy.py']) == 'proxy'
    assert classify_role('python.exe', ['python', '-c', 'import app; from waitress import serve']) == 'backend'
    assert classify_role('python.exe', ['python', 'server/openapi_app.py']) == 'openapi'
    assert classify_role('node.exe', ['node', 'mcp-server/main.py']) == 'mcp'
    assert classify_role('opencode.exe', ['opencode.exe', 'serve']) == 'opencode'
    assert classify_role('node.exe', ['node', 'suggest-editor-server/server.js']) == 'suggest-editor'
    assert classify_role('postgres.exe', ['postgres', '-D', 'data']) == 'postgres'
    assert classify_role('python.exe', ['python', 'monitor/server.py']) is None


def test_host_collector_shape(monkeypatch, tmp_path):
    import monitor.collectors.host as hm
    disk = tmp_path / 'data'
    disk.mkdir()
    monkeypatch.setattr(hm.psutil, 'cpu_percent', lambda interval=None: 12.5)
    monkeypatch.setattr(hm.psutil, 'cpu_count', lambda logical=True: 8)
    monkeypatch.setattr(hm.psutil, 'getloadavg', lambda: (0.1, 0.2, 0.3))
    monkeypatch.setattr(hm.psutil, 'virtual_memory', lambda: types.SimpleNamespace(
        total=16 * 1024**3, available=8 * 1024**3, percent=50.0))
    monkeypatch.setattr(hm.psutil, 'swap_memory', lambda: types.SimpleNamespace(percent=1.0))
    monkeypatch.setattr(hm.psutil, 'disk_partitions', lambda all=False: [
        types.SimpleNamespace(device='C:\\', mountpoint='C:\\')])
    monkeypatch.setattr(hm.psutil, 'disk_usage', lambda m: types.SimpleNamespace(
        total=100 * 1024**3, free=25 * 1024**3, used=75 * 1024**3, percent=75.0))
    monkeypatch.setattr(hm.psutil, 'net_io_counters', lambda: types.SimpleNamespace(
        bytes_sent=1000, bytes_recv=2000))
    monkeypatch.setattr(hm.psutil, 'boot_time', lambda: 0.0)
    h = HostCollector(str(tmp_path))
    out = h.collect(now=100.0)
    assert out['cpu_pct'] == 12.5 and out['cpu_count'] == 8
    assert out['mem_available_pct'] == 50.0
    assert out['disks'][0]['free_pct'] == 25.0
    assert out['disks'][0]['is_deploy_disk'] in (True, False)


def test_process_collector_groups_fake_processes(monkeypatch):
    import monitor.collectors.processes as pm

    class FakeProc:
        def __init__(self, pid, name, cmdline, threads=2, rss=1024):
            self.info = {'pid': pid, 'name': name, 'cmdline': cmdline,
                         'create_time': 100.0, 'num_threads': threads,
                         'num_handles': 10,
                         'memory_info': types.SimpleNamespace(rss=rss),
                         'cpu_times': types.SimpleNamespace(user=1.0, system=0.5)}

    procs = [FakeProc(1, 'python.exe', ['python', 'server/proxy.py'], 3, 100),
             FakeProc(2, 'python.exe', ['python', '-c', 'import app; from waitress import serve'], 5, 200),
             FakeProc(3, 'opencode.exe', ['opencode.exe', 'serve'], 7, 300)]
    monkeypatch.setattr(pm.psutil, 'process_iter', lambda attrs=None: iter(procs))
    out = ProcessCollector().collect(now=110.0)
    roles = out['roles']
    assert roles['proxy']['status'] == 'running' and roles['proxy']['pids'] == [1]
    assert roles['backend']['status'] == 'running' and roles['backend']['threads'] == 5
    assert roles['opencode']['status'] == 'running'
    assert roles['mcp']['status'] == 'missing'
    assert roles['postgres']['status'] == 'missing'
    assert out['last_error'] is None
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_collectors_host_process.py -q`
Expected: FAIL `ModuleNotFoundError: monitor.collectors`.

- [ ] **Step 3: 实现采集器**

Create `monitor/collectors/__init__.py`：

```python
"""监控采集器包。"""
```

Create `monitor/collectors/host.py`：

```python
"""主机资源采集（psutil，跨平台）。"""
from __future__ import annotations

import os
import time
import psutil


class HostCollector:
    def __init__(self, deploy_root: str):
        self.deploy_root = os.path.abspath(deploy_root)
        self._prev_net = None
        self._prev_net_ts = None
        try:
            psutil.cpu_percent(interval=None)
        except Exception:
            pass

    def _is_deploy_disk(self, mountpoint: str) -> bool:
        try:
            deploy = os.path.normcase(os.path.abspath(self.deploy_root))
            mnt = os.path.normcase(os.path.abspath(mountpoint))
            return deploy.startswith(mnt.rstrip('\\/') + os.sep) or deploy == mnt
        except Exception:
            return False

    def collect(self, now: float | None = None) -> dict:
        now = time.time() if now is None else now
        out = {'last_error': None}
        try:
            out['cpu_pct'] = float(psutil.cpu_percent(interval=None))
            out['cpu_count'] = int(psutil.cpu_count(logical=True) or 0)
            try:
                out['load1'] = float(psutil.getloadavg()[0])
            except Exception:
                out['load1'] = None
            vm = psutil.virtual_memory()
            out['mem_total_mb'] = round(vm.total / 1024 / 1024, 1)
            out['mem_available_mb'] = round(vm.available / 1024 / 1024, 1)
            out['mem_available_pct'] = round(vm.available / vm.total * 100, 1) if vm.total else 0.0
            try:
                out['swap_pct'] = float(psutil.swap_memory().percent)
            except Exception:
                out['swap_pct'] = None
            disks = []
            for part in psutil.disk_partitions(all=False):
                try:
                    usage = psutil.disk_usage(part.mountpoint)
                except OSError:
                    continue
                device = (os.path.splitdrive(part.mountpoint)[0].rstrip(':\\/')
                          or part.device.rstrip(':\\/') or part.mountpoint)
                disks.append({
                    'device': device or part.mountpoint,
                    'mount': part.mountpoint,
                    'total_gb': round(usage.total / 1024**3, 1),
                    'free_gb': round(usage.free / 1024**3, 1),
                    'free_pct': round(usage.free / usage.total * 100, 1) if usage.total else 0.0,
                    'is_deploy_disk': self._is_deploy_disk(part.mountpoint),
                })
            out['disks'] = disks
            net = psutil.net_io_counters()
            sent = getattr(net, 'bytes_sent', 0)
            recv = getattr(net, 'bytes_recv', 0)
            if self._prev_net is not None and self._prev_net_ts and now > self._prev_net_ts:
                dt = now - self._prev_net_ts
                out['net_sent_bps'] = max(0.0, (sent - self._prev_net) / dt)
                out['net_recv_bps'] = max(0.0, (recv - self._prev_net) / dt)
            else:
                out['net_sent_bps'] = 0.0
                out['net_recv_bps'] = 0.0
            self._prev_net, self._prev_net_ts = net, now
            out['uptime_sec'] = round(max(0.0, now - psutil.boot_time()), 0)
        except Exception as exc:  # noqa: BLE001
            out['last_error'] = f'{type(exc).__name__}: {exc}'[:300]
        return out
```

Create `monitor/collectors/processes.py`：

```python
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
        try:
            for proc in psutil.process_iter([
                    'pid', 'name', 'cmdline', 'create_time', 'num_threads',
                    'num_handles', 'memory_info', 'cpu_times']):
                info = getattr(proc, 'info', {}) or {}
                role = classify_role(info.get('name') or '', info.get('cmdline') or [])
                if not role:
                    continue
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
```

- [ ] **Step 4: 运行测试**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_collectors_host_process.py -q`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/collectors/__init__.py monitor/collectors/host.py monitor/collectors/processes.py monitor/tests/test_collectors_host_process.py
git commit -m "feat(monitor): 主机与关键进程采集"
```

---

### Task 6: 服务健康探针与 PostgreSQL/批任务采集

**Files:**
- Create: `monitor/collectors/services.py`
- Create: `monitor/collectors/database.py`
- Create: `monitor/tests/test_collectors_services_db.py`

**Interfaces:**
- Consumes: `MonitorConfig.stack`（`proxy_port, backend_url, backend_host, backend_port, openapi_split, openapi_port, mcp_health_url, opencode_base_url, db_*`）。
- Produces:
  - `collectors.services.ServiceCollector(stack, timeout: float, http_get=None, port_check=None).collect() -> dict`
    - `{services: {items: {key: {label,status,latency_ms,http_status,detail}}}, last_error}`
  - `collectors.database.DatabaseCollector(stack, timeout: float = 3).collect() -> dict`
    - `{database: {...}, batch: {...}, tables: [...], last_error}`

- [ ] **Step 1: 写失败测试**

Create `monitor/tests/test_collectors_services_db.py`:

```python
import types
from monitor.config import StackConfig
from monitor.collectors.services import ServiceCollector
from monitor.collectors.database import DatabaseCollector


def _stack(**over):
    base = dict(
        proxy_port=18080, backend_url='http://127.0.0.1:13001',
        backend_host='127.0.0.1', backend_port=13001, flask_port=13002,
        openapi_split=False, openapi_port=13004,
        mcp_health_url='http://127.0.0.1:13003/health',
        opencode_base_url='http://127.0.0.1:14096',
        db_host='127.0.0.1', db_port=15432, db_name='demo',
        db_user='u', db_password='p', chat_log_path='',
        log_files={}, log_labels={}, workspace_root='', se_ws_port=13580,
        backend_threads=64)
    base.update(over)
    return StackConfig(**base)


class _Resp:
    def __init__(self, status, payload=None, text=''):
        self.status_code = status
        self._payload = payload
        self.text = text
    def json(self):
        return self._payload


def test_service_probes_classify_ok_502_and_opencode_version():
    calls = []

    def fake_get(url, timeout=None, allow_redirects=None, headers=None):
        calls.append(url)
        if url.endswith('/api/ai/chat/sessions/running-states') and ':18080' in url:
            return _Resp(401, text='')
        if url.endswith('/ai/chat/sessions/running-states') and ':13001' in url:
            return _Resp(200, text='')
        if '4096' in url or ':14096' in url:
            return _Resp(200, {'healthy': True, 'version': '1.19.3'})
        if '13003/health' in url:
            return _Resp(200, {'ok': True})
        raise AssertionError(url)

    col = ServiceCollector(_stack(), timeout=2, http_get=fake_get,
                           port_check=lambda host, port, timeout=0.5: True)
    out = col.collect()
    items = out['services']['items']
    assert items['proxy']['status'] == 'ok' and items['proxy']['http_status'] == 401
    assert items['backend']['status'] == 'ok'
    assert items['opencode']['status'] == 'ok' and items['opencode']['detail'] == '1.19.3'
    assert items['openapi']['status'] == 'disabled'

    def fake_502(url, timeout=None, allow_redirects=None, headers=None):
        if ':18080' in url:
            return _Resp(502, text='{"error":"Backend unavailable: refused"}')
        return _Resp(401, text='')

    col2 = ServiceCollector(_stack(), timeout=2, http_get=fake_502,
                            port_check=lambda host, port, timeout=0.5: True)
    items2 = col2.collect()['services']['items']
    assert items2['proxy']['status'] == 'down' and items2['proxy']['http_status'] == 502
    assert '502' in items2['proxy']['detail']


class _FakeCursor:
    def __init__(self):
        self._rows = []
    def execute(self, sql, params=None):
        sql_l = sql.lower()
        if 'show max_connections' in sql_l:
            self._rows = [('100',)]
        elif "wait_event_type = 'lock'" in sql_l:
            self._rows = [(2,)]
        elif 'pg_stat_activity' in sql_l and 'group by state' in sql_l:
            self._rows = [('active', 2, 1.0), ('idle in transaction', 6, 35.0), ('idle', 10, 0.0)]
        elif 'from ai_chat_sessions' in sql_l and "interval '1 hour'" in sql_l:
            self._rows = [(4,)]
        elif 'from ai_chat_sessions' in sql_l:
            self._rows = [('pending', 3), ('running', 2), ('failed', 4), ('needs_review', 1), ('paused', 0)]
        elif 'from ai_execution_attempts' in sql_l:
            self._rows = [(2,)]
        elif 'from ai_delivery_outbox' in sql_l:
            self._rows = [(3, 1)]
        elif 'from ai_batch_worker_leases' in sql_l:
            self._rows = [('batch', 5)]
        elif 'pg_stat_user_tables' in sql_l:
            self._rows = [('dynamic_data', '787 MB', 617, 142, None)]
        else:
            self._rows = [('1',)]
    def fetchone(self):
        return self._rows[0] if self._rows else None
    def fetchall(self):
        return list(self._rows)
    def close(self):
        pass


class _FakeConn:
    def __init__(self):
        self._cur = _FakeCursor()
    def cursor(self):
        return self._cur
    def set_session(self, **kwargs):
        pass
    def close(self):
        pass


def test_database_collector_shapes(monkeypatch):
    import monitor.collectors.database as dm
    conn_box = {'conn': None}

    def fake_connect(**kwargs):
        conn_box['conn'] = _FakeConn()
        return conn_box['conn']

    monkeypatch.setattr(dm.psycopg2, 'connect', fake_connect)
    import time
    monkeypatch.setattr(dm.time, 'perf_counter', lambda: 1.0)
    col = DatabaseCollector(_stack(), timeout=3)
    out = col.collect()
    db = out['database']
    assert db['ok'] is True and db['max_connections'] == 100
    assert db['connections'] >= 18 and db['lock_waiting'] == 2
    assert db['max_xact_sec'] >= 35.0
    assert out['batch']['pending'] == 3 and out['batch']['running'] == 2
    assert out['batch']['failed_1h'] == 4 and out['batch']['outbox_pending'] == 3
    assert out['batch']['lease_age_sec'] == 5
    assert out['tables'][0]['name'] == 'dynamic_data'
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_collectors_services_db.py -q`
Expected: FAIL `ModuleNotFoundError`.

- [ ] **Step 3: 实现 `services.py` 与 `database.py`**

Create `monitor/collectors/services.py`：

```python
"""端口 + HTTP 健康探针（短超时，含 502 识别）。"""
from __future__ import annotations

import socket
import time
import requests


def _default_port_check(host: str, port: int, timeout: float = 0.5) -> bool:
    try:
        with socket.create_connection((host, port), timeout=timeout):
            return True
    except OSError:
        return False


class ServiceCollector:
    def __init__(self, stack, timeout: float = 2.0, http_get=None, port_check=None):
        self.stack = stack
        self.timeout = timeout
        self.http_get = http_get or requests.get
        self.port_check = port_check or _default_port_check

    def _probe_http(self, key, label, url, port, port_host='127.0.0.1',
                    ok_statuses=(200, 401), opener=None):
        t0 = time.perf_counter()
        port_open = bool(self.port_check(port_host, port, 0.5))
        if not port_open:
            return {'label': label, 'status': 'down', 'latency_ms': None,
                    'http_status': None, 'detail': f'端口 {port} 未监听',
                    'port_open': False}
        try:
            resp = self.http_get(url, timeout=self.timeout, allow_redirects=False,
                                  headers={'Accept': 'application/json'})
            latency = round((time.perf_counter() - t0) * 1000, 1)
            status = int(resp.status_code)
            if status in ok_statuses:
                detail = ''
                if opener:
                    detail = opener(resp)
                return {'label': label, 'status': 'ok', 'latency_ms': latency,
                        'http_status': status, 'detail': detail, 'port_open': True}
            body = (getattr(resp, 'text', '') or '')[:200].replace('\n', ' ')
            return {'label': label, 'status': 'down', 'latency_ms': latency,
                    'http_status': status,
                    'detail': f'HTTP {status}: {body}', 'port_open': True}
        except Exception as exc:  # noqa: BLE001
            latency = round((time.perf_counter() - t0) * 1000, 1)
            return {'label': label, 'status': 'down', 'latency_ms': latency,
                    'http_status': None, 'detail': f'{type(exc).__name__}: {exc}'[:200],
                    'port_open': True}

    @staticmethod
    def _opencode_version(resp) -> str:
        try:
            data = resp.json() or {}
            return str(data.get('version') or '') if data.get('healthy', True) else 'unhealthy'
        except Exception:
            return ''

    def collect(self) -> dict:
        try:
            st = self.stack
            items = {}
            items['proxy'] = self._probe_http(
                'proxy', 'Proxy', f'http://127.0.0.1:{st.proxy_port}/api/ai/chat/sessions/running-states',
                st.proxy_port)
            items['backend'] = self._probe_http(
                'backend', '主后端', f'{st.backend_url}/ai/chat/sessions/running-states',
                st.backend_port, port_host=st.backend_host)
            if st.openapi_split:
                items['openapi'] = self._probe_http(
                    'openapi', 'OpenAPI 后端', f'http://127.0.0.1:{st.openapi_port}/healthz',
                    st.openapi_port, ok_statuses=(200, 401, 404))
            else:
                items['openapi'] = {'label': 'OpenAPI 后端', 'status': 'disabled',
                                    'latency_ms': None, 'http_status': None,
                                    'detail': 'OPENAPI_SPLIT=0', 'port_open': False}
            mcp_url = st.mcp_health_url
            from urllib.parse import urlsplit
            parts = urlsplit(mcp_url if '//' in mcp_url else f'http://{mcp_url}')
            items['mcp'] = self._probe_http(
                'mcp', 'MCP 服务', mcp_url, parts.port or 3003,
                port_host=parts.hostname or '127.0.0.1')
            oc = urlsplit(st.opencode_base_url)
            items['opencode'] = self._probe_http(
                'opencode', 'OpenCode', f'{st.opencode_base_url}/global/health',
                oc.port or 4096, port_host=oc.hostname or '127.0.0.1',
                opener=self._opencode_version)
            return {'services': {'items': items}, 'last_error': None}
        except Exception as exc:  # noqa: BLE001
            return {'services': {'items': {}}, 'last_error': f'{type(exc).__name__}: {exc}'[:300]}
```

Create `monitor/collectors/database.py`：

```python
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
            options='-c statement_timeout=2000',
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
```

- [ ] **Step 4: 运行测试**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_collectors_services_db.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/collectors/services.py monitor/collectors/database.py monitor/tests/test_collectors_services_db.py
git commit -m "feat(monitor): 服务探针与数据库采集"
```

---

### Task 7: 主后端 `/metrics/runtime` 计数端点

**Files:**
- Modify: `server/routes/metrics.py`
- Create: `server/tests/test_metrics_runtime.py`

**Interfaces:**
- Produces: `GET /metrics/runtime` JSON `{ts, threads:{total, byPrefix}, sse:{active,max}, opencodeHubs, listeners}`；不新增鉴权（与 `/metrics` 同口径），不返回敏感数据。

- [ ] **Step 1: 写失败测试**

Create `server/tests/test_metrics_runtime.py`：

```python
import sys
import os
import threading
sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def test_metrics_runtime_shape(client, monkeypatch):
    import routes.metrics as m
    import utils.sse_guard as sg
    import utils.opencode_event_hub as hub
    import utils.chat_persist as cp
    monkeypatch.setattr(sg, 'active_sse_count', lambda: 2)
    monkeypatch.setattr(sg, 'max_concurrent_sse', lambda: 48)
    monkeypatch.setattr(hub, 'active_hub_count', lambda: 1)
    monkeypatch.setattr(cp, 'live_listener_sids', lambda: {'s1'})
    resp = client.get('/metrics/runtime')
    assert resp.status_code == 200
    data = resp.get_json()
    assert set(data) == {'ts', 'threads', 'sse', 'opencodeHubs', 'listeners'}
    assert data['sse'] == {'active': 2, 'max': 48}
    assert data['opencodeHubs'] == 1 and data['listeners'] == 1
    assert data['threads']['total'] >= 1
    assert isinstance(data['threads']['byPrefix'], dict)
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor/server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_metrics_runtime.py -q`
Expected: FAIL 404.

- [ ] **Step 3: 修改 `server/routes/metrics.py`**

在文件顶部增加 `import threading`、`import time` 与 `from flask import jsonify`，并追加：

```python
def _thread_prefix(name: str) -> str:
    name = (name or '')
    if name.startswith('ThreadPoolExecutor'):
        return 'ThreadPoolExecutor'
    if name.startswith('waitress'):
        return 'waitress'
    if name.startswith('oc-event-hub'):
        return 'oc-event-hub'
    if name.startswith('sse-bus'):
        return 'sse-bus'
    if name.startswith('lease-hb'):
        return 'lease-hb'
    if name.startswith('batch-worker'):
        return 'batch-worker'
    return name.split('-', 1)[0] or 'other'


@metrics_bp.route('/runtime', methods=['GET'])
def runtime_metrics():
    """只读运行计数（供独立监控 dashboard 可选读取；无业务数据/无凭据）。"""
    from utils import sse_guard, opencode_event_hub, chat_persist
    threads = list(threading.enumerate())
    by_prefix: dict[str, int] = {}
    for t in threads:
        prefix = _thread_prefix(t.name)
        by_prefix[prefix] = by_prefix.get(prefix, 0) + 1
    return jsonify({
        'ts': int(time.time()),
        'threads': {'total': len(threads), 'byPrefix': by_prefix},
        'sse': {'active': int(sse_guard.active_sse_count()),
                'max': int(sse_guard.max_concurrent_sse())},
        'opencodeHubs': int(opencode_event_hub.active_hub_count()),
        'listeners': len(chat_persist.live_listener_sids()),
    })
```

- [ ] **Step 4: 运行测试**

Run: `cd /e/wsl/check/check-manage-monitor/server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_metrics_runtime.py tests/test_ai_logs_routes.py -q`
Expected: PASS (全部通过).

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add server/routes/metrics.py server/tests/test_metrics_runtime.py
git commit -m "feat(metrics): 新增只读运行线程/SSE/Hub 计数端点"
```

---

### Task 8: 日志摘要与可选 runtime 采集器

**Files:**
- Create: `monitor/collectors/logs.py`
- Create: `monitor/collectors/runtime.py`
- Create: `monitor/tests/test_collectors_logs_runtime.py`

**Interfaces:**
- Consumes: `StackConfig.log_files`, `StackConfig.backend_url`.
- Produces:
  - `collectors.logs.LogCollector(log_files: dict[str,str]).collect(now: float | None = None) -> dict`
    - `{summary: [{source, window_sec, error_count}], recent_errors: [{ts_ms, source, line}], last_error}`
  - `collectors.runtime.fetch_runtime(backend_url: str, timeout: float = 2.0, http_get=None) -> dict | None`

- [ ] **Step 1: 写失败测试**

Create `monitor/tests/test_collectors_logs_runtime.py`：

```python
from monitor.collectors.logs import LogCollector
from monitor.collectors.runtime import fetch_runtime


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
    def json(self):
        return self._payload


def test_log_collector_counts_errors_and_handles_read(tmp_path):
    p = tmp_path / 'ai-chat.log'
    p.write_text('INFO ok\nERROR boom\nTraceback (most recent call last):\n', encoding='utf-8')
    col = LogCollector({'chat': str(p)})
    out = col.collect(now=1000.0)
    assert out['last_error'] is None
    assert out['summary'][0]['source'] == 'chat'
    assert out['summary'][0]['error_count'] >= 2
    assert any('Traceback' in e['line'] for e in out['recent_errors'])
    p.open('a', encoding='utf-8').write('ERROR again\n')
    out2 = col.collect(now=1001.0)
    assert out2['summary'][0]['error_count'] >= 3


def test_fetch_runtime_success_and_failure():
    calls = []

    def ok(url, timeout=None, headers=None):
        calls.append(url)
        return _Resp(200, {'threads': {'total': 70, 'byPrefix': {'waitress': 64}},
                           'sse': {'active': 2, 'max': 48},
                           'opencodeHubs': 1, 'listeners': 1})

    out = fetch_runtime('http://127.0.0.1:13001', 2, http_get=ok)
    assert calls == ['http://127.0.0.1:13001/metrics/runtime']
    assert out['threads']['total'] == 70 and out['sse']['active'] == 2

    def down(url, timeout=None, headers=None):
        return _Resp(404, {})
    assert fetch_runtime('http://127.0.0.1:13001', 2, http_get=down) is None

    def boom(url, timeout=None, headers=None):
        raise TimeoutError('timeout')
    assert fetch_runtime('http://127.0.0.1:13001', 2, http_get=boom) is None
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_collectors_logs_runtime.py -q`
Expected: FAIL `ModuleNotFoundError`.

- [ ] **Step 3: 实现两个采集器**

Create `monitor/collectors/logs.py`：

```python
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
                summary.append({'source': source, 'window_sec': 0,
                                'error_count': err_count})
            recent = recent[-_MAX_RECENT:]
        except Exception as exc:  # noqa: BLE001
            last_error = f'{type(exc).__name__}: {exc}'[:300]
        return {'summary': summary, 'recent_errors': recent,
                'last_error': last_error}
```

Create `monitor/collectors/runtime.py`：

```python
"""可选读取主后端 /metrics/runtime（旧后端 404/不可达时返回 None）。"""
from __future__ import annotations

import requests


def fetch_runtime(backend_url: str, timeout: float = 2.0, http_get=None) -> dict | None:
    get = http_get or requests.get
    try:
        resp = get(f'{backend_url.rstrip("/")}/metrics/runtime',
                   timeout=timeout, headers={'Accept': 'application/json'})
        if getattr(resp, 'status_code', 0) != 200:
            return None
        data = resp.json()
        if not isinstance(data, dict) or 'threads' not in data:
            return None
        return data
    except Exception:  # noqa: BLE001
        return None
```

- [ ] **Step 4: 运行测试**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_collectors_logs_runtime.py -q`
Expected: PASS (2 passed).

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/collectors/logs.py monitor/collectors/runtime.py monitor/tests/test_collectors_logs_runtime.py
git commit -m "feat(monitor): 日志错误摘要与可选运行指标采集"
```

---

### Task 9: 采样编排服务（MonitorService）

**Files:**
- Create: `monitor/service.py`
- Create: `monitor/tests/test_service.py`

**Interfaces:**
- Consumes: 所有 collector 的 `.collect()`、`MonitorStore`、`AlertEngine`、`HostCollector`、`ProcessCollector`。
- Produces:
  - `collectors.host`/`processes` 等依赖可注入 `MonitorService(cfg, store, *, host=None, processes=None, services=None, database=None, logs=None, now_fn=time.time)`
  - `sample_once() -> dict`（返回完整 snapshot）
  - `latest_overview() -> dict`（含 `alerts` 与 `status`）
  - `history(metrics, range_key) -> dict`
  - `start() -> None` / `stop() -> None`
  - `scalar_metrics(snapshot) -> dict[str, float]`（独立函数，便于测试历史持久化键）

- [ ] **Step 1: 写失败测试**

Create `monitor/tests/test_service.py`：

```python
from pathlib import Path
from monitor.config import Thresholds, StackConfig, MonitorConfig
from monitor.service import MonitorService, scalar_metrics
from monitor.store import MonitorStore
from monitor.alerts import AlertEngine


class _Host:
    def collect(self, **kw):
        return {'cpu_pct': 20.0, 'mem_available_pct': 70.0, 'disks': [],
                'net_sent_bps': 0.0, 'net_recv_bps': 0.0, 'last_error': None}


class _Procs:
    def collect(self, **kw):
        return {'roles': {'proxy': {'status': 'running'}, 'backend': {'status': 'running'},
                          'opencode': {'status': 'running'}}, 'last_error': None}


class _Svcs:
    def collect(self):
        return {'services': {'items': {'proxy': {'status': 'ok', 'latency_ms': 5.0},
                                       'backend': {'status': 'ok', 'latency_ms': 4.0},
                                       'opencode': {'status': 'ok', 'latency_ms': 3.0}}},
                'last_error': None}


class _Db:
    def collect(self):
        return {'database': {'ok': True, 'connections': 5, 'max_connections': 100,
                             'ping_ms': 2.0, 'lock_waiting': 0,
                             'idle_in_transaction': 0, 'max_xact_sec': 0.0},
                'batch': {'pending': 0, 'running': 1, 'failed_1h': 0,
                          'needs_review': 0, 'attempts_running': 1,
                          'outbox_pending': 0, 'outbox_failed': 0,
                          'lease_age_sec': 3},
                'tables': [], 'last_error': None}


class _Logs:
    def collect(self, **kw):
        return {'summary': [], 'recent_errors': [], 'last_error': None}


def _cfg(tmp_path):
    st = StackConfig(
        proxy_port=18080, backend_url='http://127.0.0.1:13001',
        backend_host='127.0.0.1', backend_port=13001, flask_port=13002,
        openapi_split=False, openapi_port=13004,
        mcp_health_url='http://127.0.0.1:13003/health',
        opencode_base_url='http://127.0.0.1:14096',
        db_host='127.0.0.1', db_port=15432, db_name='demo',
        db_user='u', db_password='p', chat_log_path='',
        log_files={'chat': str(tmp_path / 'a.log')},
        log_labels={'chat': 'ai-chat.log'}, workspace_root='', se_ws_port=13580,
        backend_threads=64)
    return MonitorConfig(
        host='127.0.0.1', port=8090, token='T' * 32,
        db_path=tmp_path / 'monitor.db', deploy_root=tmp_path,
        stack_env_file=tmp_path / 'server' / '.env',
        sample_interval=3, persist_interval=15, db_interval=10,
        retention_days=7, http_timeout=2, alert_enabled=True,
        thresholds=Thresholds(), stack=st)


def test_scalar_metrics_and_sample_once(tmp_path, monkeypatch):
    cfg = _cfg(tmp_path)
    store = MonitorStore(cfg.db_path)
    svc = MonitorService(cfg, store, host=_Host(), processes=_Procs(),
                         services=_Svcs(), database=_Db(), logs=_Logs(),
                         now_fn=lambda: 1000.0)
    monkeypatch.setattr('monitor.collectors.runtime.requests.get',
                        lambda *a, **k: (_ for _ in ()).throw(OSError('down')))
    snap = svc.sample_once()
    assert snap['status'] == 'ok'
    assert snap['host']['cpu_pct'] == 20.0
    assert snap['services']['items']['proxy']['latency_ms'] == 5.0
    assert snap['batch']['running'] == 1
    assert snap['runtime'] is None
    ov = svc.latest_overview()
    assert ov['status'] == 'ok' and ov['alerts'] == []
    assert scalar_metrics(snap)['host.cpu_pct'] == 20.0
    assert scalar_metrics(snap)['batch.running'] == 1.0
    # 持久化与历史
    svc.flush_samples(force=True)
    h = svc.history(['host.cpu_pct'], '15m')
    assert h['series']['host.cpu_pct'][0]['avg'] == 20.0
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_service.py -q`
Expected: FAIL `ModuleNotFoundError`.

- [ ] **Step 3: 实现 `monitor/service.py`**

```python
"""采样编排：周期采集 → 告警 → 内存快照 + SQLite 持久化。"""
from __future__ import annotations

import threading
import time
from collections import deque

from monitor.alerts import AlertEngine
from monitor.collectors.database import DatabaseCollector
from monitor.collectors.host import HostCollector
from monitor.collectors.logs import LogCollector
from monitor.collectors.processes import ProcessCollector
from monitor.collectors.runtime import fetch_runtime
from monitor.collectors.services import ServiceCollector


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
    for k in ('pending', 'running', 'failed_1h', 'needs_review',
              'attempts_running', 'outbox_pending', 'outbox_failed', 'lease_age_sec'):
        v = (snapshot.get('batch') or {}).get(k)
        if isinstance(v, (int, float)):
            out[f'batch.{k}'] = float(v)
    rt = snapshot.get('runtime') or {}
    if isinstance((rt.get('threads') or {}).get('total'), (int, float)):
        out['runtime.threads_total'] = float(rt['threads']['total'])
    if isinstance((rt.get('sse') or {}).get('active'), (int, float)):
        out['runtime.sse_active'] = float(rt['sse']['active'])
    if isinstance(rt.get('opencodeHubs'), (int, float)):
        out['runtime.hub_count'] = float(rt['opencodeHubs'])
    for role, item in ((snapshot.get('processes') or {}).get('roles') or {}).items():
        for src, dst in (('threads', 'threads'), ('rss_mb', 'rss_mb'), ('cpu_pct', 'cpu_pct')):
            v = (item or {}).get(src)
            if isinstance(v, (int, float)):
                out[f'proc.{role}.{dst}'] = float(v)
    return out


class MonitorService:
    def __init__(self, cfg, store, *, host=None, processes=None, services=None,
                 database=None, logs=None, now_fn=time.time):
        self.cfg = cfg
        self.store = store
        st = cfg.stack
        self.host = host or HostCollector(str(cfg.deploy_root))
        self.processes = processes or ProcessCollector()
        self.services = services or ServiceCollector(st, cfg.http_timeout)
        self.database = database or DatabaseCollector(st)
        self.logs = logs or LogCollector(st.log_files)
        self.now = now_fn
        self.alerts = AlertEngine(cfg.thresholds, store=store, enabled=cfg.alert_enabled)
        self._lock = threading.Lock()
        self._latest: dict | None = None
        self._ring: deque = deque(maxlen=200)
        self._last_db: dict | None = None
        self._last_db_at = 0.0
        self._last_persist = 0.0
        self._last_prune = 0.0
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._collector_errors: dict[str, str] = {}

    def _collect_database(self, now: float) -> dict:
        if self._last_db is not None and now - self._last_db_at < self.cfg.db_interval:
            return self._last_db
        db = self.database.collect()
        self._last_db, self._last_db_at = db, now
        return db

    def sample_once(self) -> dict:
        now = float(self.now())
        host = self.host.collect()
        processes = self.processes.collect()
        services = self.services.collect()
        db = self._collect_database(now)
        logs = self.logs.collect(now=now)
        runtime = fetch_runtime(self.cfg.stack.backend_url, self.cfg.http_timeout)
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
        }
        # 记录采集器 last_error（供 overview.meta.lastErrors）
        errors = {}
        for name in ('host', 'processes', 'services', 'database', 'logs'):
            err = (snapshot.get(name) or {}).get('last_error')
            if err:
                errors[name] = err
        if db.get('last_error'):
            errors['database'] = db['last_error']
        self._collector_errors = errors
        events = self.alerts.evaluate(snapshot, now)
        snapshot['events'] = events
        snapshot['alerts'] = self.alerts.active_alerts()
        snapshot['status'] = self.alerts.overall_status()
        snapshot['meta'] = {
            'sampleIntervalSec': self.cfg.sample_interval,
            'persistIntervalSec': self.cfg.persist_interval,
            'retentionDays': self.cfg.retention_days,
            'lastErrors': errors,
        }
        with self._lock:
            self._latest = snapshot
            self._ring.append(snapshot)
        self.flush_samples(now=now)
        return snapshot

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

    def latest_overview(self) -> dict:
        with self._lock:
            if self._latest is None:
                return {'ts': int(self.now() * 1000), 'status': 'ok', 'alerts': [],
                        'meta': {'collectorErrors': {}}}
            snap = dict(self._latest)
            snap['alerts'] = self.alerts.active_alerts()
            snap['status'] = self.alerts.overall_status()
        snap.pop('events', None)
        return snap

    def history(self, metrics: list[str], range_key: str) -> dict:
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
            except Exception:
                # 单轮异常不得终止采样线程；下一次继续
                pass
            self._stop.wait(self.cfg.sample_interval)

    def stop(self) -> None:
        self._stop.set()
        if self._thread and self._thread.is_alive():
            self._thread.join(timeout=3)
```

- [ ] **Step 4: 运行测试**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_service.py -q`
Expected: PASS (1 passed). 若 `latest_overview()['alerts'] == []` 失败，检查注入 fake 进程/服务是否全部 `running/ok` 且 DB `ok=True`（无告警条件成立）。

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/service.py monitor/tests/test_service.py
git commit -m "feat(monitor): 采样编排服务与标量指标展平"
```

---

### Task 10: HTTP API、Token 鉴权与日志跟尾端点

**Files:**
- Create: `monitor/server.py`
- Create: `monitor/tests/test_http_api.py`

**Interfaces:**
- Consumes: `MonitorConfig`, `MonitorStore`, `MonitorService`, `monitor.log_tail.read_tail`, `LOG_FILE_ORDER/LOG_FILE_NAMES`。
- Produces:
  - `monitor.server.check_token(header: str | None, x_token: str | None, expected: str) -> bool`
  - `monitor.server.log_files_payload(cfg) -> dict`
  - `monitor.server.create_server(cfg, service) -> ThreadingHTTPServer`（绑定 `cfg.host, cfg.port`；`port=0` 可测试）
  - 路由：`/`, `/app.js`, `/style.css`, `/api/healthz`, `/api/overview`, `/api/history`, `/api/alerts`, `/api/logs/files`, `/api/logs/tail`
  - `main()` 启动入口

- [ ] **Step 1: 写失败测试**

Create `monitor/tests/test_http_api.py`：

```python
import json
import threading
import urllib.error
import urllib.request
from contextlib import contextmanager

from monitor.config import Thresholds, StackConfig, MonitorConfig
from monitor.server import create_server, check_token, log_files_payload
from monitor.store import MonitorStore
from monitor.service import MonitorService


class _FakeService:
    def __init__(self, cfg):
        self.cfg = cfg
        self.store = MonitorStore(cfg.db_path)
        self.store.record_alert_event(1000, 'cpu.high', 'warning', 'fired', 'CPU high', 90)
        self.store.record_samples(1_700_000_000_000, {'host.cpu_pct': 20.0})

    def latest_overview(self):
        return {'ts': 1000, 'status': 'ok', 'host': {'cpu_pct': 20.0}, 'alerts': [],
                'meta': {'sampleIntervalSec': 3}}

    def history(self, metrics, range_key):
        return self.store.history(metrics, range_key, now_ms=1_700_000_060_000)


def _cfg(tmp_path):
    server = tmp_path / 'server'
    server.mkdir(exist_ok=True)
    (server / 'ai-chat.log').write_text('hello\n', encoding='utf-8')
    (server / 'oc-serve.log').write_text('serve\n', encoding='utf-8')
    st = StackConfig(
        proxy_port=18080, backend_url='http://127.0.0.1:13001',
        backend_host='127.0.0.1', backend_port=13001, flask_port=13002,
        openapi_split=False, openapi_port=13004,
        mcp_health_url='http://127.0.0.1:13003/health',
        opencode_base_url='http://127.0.0.1:14096',
        db_host='127.0.0.1', db_port=15432, db_name='demo', db_user='u', db_password='p',
        chat_log_path=str(server / 'ai-chat.log'),
        log_files={'chat': str(server / 'ai-chat.log'),
                   'serve': str(server / 'oc-serve.log'),
                   'proxy-backend': str(server / 'missing.log'),
                   'proxy-mcp': str(server / 'missing.log'),
                   'proxy-se': str(server / 'missing.log'),
                   'proxy-openapi': str(server / 'missing.log')},
        log_labels={'chat': 'ai-chat.log', 'serve': 'oc-serve.log',
                    'proxy-backend': 'proxy-backend.log', 'proxy-mcp': 'proxy-mcp.log',
                    'proxy-se': 'proxy-se.log', 'proxy-openapi': 'proxy-openapi.log'},
        workspace_root='', se_ws_port=13580, backend_threads=64)
    return MonitorConfig(
        host='127.0.0.1', port=0, token='A' * 32, db_path=tmp_path / 'm.db',
        deploy_root=tmp_path, stack_env_file=tmp_path / 'server' / '.env',
        sample_interval=3, persist_interval=15, db_interval=10, retention_days=7,
        http_timeout=2, alert_enabled=True, thresholds=Thresholds(), stack=st)


@contextmanager
def _running(cfg):
    service = _FakeService(cfg)
    server = create_server(cfg, service)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        yield f'http://127.0.0.1:{port}', service
    finally:
        server.shutdown()
        server.server_close()


def _get(url, token=None):
    req = urllib.request.Request(url)
    if token is not None:
        req.add_header('Authorization', f'Bearer {token}')
    try:
        with urllib.request.urlopen(req, timeout=3) as resp:
            return resp.status, resp.headers, resp.read()
    except urllib.error.HTTPError as e:
        return e.code, e.headers, e.read()


def test_token_helper():
    assert check_token('Bearer ' + 'A' * 32, None, 'A' * 32)
    assert check_token(None, 'A' * 32, 'A' * 32)
    assert not check_token('Bearer wrong', None, 'A' * 32)
    assert not check_token(None, None, 'A' * 32)


def test_static_health_auth_and_overview(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (base, _):
        status, headers, body = _get(base + '/')
        assert status == 200 and b'<!doctype html' in body.lower()
        assert 'no-store' in headers.get('Cache-Control', '')
        status, _, body = _get(base + '/api/healthz')
        assert status == 200 and json.loads(body)['ok'] is True
        status, _, _ = _get(base + '/api/overview')
        assert status == 401
        status, _, body = _get(base + '/api/overview', 'A' * 32)
        assert status == 200 and json.loads(body)['host']['cpu_pct'] == 20.0
        status, _, body = _get(base + '/api/alerts?limit=5', 'A' * 32)
        assert status == 200 and json.loads(body)['events'][0]['alert_key'] == 'cpu.high'


def test_history_and_log_api(tmp_path):
    cfg = _cfg(tmp_path)
    with _running(cfg) as (base, _):
        status, _, body = _get(base + '/api/history?metrics=host.cpu_pct&range=1h', 'A' * 32)
        assert status == 200
        data = json.loads(body)
        assert data['range'] == '1h' and 'host.cpu_pct' in data['series']
        status, _, _ = _get(base + '/api/history?metrics=../x&range=1h', 'A' * 32)
        assert status == 400
        status, _, body = _get(base + '/api/logs/files', 'A' * 32)
        files = json.loads(body)['files']
        assert files[0]['name'] == 'chat' and files[0]['exists'] is True
        assert next(f for f in files if f['name'] == 'proxy-backend')['exists'] is False
        status, _, body = _get(base + '/api/logs/tail?file=chat&offset=-1&limit=10', 'A' * 32)
        data = json.loads(body)
        assert status == 200 and data['file'] == 'chat' and data['lines'] == ['hello']
        status, _, _ = _get(base + '/api/logs/tail?file=../secret', 'A' * 32)
        assert status == 400
        status, _, _ = _get(base + '/api/logs/tail?file=chat&limit=0', 'A' * 32)
        assert status == 400
        assert log_files_payload(cfg)['files'][0]['name'] == 'chat'
```

- [ ] **Step 2: 运行确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_http_api.py -q`
Expected: FAIL `ModuleNotFoundError: monitor.server`.

- [ ] **Step 3: 实现 `monitor/server.py`**

```python
"""独立监控 HTTP 服务：token 鉴权 API + 静态页 + 日志跟尾。"""
from __future__ import annotations

import json
import logging
import re
import secrets
import sys
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlsplit

if __package__ in (None, ''):
    sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from monitor.config import LOG_FILE_NAMES, LOG_FILE_ORDER, load_config
from monitor.log_tail import DEFAULT_LIMIT, MAX_LIMIT, read_tail
from monitor.service import MonitorService
from monitor.store import MonitorStore

logger = logging.getLogger('monitor')
STATIC_DIR = Path(__file__).resolve().parent / 'static'
_METRIC_RE = re.compile(r'^(host|disk|svc|db|batch|runtime|proc)\.[A-Za-z0-9_.-]+$')
_STATIC_FILES = {'/': 'index.html', '/app.js': 'app.js', '/style.css': 'style.css'}


def check_token(header: str | None, x_token: str | None, expected: str) -> bool:
    if not expected:
        return False
    supplied = ''
    if header and header.startswith('Bearer '):
        supplied = header[7:].strip()
    elif x_token:
        supplied = x_token.strip()
    return bool(supplied) and secrets.compare_digest(supplied, expected)


def log_files_payload(cfg) -> dict:
    files = []
    st = cfg.stack
    for key in LOG_FILE_ORDER:
        path = st.log_files.get(key, '')
        try:
            size = Path(path).stat().st_size
            exists = Path(path).is_file()
        except OSError:
            size, exists = 0, False
        files.append({'name': key, 'label': st.log_labels.get(key, LOG_FILE_NAMES.get(key, key)),
                      'exists': exists, 'size': size})
    return {'files': files}


class MonitorRequestHandler(BaseHTTPRequestHandler):
    server_version = 'CheckManageMonitor/1.0'

    def log_message(self, fmt, *args):
        logger.info('%s - %s', self.address_string(), fmt % args)

    def _cfg(self):
        return self.server.monitor_cfg

    def _service(self):
        return self.server.monitor_service

    def _send(self, status: int, body: bytes, content_type: str,
              extra_headers: dict | None = None):
        self.send_response(status)
        self.send_header('Content-Type', content_type)
        self.send_header('Content-Length', str(len(body)))
        self.send_header('Cache-Control', 'no-store')
        self.send_header('X-Content-Type-Options', 'nosniff')
        for k, v in (extra_headers or {}).items():
            self.send_header(k, v)
        self.end_headers()
        self.wfile.write(body)

    def _json(self, status: int, data: dict):
        self._send(status, json.dumps(data, ensure_ascii=False).encode('utf-8'),
                   'application/json; charset=utf-8')

    def _error(self, status: int, message: str):
        self._json(status, {'error': message})

    def _authorized(self) -> bool:
        cfg = self._cfg()
        return check_token(self.headers.get('Authorization'),
                           self.headers.get('X-Monitor-Token'), cfg.token)

    def do_GET(self):
        parsed = urlsplit(self.path)
        path = parsed.path
        query = parse_qs(parsed.query)
        if path in _STATIC_FILES:
            target = STATIC_DIR / _STATIC_FILES[path]
            if not target.is_file():
                return self._error(404, 'not found')
            ctype = {'index.html': 'text/html; charset=utf-8',
                     'app.js': 'application/javascript; charset=utf-8',
                     'style.css': 'text/css; charset=utf-8'}[target.name]
            return self._send(200, target.read_bytes(), ctype)
        if path == '/api/healthz':
            return self._json(200, {'ok': True, 'ts': int(time.time())})
        if path.startswith('/api/'):
            if not self._authorized():
                return self._error(401, 'unauthorized')
            if path == '/api/overview':
                return self._json(200, self._service().latest_overview())
            if path == '/api/alerts':
                try:
                    limit = int((query.get('limit') or ['100'])[0])
                except ValueError:
                    return self._error(400, 'limit 必须是整数')
                if limit < 1 or limit > 1000:
                    return self._error(400, 'limit 1..1000')
                events = self._service().store.recent_alert_events(limit)
                return self._json(200, {'events': events})
            if path == '/api/history':
                metrics = [m.strip() for m in (query.get('metrics') or [''])[0].split(',') if m.strip()]
                if not metrics or len(metrics) > 8:
                    return self._error(400, 'metrics 1..8 个')
                for metric in metrics:
                    if len(metric) > 80 or not _METRIC_RE.match(metric):
                        return self._error(400, f'非法 metric: {metric}')
                range_key = (query.get('range') or ['15m'])[0]
                try:
                    data = self._service().history(metrics, range_key)
                except ValueError as exc:
                    return self._error(400, str(exc))
                return self._json(200, data)
            if path == '/api/logs/files':
                return self._json(200, log_files_payload(self._cfg()))
            if path == '/api/logs/tail':
                return self._tail(query)
            return self._error(404, 'not found')
        return self._error(404, 'not found')

    def _tail(self, query: dict):
        name = (query.get('file') or [''])[0].strip()
        if name not in LOG_FILE_ORDER:
            return self._error(400, f"file 只支持 {' / '.join(LOG_FILE_ORDER)}")
        try:
            offset = int((query.get('offset') or ['-1'])[0])
            limit = int((query.get('limit') or [str(DEFAULT_LIMIT)])[0])
        except ValueError:
            return self._error(400, 'offset/limit 必须是整数')
        if offset < -1 or limit < 1 or limit > MAX_LIMIT:
            return self._error(400, f'offset≥-1；limit 1..{MAX_LIMIT}')
        path = self._cfg().stack.log_files.get(name, '')
        try:
            result = read_tail(path, offset=offset, limit=limit)
        except Exception:
            logger.exception('log tail failed file=%s', name)
            return self._error(500, '读取日志失败')
        result['file'] = name
        return self._json(200, result)


def create_server(cfg, service) -> ThreadingHTTPServer:
    server = ThreadingHTTPServer((cfg.host, cfg.port), MonitorRequestHandler)
    server.daemon_threads = True
    server.monitor_cfg = cfg
    server.monitor_service = service
    return server


def main() -> None:
    logging.basicConfig(level=logging.INFO,
                        format='%(asctime)s %(levelname)s [%(name)s] %(message)s')
    cfg = load_config()
    store = MonitorStore(cfg.db_path)
    service = MonitorService(cfg, store)
    httpd = create_server(cfg, service)
    service.start()
    logger.info('monitor listening on http://%s:%s (sampling %.1fs)',
                cfg.host, cfg.port, cfg.sample_interval)
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        service.stop()
        httpd.server_close()


if __name__ == '__main__':
    main()
```

- [ ] **Step 4: 创建最小静态占位文件并运行测试**

Create `monitor/static/index.html`（Task 11 会替换为完整页面）：

```html
<!doctype html>
<html lang="zh-CN"><head><meta charset="utf-8"><title>系统运行监控</title></head><body></body></html>
```

Create `monitor/static/app.js` 与 `monitor/static/style.css` 为空文件（`monitor/static/app.js`、`monitor/static/style.css` 各写入一行注释即可）。

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_http_api.py -q`
Expected: PASS (3 passed).

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/server.py monitor/tests/test_http_api.py monitor/static
git commit -m "feat(monitor): HTTP API、token 鉴权与日志跟尾端点"
```

---

### Task 11: 单页静态前端（总览 + 图表 + 运行日志）

**Files:**
- Create/Modify: `monitor/static/index.html`
- Create/Modify: `monitor/static/style.css`
- Create/Modify: `monitor/static/app.js`

**Interfaces:**
- Consumes: `/api/healthz`, `/api/overview`, `/api/history`, `/api/alerts`, `/api/logs/files`, `/api/logs/tail`（Bearer token）。
- Produces DOM 选择器（E2E 依赖）：
  - `[data-test="token-form"]`、`[data-test="token-input"]`、`[data-test="token-submit"]`
  - `[data-test="overview"]`、`[data-test="status-badge"]`、`[data-test="kpi-cpu"]`、`[data-test="kpi-mem"]`
  - `[data-test="process-table"]`、`[data-test="alerts-list"]`、`[data-test="history-range"]`
  - `[data-test="log-viewer"]`、`[data-test="log-pane"]`、`[data-test="file-{name}"]`、`[data-test="pause-btn"]`、`[data-test="filter-input"]`、`.log-viewer__status`

- [ ] **Step 1: 写前端集成失败检查（无静态文件时）**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_http_api.py::test_static_health_auth_and_overview -q`
Expected: 若无 `monitor/static/index.html` 则 FAIL；已有最小占位则跳过此步，后续由 E2E 验证真实渲染。

- [ ] **Step 2: 实现 `index.html`**

```html
<!doctype html>
<html lang="zh-CN">
<head>
  <meta charset="utf-8">
  <meta name="viewport" content="width=device-width, initial-scale=1">
  <title>系统运行监控</title>
  <link rel="stylesheet" href="/style.css">
</head>
<body>
  <div id="login-view" data-test="token-form" hidden>
    <div class="login-card">
      <h1>系统运行监控</h1>
      <p>请输入监控访问令牌（MONITOR_TOKEN）</p>
      <input data-test="token-input" id="token-input" type="password" autocomplete="off" placeholder="访问令牌">
      <button data-test="token-submit" id="token-submit" type="button">进入监控</button>
      <div id="login-error" class="error"></div>
    </div>
  </div>

  <div id="app-view" hidden>
    <header class="topbar">
      <div class="title-block">
        <h1>系统运行监控</h1>
        <span data-test="status-badge" id="status-badge" class="badge badge-ok">正常</span>
      </div>
      <nav class="tabs">
        <button id="tab-overview" class="tab active" data-test="tab-overview">总览</button>
        <button id="tab-logs" class="tab" data-test="tab-logs">运行日志</button>
      </nav>
      <div class="top-actions">
        <span id="last-update" class="muted"></span>
        <button id="refresh-btn" type="button">刷新</button>
        <button id="pause-refresh-btn" type="button">暂停刷新</button>
        <button id="logout-btn" type="button">更换令牌</button>
      </div>
    </header>

    <main data-test="overview" id="overview-view">
      <section class="kpi-grid">
        <div class="card kpi"><span class="kpi-label">CPU</span><strong data-test="kpi-cpu" id="kpi-cpu">—</strong></div>
        <div class="card kpi"><span class="kpi-label">可用内存</span><strong data-test="kpi-mem" id="kpi-mem">—</strong></div>
        <div class="card kpi"><span class="kpi-label">磁盘剩余</span><strong id="kpi-disk">—</strong></div>
        <div class="card kpi"><span class="kpi-label">Proxy / 后端</span><strong id="kpi-services">—</strong></div>
        <div class="card kpi"><span class="kpi-label">DB 延迟</span><strong id="kpi-db">—</strong></div>
        <div class="card kpi"><span class="kpi-label">批任务</span><strong id="kpi-batch">—</strong></div>
        <div class="card kpi"><span class="kpi-label">OpenCode</span><strong id="kpi-opencode">—</strong></div>
        <div class="card kpi"><span class="kpi-label">活动告警</span><strong id="kpi-alerts">—</strong></div>
      </section>

      <section class="panel">
        <div class="panel-head">
          <h2>资源趋势</h2>
          <select data-test="history-range" id="history-range">
            <option value="15m">15 分钟</option>
            <option value="1h">1 小时</option>
            <option value="6h">6 小时</option>
            <option value="24h">24 小时</option>
            <option value="7d">7 天</option>
          </select>
        </div>
        <div id="history-chart" class="chart"></div>
      </section>

      <section class="panel">
        <h2>服务健康</h2>
        <div id="service-grid" class="service-grid"></div>
      </section>

      <section class="panel">
        <h2>关键进程</h2>
        <table class="data-table" data-test="process-table" id="process-table">
          <thead><tr><th>角色</th><th>状态</th><th>PID</th><th>CPU%</th><th>RSS(MB)</th><th>线程</th><th>句柄</th><th>运行时长</th></tr></thead>
          <tbody></tbody>
        </table>
      </section>

      <section class="panel two-col">
        <div>
          <h2>数据库与批任务</h2>
          <div id="db-panel" class="kv-grid"></div>
        </div>
        <div>
          <h2>活动告警</h2>
          <div data-test="alerts-list" id="alerts-list" class="alert-list"></div>
        </div>
      </section>

      <section class="panel">
        <h2>最近异常日志</h2>
        <div id="recent-errors" class="terminal-snippet"></div>
      </section>
    </main>

    <main id="logs-view" data-test="log-viewer" hidden>
      <div class="log-viewer">
        <div class="log-toolbar">
          <div id="log-files" class="log-files"></div>
          <input data-test="filter-input" id="log-filter" placeholder="关键字筛选（等价 grep）">
          <button data-test="pause-btn" id="log-pause-btn" type="button">暂停</button>
          <label><input type="checkbox" id="log-autoscroll" checked> 自动滚动</label>
          <button id="log-clear-btn" type="button">清屏</button>
          <span class="log-viewer__status" id="log-status">实时 · 命中 0 / 共 0 行</span>
        </div>
        <div data-test="log-pane" id="log-pane" class="log-pane"></div>
        <button id="log-to-bottom" type="button" class="to-bottom" hidden>回到底部</button>
      </div>
    </main>
  </div>
  <script src="/app.js"></script>
</body>
</html>
```

- [ ] **Step 3: 实现 `style.css`（简洁可用、无外部字体）**

```css
[hidden] { display: none !important; }
:root { --bg:#f5f7fb; --card:#fff; --text:#1f2937; --muted:#64748b;
  --ok:#15803d; --warn:#b45309; --crit:#b91c1c; --line:#e2e8f0; }
* { box-sizing: border-box; }
body { margin:0; font-family: "Microsoft YaHei", "PingFang SC", "Segoe UI", sans-serif;
  background:var(--bg); color:var(--text); }
button, input, select { font: inherit; }
button { padding:6px 10px; border:1px solid var(--line); border-radius:6px; background:#fff; cursor:pointer; }
button:hover { background:#f1f5f9; }
input, select { padding:6px 8px; border:1px solid var(--line); border-radius:6px; }
#app-view { min-height:100vh; }
.topbar { display:flex; align-items:center; gap:16px; flex-wrap:wrap; padding:12px 20px;
  background:#fff; border-bottom:1px solid var(--line); position:sticky; top:0; z-index:5; }
.title-block { display:flex; align-items:center; gap:10px; }
.title-block h1 { font-size:18px; margin:0; }
.tabs { display:flex; gap:6px; }
.tab.active { background:#2563eb; color:#fff; border-color:#2563eb; }
.top-actions { margin-left:auto; display:flex; align-items:center; gap:8px; }
.muted { color:var(--muted); font-size:12px; }
.badge { font-size:12px; padding:3px 9px; border-radius:99px; font-weight:700; }
.badge-ok { background:#dcfce7; color:var(--ok); }
.badge-warning { background:#fef3c7; color:var(--warn); }
.badge-critical { background:#fee2e2; color:var(--crit); }
main { padding:16px 20px 40px; max-width:1600px; margin:0 auto; }
.kpi-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(150px,1fr)); gap:10px; margin-bottom:14px; }
.card { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px; }
.kpi { display:flex; flex-direction:column; gap:6px; }
.kpi-label { font-size:12px; color:var(--muted); }
.kpi strong { font-size:18px; }
.panel { background:var(--card); border:1px solid var(--line); border-radius:10px; padding:12px 14px; margin-bottom:14px; }
.panel h2 { font-size:14px; margin:0 0 10px; }
.panel-head { display:flex; align-items:center; justify-content:space-between; margin-bottom:8px; }
.panel-head h2 { margin:0; }
.chart { min-height:180px; }
.chart svg { width:100%; height:180px; display:block; }
.service-grid { display:grid; grid-template-columns:repeat(auto-fit,minmax(200px,1fr)); gap:8px; }
.service-item { border:1px solid var(--line); border-radius:8px; padding:8px 10px; font-size:12px; }
.service-item.down { border-color:#fca5a5; background:#fef2f2; }
.service-item.ok { border-color:#bbf7d0; background:#f0fdf4; }
.service-item.disabled { opacity:.6; }
.data-table { width:100%; border-collapse:collapse; font-size:12px; }
.data-table th, .data-table td { padding:6px 8px; border-bottom:1px solid var(--line); text-align:left; }
.two-col { display:grid; grid-template-columns:1fr 1fr; gap:16px; }
@media (max-width:900px) { .two-col { grid-template-columns:1fr; } }
.kv-grid { display:grid; grid-template-columns:1fr 1fr; gap:6px 12px; font-size:12px; }
.alert-list { display:flex; flex-direction:column; gap:6px; font-size:12px; }
.alert-item { padding:6px 8px; border-radius:6px; background:#fef3c7; }
.alert-item.critical { background:#fee2e2; color:#991b1b; }
.terminal-snippet { background:#0f172a; color:#e2e8f0; font-family:Consolas, "Courier New", monospace;
  font-size:12px; padding:10px; border-radius:8px; max-height:180px; overflow:auto; white-space:pre-wrap; }
.log-viewer { display:flex; flex-direction:column; height:calc(100vh - 120px); min-height:420px; }
.log-toolbar { display:flex; align-items:center; gap:8px; flex-wrap:wrap; margin-bottom:8px; }
.log-files { display:flex; gap:4px; flex-wrap:wrap; }
.log-files button.active { background:#1d4ed8; color:#fff; border-color:#1d4ed8; }
.log-pane { flex:1; min-height:0; overflow:auto; background:#1e1e1e; color:#d4d4d4;
  font-family:Consolas, "Courier New", monospace; font-size:12px; line-height:1.5;
  padding:8px 10px; border-radius:6px; white-space:pre-wrap; word-break:break-all; }
.log-line.marker { color:#e6a23c; text-align:center; }
.log-viewer__status { margin-left:auto; font-size:12px; color:var(--muted); }
.to-bottom { position:fixed; right:24px; bottom:24px; }
#login-view { min-height:100vh; display:flex; align-items:center; justify-content:center; }
.login-card { background:#fff; border:1px solid var(--line); border-radius:12px; padding:24px; width:340px;
  display:flex; flex-direction:column; gap:10px; }
.login-card h1 { font-size:18px; margin:0; }
.error { color:var(--crit); font-size:12px; min-height:16px; }
```

- [ ] **Step 4: 实现 `app.js`（原生 JS，无第三方库）**

```javascript
(() => {
  const $ = (id) => document.getElementById(id);
  const TOKEN_KEY = 'monitor:token';
  const LOG_POLL_MS = 1500;
  const LOG_FILES_REFRESH_MS = 10000;
  const BUFFER_MAX = 5000;
  const TRIM_BATCH = 1000;
  const LOG_LABELS = ['chat', 'serve', 'proxy-backend', 'proxy-mcp', 'proxy-se', 'proxy-openapi'];
  let token = localStorage.getItem(TOKEN_KEY) || '';
  let overviewPaused = false;
  let overviewTimer = null;
  let activeTab = 'overview';
  let historyRange = '15m';
  let logPaused = false;
  let logTimer = null;
  let logFilesTimer = null;
  let logActive = 'chat';
  let logOffset = -1;
  let logEntries = [];
  let logTrimmed = false;
  let logEpoch = 0;
  let logAvailable = [{ value: 'chat', label: 'ai-chat.log' }];
  let logFiles = [];

  async function api(path) {
    const res = await fetch(path, { headers: { Authorization: `Bearer ${token}` } });
    if (res.status === 401) {
      showLogin('令牌无效或已失效');
      throw new Error('unauthorized');
    }
    if (!res.ok) throw new Error(`HTTP ${res.status}`);
    return res.json();
  }

  function showLogin(msg = '') {
    $('login-view').hidden = false;
    $('app-view').hidden = true;
    $('token-input').value = '';
    $('login-error').textContent = msg;
    stopOverview();
    stopLog();
  }

  function showApp() {
    $('login-view').hidden = true;
    $('app-view').hidden = false;
    startOverview();
    if (activeTab === 'logs') startLog();
  }

  $('token-submit').addEventListener('click', async () => {
    token = $('token-input').value.trim();
    if (!token) { $('login-error').textContent = '请输入令牌'; return; }
    try {
      await api('/api/overview');
      localStorage.setItem(TOKEN_KEY, token);
      showApp();
    } catch (e) {
      $('login-error').textContent = '令牌校验失败';
    }
  });
  $('logout-btn').addEventListener('click', () => {
    localStorage.removeItem(TOKEN_KEY);
    token = '';
    showLogin();
  });

  function statusLabel(status) {
    return status === 'critical' ? '严重' : status === 'warning' ? '告警' : '正常';
  }

  function setBadge(status) {
    const el = $('status-badge');
    el.textContent = statusLabel(status);
    el.className = `badge badge-${status}`;
  }

  function fmtNum(v, digits = 1, suffix = '') {
    return typeof v === 'number' && Number.isFinite(v) ? `${v.toFixed(digits)}${suffix}` : '—';
  }

  function renderOverview(data) {
    setBadge(data.status || 'ok');
    $('last-update').textContent = data.ts ? `更新 ${new Date(data.ts).toLocaleTimeString()}` : '';
    const h = data.host || {};
    $('kpi-cpu').textContent = fmtNum(h.cpu_pct, 1, '%');
    $('kpi-mem').textContent = fmtNum(h.mem_available_pct, 1, '%');
    const disks = h.disks || [];
    const deploy = disks.find(d => d.is_deploy_disk) || disks[0];
    $('kpi-disk').textContent = deploy ? `${deploy.device || ''} ${fmtNum(deploy.free_pct, 1, '%')}` : '—';
    const items = (data.services || {}).items || {};
    const ps = items.proxy || {}, bs = items.backend || {};
    $('kpi-services').textContent = `${ps.status || '—'} / ${bs.status || '—'}`;
    const db = data.database || {};
    $('kpi-db').textContent = db.ok ? fmtNum(db.ping_ms, 1, ' ms') : '不可用';
    const batch = data.batch || {};
    $('kpi-batch').textContent = `运行 ${batch.running ?? 0} / 排队 ${batch.pending ?? 0}`;
    const oc = items.opencode || {};
    $('kpi-opencode').textContent = oc.status === 'ok' ? (oc.detail || '正常') : (oc.status || '—');
    const alerts = data.alerts || [];
    $('kpi-alerts').textContent = String(alerts.length);

    const grid = $('service-grid');
    grid.innerHTML = '';
    for (const [key, item] of Object.entries(items)) {
      const div = document.createElement('div');
      div.className = `service-item ${item.status || ''}`;
      const title = document.createElement('strong');
      title.textContent = `${item.label || key} · ${item.status || '—'}`;
      const detail = document.createElement('div');
      detail.textContent = `${item.http_status ? 'HTTP ' + item.http_status + ' · ' : ''}${item.latency_ms != null ? item.latency_ms + ' ms' : ''} ${item.detail || ''}`.trim();
      div.append(title, detail);
      grid.appendChild(div);
    }
    const tbody = $('process-table').querySelector('tbody');
    tbody.innerHTML = '';
    const roles = (data.processes || {}).roles || {};
    for (const [role, p] of Object.entries(roles)) {
      const tr = document.createElement('tr');
      const vals = [p.label || role, p.status || '—', (p.pids || []).join(','), fmtNum(p.cpu_pct, 1), fmtNum(p.rss_mb, 1),
        p.threads ?? '—', p.handles ?? '—', p.uptime_sec != null ? `${p.uptime_sec}s` : '—'];
      for (const v of vals) {
        const td = document.createElement('td');
        td.textContent = String(v);
        tr.appendChild(td);
      }
      tbody.appendChild(tr);
    }
    const dbPanel = $('db-panel');
    dbPanel.innerHTML = '';
    const kv = [
      ['PG 连接', `${db.connections ?? '—'} / ${db.max_connections ?? '—'}`],
      ['锁等待', `${db.lock_waiting ?? '—'}`],
      ['idle in transaction', `${db.idle_in_transaction ?? '—'}`],
      ['最长事务(s)', fmtNum(db.max_xact_sec, 1)],
      ['批 failed(1h)', `${batch.failed_1h ?? '—'}`],
      ['租约心跳(s)', `${batch.lease_age_sec ?? '—'}`],
      ['outbox', `${(batch.outbox_pending ?? 0) + (batch.outbox_failed ?? 0)}`],
      ['线程/SSE', data.runtime ? `${data.runtime.threads?.total ?? '—'} / ${data.runtime.sse?.active ?? '—'}` : '—'],
    ];
    for (const [k, v] of kv) {
      const s = document.createElement('div');
      s.textContent = `${k}: ${v}`;
      dbPanel.appendChild(s);
    }
    const alertBox = $('alerts-list');
    alertBox.innerHTML = '';
    if (!alerts.length) {
      const empty = document.createElement('div');
      empty.className = 'muted';
      empty.textContent = '当前无活动告警';
      alertBox.appendChild(empty);
    } else {
      for (const a of alerts) {
        const d = document.createElement('div');
        d.className = `alert-item ${a.severity}`;
        d.textContent = `[${a.severity}] ${a.message}${a.value != null ? `（当前 ${a.value}）` : ''}`;
        alertBox.appendChild(d);
      }
    }
    const rec = $('recent-errors');
    const errs = (data.logs || {}).recent_errors || [];
    rec.textContent = errs.length ? errs.map(e => `[${e.source}] ${e.line}`).join('\n') : '暂无异常日志摘要';
  }

  function drawHistory(data) {
    const box = $('history-chart');
    box.innerHTML = '';
    const metrics = Object.keys(data.series || {});
    if (!metrics.length) { box.textContent = '暂无历史数据'; return; }
    const width = 1000, height = 180, pad = 24;
    const points = (data.series[metrics[0]] || []).map(p => p.avg);
    if (!points.length) { box.textContent = '暂无历史数据'; return; }
    const min = Math.min(...points), max = Math.max(...points);
    const span = max - min || 1;
    const coords = points.map((v, i) => {
      const x = pad + (points.length === 1 ? 0 : (width - pad * 2) * i / (points.length - 1));
      const y = height - pad - (height - pad * 2) * ((v - min) / span);
      return `${x.toFixed(1)},${y.toFixed(1)}`;
    }).join(' ');
    const ns = 'http://www.w3.org/2000/svg';
    const svg = document.createElementNS(ns, 'svg');
    svg.setAttribute('viewBox', `0 0 ${width} ${height}`);
    svg.setAttribute('preserveAspectRatio', 'none');
    const poly = document.createElementNS(ns, 'polyline');
    poly.setAttribute('points', coords);
    poly.setAttribute('fill', 'none');
    poly.setAttribute('stroke', '#2563eb');
    poly.setAttribute('stroke-width', '2');
    svg.appendChild(poly);
    const label = document.createElementNS(ns, 'text');
    label.setAttribute('x', String(pad));
    label.setAttribute('y', '16');
    label.setAttribute('font-size', '12');
    label.setAttribute('fill', '#475569');
    label.textContent = `${metrics[0]} · min ${min.toFixed(1)} / max ${max.toFixed(1)}`;
    svg.appendChild(label);
    box.appendChild(svg);
  }

  async function refreshHistory() {
    try {
      const metrics = ['host.cpu_pct', 'host.mem_available_pct', 'batch.running', 'db.ping_ms'];
      const data = await api(`/api/history?metrics=${encodeURIComponent(metrics.join(','))}&range=${historyRange}`);
      // 若多条都无数据则退回单指标
      if (Object.values(data.series || {}).every(arr => !arr.length)) {
        const single = await api(`/api/history?metrics=host.cpu_pct&range=${historyRange}`);
        drawHistory(single);
      } else {
        drawHistory(data);
      }
    } catch { /* 保留旧图 */ }
  }

  async function refreshOverview() {
    if (overviewPaused || document.hidden) return;
    try {
      const data = await api('/api/overview');
      renderOverview(data);
    } catch (e) {
      if (e.message !== 'unauthorized') $('status-badge').textContent = '连接中断';
    }
  }

  function startOverview() {
    stopOverview();
    void refreshOverview();
    void refreshHistory();
    overviewTimer = setInterval(() => { void refreshOverview(); }, 3000);
  }
  function stopOverview() {
    if (overviewTimer) { clearInterval(overviewTimer); overviewTimer = null; }
  }
  $('refresh-btn').addEventListener('click', () => { void refreshOverview(); void refreshHistory(); });
  $('pause-refresh-btn').addEventListener('click', () => {
    overviewPaused = !overviewPaused;
    $('pause-refresh-btn').textContent = overviewPaused ? '继续刷新' : '暂停刷新';
  });
  $('history-range').addEventListener('change', (e) => {
    historyRange = e.target.value;
    void refreshHistory();
  });

  // ---- logs ----
  function logStatusText() {
    const lines = logEntries.filter(e => e.kind === 'line');
    const kw = $('log-filter').value.trim().toLowerCase();
    const matched = kw ? lines.filter(e => e.text.toLowerCase().includes(kw)).length : lines.length;
    const status = $('log-status').dataset.status || 'ok';
    const label = status === 'ok' ? '实时' : status === 'waiting' ? '等待文件' : '连接中断';
    return `${label} · 命中 ${matched} / 共 ${lines.length} 行`;
  }
  function renderLogPane() {
    const pane = $('log-pane');
    const kw = $('log-filter').value.trim().toLowerCase();
    const nearBottom = pane.scrollTop + pane.clientHeight >= pane.scrollHeight - 24;
    pane.innerHTML = '';
    if (logTrimmed) {
      const m = document.createElement('div');
      m.className = 'log-line marker';
      m.textContent = '— 已裁剪更早日志 —';
      pane.appendChild(m);
    }
    for (const e of logEntries) {
      if (e.kind === 'line' && kw && !e.text.toLowerCase().includes(kw)) continue;
      const div = document.createElement('div');
      div.className = `log-line ${e.kind === 'marker' ? 'marker' : ''}`;
      div.textContent = e.text;
      pane.appendChild(div);
    }
    if ($('log-autoscroll').checked && nearBottom) pane.scrollTop = pane.scrollHeight;
    $('log-status').textContent = logStatusText();
  }
  async function refreshLogFiles() {
    if (document.hidden || !token) return;
    try {
      const data = await api('/api/logs/files');
      logFiles = data.files || [];
      const usable = logFiles.filter(f => f.exists && f.size > 0)
        .map(f => ({ value: f.name, label: f.label || f.name }));
      logAvailable = usable.length ? usable : [{ value: 'chat', label: 'ai-chat.log' }];
      if (!logAvailable.some(o => o.value === logActive)) {
        logActive = logAvailable[0].value;
        switchLogFile(logActive);
      }
      renderLogFileButtons();
    } catch { /* keep old */ }
  }
  function renderLogFileButtons() {
    const box = $('log-files');
    box.innerHTML = '';
    for (const opt of logAvailable) {
      const btn = document.createElement('button');
      btn.type = 'button';
      btn.textContent = opt.label;
      btn.dataset.test = `file-${opt.value}`;
      btn.className = opt.value === logActive ? 'active' : '';
      btn.addEventListener('click', () => switchLogFile(opt.value));
      box.appendChild(btn);
    }
  }
  async function pollLog() {
    if (document.hidden || logPaused || !token) return;
    const myEpoch = ++logEpoch;
    try {
      const r = await api(`/api/logs/tail?file=${encodeURIComponent(logActive)}&offset=${logOffset}&limit=300`);
      if (myEpoch !== logEpoch) return;
      if (r.missing) {
        $('log-status').dataset.status = 'waiting';
        renderLogPane();
        return;
      }
      $('log-status').dataset.status = 'ok';
      if (r.rotated && logOffset >= 0) {
        logEntries = [{ kind: 'marker', text: `— 文件已轮转，重新加载（${new Date().toLocaleTimeString()}） —` }];
        logTrimmed = false;
      }
      logOffset = r.offset;
      for (const text of (r.lines || [])) logEntries.push({ kind: 'line', text });
      if (logEntries.length > BUFFER_MAX) {
        logEntries.splice(0, TRIM_BATCH);
        logTrimmed = true;
      }
      renderLogPane();
    } catch (e) {
      if (myEpoch === logEpoch) {
        $('log-status').dataset.status = 'error';
        renderLogPane();
      }
    }
  }
  function stopLog() {
    if (logTimer) { clearInterval(logTimer); logTimer = null; }
    if (logFilesTimer) { clearInterval(logFilesTimer); logFilesTimer = null; }
  }
  function startLog() {
    stopLog();
    renderLogFileButtons();
    void refreshLogFiles();
    void pollLog();
    logTimer = setInterval(() => { void pollLog(); }, LOG_POLL_MS);
    logFilesTimer = setInterval(() => { void refreshLogFiles(); }, LOG_FILES_REFRESH_MS);
  }
  function switchLogFile(name) {
    logActive = name;
    logOffset = -1;
    logEntries = [];
    logTrimmed = false;
    $('log-status').dataset.status = 'ok';
    logEpoch++;
    renderLogFileButtons();
    renderLogPane();
    if (!logPaused) void pollLog();
  }
  $('log-pause-btn').addEventListener('click', () => {
    logPaused = !logPaused;
    $('log-pause-btn').textContent = logPaused ? '继续' : '暂停';
    if (logPaused) { if (logTimer) clearInterval(logTimer); logTimer = null; }
    else { void pollLog(); if (!logTimer) logTimer = setInterval(() => { void pollLog(); }, LOG_POLL_MS); }
  });
  $('log-filter').addEventListener('input', renderLogPane);
  $('log-autoscroll').addEventListener('change', renderLogPane);
  $('log-clear-btn').addEventListener('click', () => { logEntries = []; logTrimmed = false; renderLogPane(); });
  $('log-pane').addEventListener('scroll', () => {
    const el = $('log-pane');
    const nearBottom = el.scrollTop + el.clientHeight >= el.scrollHeight - 24;
    $('log-autoscroll').checked = nearBottom;
    $('log-to-bottom').hidden = nearBottom;
  });
  $('log-to-bottom').addEventListener('click', () => {
    $('log-autoscroll').checked = true;
    const el = $('log-pane');
    el.scrollTop = el.scrollHeight;
    $('log-to-bottom').hidden = true;
  });

  function switchTab(tab) {
    activeTab = tab;
    $('overview-view').hidden = tab !== 'overview';
    $('logs-view').hidden = tab !== 'logs';
    $('tab-overview').classList.toggle('active', tab === 'overview');
    $('tab-logs').classList.toggle('active', tab === 'logs');
    if (tab === 'overview') { startOverview(); stopLog(); }
    else { stopOverview(); startLog(); }
  }
  $('tab-overview').addEventListener('click', () => switchTab('overview'));
  $('tab-logs').addEventListener('click', () => switchTab('logs'));
  document.addEventListener('visibilitychange', () => {
    if (document.hidden) { stopOverview(); stopLog(); }
    else if (token) {
      if (activeTab === 'overview') startOverview(); else startLog();
    }
  });

  async function boot() {
    if (!token) { showLogin(); return; }
    try {
      await api('/api/overview');
      showApp();
    } catch {
      showLogin();
    }
  }
  boot();
})();
```

- [ ] **Step 5: 运行 API 测试确认静态资源可服务**

Run: `cd /e/wsl/check/check-manage-monitor && python -m pytest monitor/tests/test_http_api.py -q`
Expected: PASS (3 passed).

- [ ] **Step 6: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add monitor/static/index.html monitor/static/style.css monitor/static/app.js monitor/tests/test_http_api.py
git commit -m "feat(monitor): 静态监控总览与运行日志查看器"
```

---

### Task 12: 主管理端「运行日志」页面迁移与旧引用清理

**Files:**
- Modify: `src/views/admin/hub/settingsCatalog.ts`
- Delete: `src/views/admin/LogViewer.vue`
- Delete: `src/api/adminLogs.ts`
- Delete: `src/views/admin/__tests__/LogViewer.test.ts`
- Delete: `e2e/ai-full/admin-log-viewer.spec.ts`
- Modify: `src/views/admin/hub/__tests__/settingsCatalog.test.ts`（条目数 26→25，并断言 `logs` 不存在）
- Keep: `server/routes/ai_logs.py`、`server/utils/log_tail.py`、`server/tests/test_ai_logs_routes.py`、`mcp-server/tools/run_log_tail.py`、`server/routes/ai_admin_internal.py`

**Interfaces:**
- Consumes: 新监控 `/api/logs/*` 已替代旧 UI 入口。
- Produces: 主管理端不再生成 `/admin/logs` 设置项；旧后端 API 保持原样。

- [ ] **Step 1: 先写失败测试：断言旧入口已移除**

Read `src/views/admin/hub/__tests__/settingsCatalog.test.ts`，在文件顶部新增/调整断言（把现有 26 改为 25 并锁定无 `logs`）：

```ts
it('运行日志页面已迁移到独立监控，不再生成设置入口', () => {
  const ids = ALL_SETTINGS_ITEMS.map(i => i.id)
  expect(ids).not.toContain('logs')
  expect(ALL_SETTINGS_ITEMS).toHaveLength(25)
})
```

同时将文件中已有的 `expect(ALL_SETTINGS_ITEMS).toHaveLength(26)` 两处改为 `toHaveLength(25)`，并将两处测试标题 `共 7 组 26 条` 改为 `共 7 组 25 条`。

- [ ] **Step 2: 运行前端测试确认失败**

Run: `cd /e/wsl/check/check-manage-monitor && npx vitest run src/views/admin/hub/__tests__/settingsCatalog.test.ts`
Expected: FAIL（`logs` 仍存在，数量 26）。

- [ ] **Step 3: 修改 settingsCatalog 并删除旧页面文件**

在 `src/views/admin/hub/settingsCatalog.ts` 的 `sys-ops` 组删除：

```ts
    { id: 'logs', label: '运行日志', perm: 'admin.ai_chat_admin', icon: 'Document',
      component: () => import('@/views/admin/LogViewer.vue') },
```

删除旧前端页面与测试/E2E：

```bash
cd /e/wsl/check/check-manage-monitor
rm src/views/admin/LogViewer.vue src/api/adminLogs.ts src/views/admin/__tests__/LogViewer.test.ts e2e/ai-full/admin-log-viewer.spec.ts
```

确认无残留引用（保留后端 `/ai/logs/*` 与 MCP 工具）：

```bash
git grep -n "LogViewer\|adminLogs\|/admin/logs" -- src e2e || true
```

Expected: 无输出（或仅剩注释/历史文档，不存在可执行入口）。

- [ ] **Step 4: 运行设置相关前端测试与构建**

Run:
```bash
cd /e/wsl/check/check-manage-monitor
npx vitest run src/views/admin/hub/__tests__/settingsCatalog.test.ts src/router/__tests__/settingsHubRoutes.test.ts src/components/layout/__tests__/SettingsSideMenu.test.ts src/stores/__tests__/auth.test.ts
```
Expected: 相关测试全部 PASS（如文件名不存在，用 `npx vitest run src/views/admin/hub/__tests__/settingsCatalog.test.ts src/router/__tests__/settingsHubRoutes.test.ts`，再跑 `npm run build` 确认 vue-tsc 无缺失 import）。
Run: `cd /e/wsl/check/check-manage-monitor && npm run build`
Expected: 构建成功（无 `LogViewer.vue`/`adminLogs.ts` 缺失引用）。

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add src/views/admin/hub/settingsCatalog.ts src/views/admin/hub/__tests__/settingsCatalog.test.ts src/views/admin/LogViewer.vue src/api/adminLogs.ts src/views/admin/__tests__/LogViewer.test.ts e2e/ai-full/admin-log-viewer.spec.ts
git commit -m "refactor(admin): 运行日志页面迁移至独立监控并移除旧入口"
```

---

### Task 13: 真实链路 E2E、README/运维文档与全量验收

**Files:**
- Create: `playwright.monitor.config.ts`
- Create: `e2e/monitor/system-monitor.spec.ts`
- Create: `monitor/README.md`
- Create: `docs/ops/system-monitor.md`
- Modify: `docs/ops/批任务子会话线程资源口径.md`（若需在相关文档添加监控入口链接，可加一行链接）
- Modify: `CLAUDE.md`（可选：增加 monitor 启动命令说明）

**Interfaces:**
- Consumes: 所有前置任务完成后的 monitor API/静态页/旧管理端移除。
- Produces: 可启动的独立监控程序、E2E 验证与运维文档。

- [ ] **Step 1: 写真实链路 E2E（先失败）**

Create `playwright.monitor.config.ts`：

```ts
import { defineConfig } from '@playwright/test'

export default defineConfig({
  testDir: './e2e/monitor',
  timeout: 60_000,
  retries: 0,
  workers: 1,
  use: { headless: true },
})
```

Create `e2e/monitor/system-monitor.spec.ts`：

```ts
import { test, expect } from '@playwright/test'
import { spawn } from 'node:child_process'
import fs from 'node:fs'
import os from 'node:os'
import path from 'node:path'
import net from 'node:net'
import { fileURLToPath } from 'node:url'

function freePort(): Promise<number> {
  return new Promise((resolve, reject) => {
    const s = net.createServer()
    s.listen(0, '127.0.0.1', () => {
      const addr = s.address()
      const port = typeof addr === 'object' && addr ? addr.port : 0
      s.close(() => resolve(port))
    })
    s.on('error', reject)
  })
}

async function waitHealth(base: string) {
  for (let i = 0; i < 100; i += 1) {
    try {
      const r = await fetch(`${base}/api/healthz`)
      if (r.ok) return
    } catch {}
    await new Promise(r => setTimeout(r, 100))
  }
  throw new Error('monitor not ready')
}

test('监控总览 + 日志跟尾 + token 保护真实链路', async ({ page }) => {
  test.setTimeout(120_000)
  const port = await freePort()
  const root = fs.mkdtempSync(path.join(os.tmpdir(), 'monitor-e2e-'))
  const serverDir = path.join(root, 'server')
  fs.mkdirSync(serverDir, { recursive: true })
  const chatLog = path.join(serverDir, 'ai-chat.log')
  const serveLog = path.join(serverDir, 'oc-serve.log')
  fs.writeFileSync(chatLog, 'INFO start\n', 'utf8')
  fs.writeFileSync(serveLog, 'serve ready\n', 'utf8')
  const dbPath = path.join(root, 'monitor.db')
  const token = 'E2E-TOKEN-' + 'x'.repeat(24)
  const proc = spawn('python', ['-m', 'monitor.server'], {
    cwd: path.resolve(path.dirname(fileURLToPath(import.meta.url)), '../..'),
    env: {
      ...process.env,
      MONITOR_HOST: '127.0.0.1',
      MONITOR_PORT: String(port),
      MONITOR_TOKEN: token,
      MONITOR_DB_PATH: dbPath,
      MONITOR_DEPLOY_ROOT: root,
      MONITOR_STACK_ENV_FILE: path.join(serverDir, '.env'),
      PROXY_PORT: '19999',
      BACKEND_URL: 'http://127.0.0.1:19998',
      MCP_HEALTH_URL: 'http://127.0.0.1:19997/health',
      OPENCODE_BASE_URL: 'http://127.0.0.1:19996',
      DB_HOST: '127.0.0.1',
      DB_PORT: '19995',
      AI_CHAT_LOG_FILE: chatLog,
    },
    stdio: 'ignore',
  })
  const base = `http://127.0.0.1:${port}`
  try {
    await waitHealth(base)
    await page.goto(base)
    await expect(page.locator('[data-test="token-form"]')).toBeVisible()
    await page.locator('[data-test="token-input"]').fill('wrong-token')
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('#login-error')).toContainText('失败')
    await page.locator('[data-test="token-input"]').fill(token)
    await page.locator('[data-test="token-submit"]').click()
    await expect(page.locator('[data-test="overview"]')).toBeVisible()
    await expect(page.locator('[data-test="kpi-cpu"]')).not.toHaveText('—')

    // 日志页跟尾/暂停/筛选/切文件
    await page.locator('[data-test="tab-logs"]').click()
    await expect(page.locator('[data-test="log-pane"]')).toBeVisible()
    await expect(page.locator('[data-test="file-chat"]')).toBeVisible()
    await expect(page.locator('[data-test="file-serve"]')).toBeVisible()
    const marker = `MONITOR-E2E-LINE-${Date.now()}`
    fs.appendFileSync(chatLog, `\n${marker}\n`, 'utf8')
    await expect(page.locator('[data-test="log-pane"]')).toContainText(marker, { timeout: 10_000 })
    await page.locator('[data-test="pause-btn"]').click()
    const marker2 = `MONITOR-E2E-PAUSE-${Date.now()}`
    fs.appendFileSync(chatLog, `\n${marker2}\n`, 'utf8')
    await page.waitForTimeout(3500)
    await expect(page.locator('[data-test="log-pane"]')).not.toContainText(marker2)
    await page.locator('[data-test="pause-btn"]').click()
    await expect(page.locator('[data-test="log-pane"]')).toContainText(marker2, { timeout: 10_000 })
    await page.locator('[data-test="filter-input"]').fill(marker)
    await expect(page.locator('.log-viewer__status')).toContainText('命中 1 /')
    await page.locator('[data-test="filter-input"]').fill('')
    await page.locator('[data-test="file-serve"]').click()
    await expect(page.locator('[data-test="log-pane"]')).toContainText('serve ready')
    await expect(page.locator('[data-test="log-pane"]')).not.toContainText(marker)
  } finally {
    proc.kill()
    fs.rmSync(root, { recursive: true, force: true })
  }
})
```

- [ ] **Step 2: 运行 E2E 确认初始失败（若 UI 未完成会失败；完成 Task 10-11 后应通过）**

Run: `cd /e/wsl/check/check-manage-monitor && npx playwright test -c playwright.monitor.config.ts`
Expected: PASS after Task 11；如果失败，按报错修正 DOM 选择器与真实 API 契约，禁止用假数据绕过。

- [ ] **Step 3: 写文档**

Create `monitor/README.md`：

```markdown
# 独立系统监控程序（monitor）

## 启动

```bash
pip install -r monitor/requirements.txt
cp monitor/.env.example monitor/.env
# 编辑 monitor/.env：设置 MONITOR_TOKEN（>=16 字节随机串）；内网访问设 MONITOR_HOST=0.0.0.0
python monitor/server.py
# 或
python -m monitor.server
```

默认监听 `http://127.0.0.1:8090`，独立于 `proxy.py`；主后端全部 502 时仍可访问。

## 功能

- 主机资源 / 关键进程 / 端口与 HTTP 健康 / PostgreSQL 与批任务 / OpenCode 状态
- 运行日志查看（原主管理端运行日志页迁移）：chat/serve/proxy-backend/proxy-mcp/proxy-se/proxy-openapi 白名单，1.5s 增量跟尾
- SQLite 历史（默认保留 7 天）、页面阈值告警
- API：`/api/overview`、`/api/history`、`/api/alerts`、`/api/logs/files`、`/api/logs/tail`、`/api/healthz`

## 配置

见 `monitor/.env.example` 与 `docs/ops/system-monitor.md`。旧主后端 `/ai/logs/*` 保留供 MCP `run_log_tail` 兼容。
```

Create `docs/ops/system-monitor.md`（运维手册）：

```markdown
# 独立系统监控 Dashboard 运维说明

## 部署

1. 确认已安装 Python 依赖：`pip install -r monitor/requirements.txt`
2. `cp monitor/.env.example monitor/.env`，从密钥服务注入 `MONITOR_TOKEN`（>=16 字节随机值）；内网访问设置 `MONITOR_HOST=0.0.0.0`、按需修改 `MONITOR_PORT`（默认 8090）
3. 启动：`python monitor/server.py`（不要在 proxy.py 内拉起；建议独立计划任务/服务守护）
4. 验证：`curl http://127.0.0.1:8090/api/healthz` 返回 `{"ok": true}`；浏览器打开面板输入 token

## 数据来源与安全

- 读取 `server/.env`（`MONITOR_STACK_ENV_FILE` 可覆盖）发现端口/DB/日志路径；不修改主系统配置
- 所有 `/api/*`（除 `/api/healthz`）需 `Authorization: Bearer <MONITOR_TOKEN>` 或 `X-Monitor-Token`
- 日志查看白名单 6 个文件；旧 `/ai/logs/*` 保留给 MCP `run_log_tail`（主管理端「运行日志」入口已迁移）
- 监控自带独立 SQLite：`monitor/data/monitor.db`（可通过 `MONITOR_DB_PATH` 修改）；保留期 `MONITOR_RETENTION_DAYS` 默认 7 天

## 故障排查

- 启动失败先看 stderr：缺少 `MONITOR_TOKEN`、端口占用、`monitor/requirements.txt` 依赖未安装
- 监控页显示组件不可用：检查 `server/.env` 端口/DB 配置或设置 `MONITOR_*` 覆盖；后端 502 时监控进程本身应仍可打开
- 修改配置后重启监控进程（token/端口/阈值/采样周期均在启动时读取）
```

- [ ] **Step 4: 全量回归验收**

Run:
```bash
cd /e/wsl/check/check-manage-monitor
python -m pytest monitor/tests -q
cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_metrics_runtime.py tests/test_ai_logs_routes.py tests/test_ai_admin_internal.py -q
cd ..
npx vitest run src/views/admin/hub/__tests__/settingsCatalog.test.ts src/router/__tests__/settingsHubRoutes.test.ts
npm run build
npx playwright test -c playwright.monitor.config.ts
```
Expected: 监控单测全绿；旧后端日志/MCP 路由测试全绿；前端设置测试与 `npm run build` 通过；E2E 全绿。记录实际输出并在提交说明中贴出。

- [ ] **Step 5: Commit**

```bash
cd /e/wsl/check/check-manage-monitor
git add playwright.monitor.config.ts e2e/monitor/system-monitor.spec.ts monitor/README.md docs/ops/system-monitor.md
git commit -m "test(monitor): 真实链路 E2E 与运维文档"
```

---

## Self-Review Checklist

- **Spec coverage:** 配置/安全 token、主机/进程/服务/PG/批任务/日志/runtime 采集、SQLite 历史/降采样、告警规则、总览布局、运行日志页迁移、旧 API 兼容 MCP、主后端 `/metrics/runtime`、测试与 E2E、文档均已映射到 Task 1–13。
- **No placeholders:** 每个任务均给出精确文件路径、接口签名、测试代码、实现代码/复制命令与可执行验收命令；实现时不得保留 `Task 4` 中明确标注需删除的死代码行。
- **Type consistency:** `MonitorConfig`/`StackConfig`/`Thresholds` 字段在 Task 1 定义，Task 6/9/10 使用；`MonitorStore` API 在 Task 3 定义，Task 9/10 使用；`MonitorService.sample_once/latest_overview/history` 在 Task 9 定义，Task 10 使用；`read_tail` 契约与旧模块一致；前端 DOM `data-test` 在 Task 11 定义并在 Task 13 E2E 使用。
- **Scope discipline:** 独立进程不依赖主后端；主后端仅新增只读 `/metrics/runtime` 并保留 `/ai/logs/*`；前端只移除旧运行日志页，不删后端 MCP 兼容路由。

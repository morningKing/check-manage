# -*- coding: utf-8 -*-
"""外部 MCP 请求头凭据托管：配置校验 / 刷新脚本 / 热生效。

场景：管理员登记的个人 MCP 用请求头携带会过期的凭据（如 Authorization）。
凭据失效有两种形态，平台的应对不同——

* **连接中途失效**：上游对 tools/call 回 401，错误原文会作为工具错误回到模型。
  模型调用内置工具 mcp_credential_refresh → 这里跑脚本取新值 → 写回 headers →
  运行时推送给 OpenCode → 模型下一步重试即用新连接。
* **连接期已失效**：该服务的工具根本不在模型的工具列表里，模型无从识别。
  只能由平台兜底：回合开始前把工作区配置与库里的当前值对齐，并按间隔定时刷新。

OpenCode 1.19.3 的行为边界由 e2e/manual/mcp-credential-probe/probe.py 实测确立，
下面三条直接约束实现（详见该目录 README）：

1. 配置按工作区目录缓存：只改 opencode.json 不会生效，必须 `POST /mcp`
   （add）运行时推送；改文件是为了 dispose/重启后的持久性，两步成对做。
2. 推送会关闭旧连接。某一步的工具在步首已绑定旧连接，推送若落在该步的模型
   请求期间，本步调用会得到 Not connected。⇒ 推送只发生在**回合边界**（回合前
   对齐）或**刷新工具调用内**；定时兜底只更新库，绝不向运行中的会话推送。
3. 远程服务默认会挂 OAuth 处理器，连接期失效显示成 needs_auth。托管凭据的服务
   写入 `oauth: false`，让失效如实显示为 failed。

脚本的 stdout 就是密钥：任何日志、接口返回、操作日志都只出现脱敏值。
"""
import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import sys
import threading
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from urllib.parse import urlsplit

import requests

logger = logging.getLogger(__name__)

# 冷却窗口：窗口内再次触发不重复跑脚本（脚本可能每次签发新 token 并让旧值失效）
COOLDOWN_SEC = 60
_PROBE_TIMEOUT_SEC = 5
_MAX_OUTPUT = 64 * 1024
_MAX_VALUE = 4096
_NO_WINDOW = 0x08000000 if sys.platform == 'win32' else 0   # CREATE_NO_WINDOW

RUNTIME_KEYS = ('expiresAt', 'version', 'lastRefreshAt', 'lastRefreshBy',
                'lastStatus', 'lastError', 'lastCheckAt')
_HEADER_RE = re.compile(r'^[A-Za-z0-9-]{1,100}$')
TRIGGERS = ('probe', 'expire', 'always')

_locks: dict = {}
_locks_guard = threading.Lock()


class McpCredentialError(ValueError):
    """凭据配置非法或刷新失败。message 面向管理员/模型，不含密钥。"""


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(dt: datetime) -> str:
    return dt.isoformat()


def _parse_iso(value):
    try:
        parsed = datetime.fromisoformat(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


@contextmanager
def _server_lock(server_id: str, wait_sec: float = 30):
    """同一服务同一时刻只跑一个刷新。等不到锁 = 另一次刷新在跑，等它结束后
    调用方会落在冷却窗口里直接复用它的结果。"""
    with _locks_guard:
        lock = _locks.setdefault(server_id, threading.Lock())
    if not lock.acquire(timeout=wait_sec):
        raise McpCredentialError('该服务的凭据刷新正在进行，请稍后重试')
    try:
        yield
    finally:
        lock.release()


def fresh_runtime() -> dict:
    """运行态初始值（随配置一起入库，由平台维护，接口入参不可改写）。"""
    return {'expiresAt': None, 'version': 0, 'lastRefreshAt': None, 'lastRefreshBy': None,
            'lastStatus': None, 'lastError': None, 'lastCheckAt': None}


def _int(spec: dict, key: str, default, lo: int, hi: int) -> int:
    if spec.get(key) is None:
        return default
    value = spec[key]
    if isinstance(value, bool) or not isinstance(value, int) or not lo <= value <= hi:
        raise McpCredentialError(f'{key} 必须是 {lo}–{hi} 的整数')
    return value


def _reject_unknown(spec: dict, allowed, where: str) -> None:
    unknown = sorted(set(spec) - set(allowed))
    if unknown:
        raise McpCredentialError(f'{where} 含不支持的键: {", ".join(unknown)}')


def _normalize_refresh(refresh) -> dict:
    if not isinstance(refresh, dict):
        raise McpCredentialError('refresh 必填，且必须是对象')
    _reject_unknown(refresh, {'type', 'command', 'cwd', 'timeoutSec', 'extract'}, 'refresh')
    if refresh.get('type') != 'command':
        raise McpCredentialError('刷新方式目前只支持 type=command（脚本输出新值）')
    command = refresh.get('command')
    if (not isinstance(command, list) or not command
            or not all(isinstance(c, str) and c.strip() for c in command)):
        raise McpCredentialError('refresh.command 必须是非空的参数数组（不经 shell）')
    out = {'type': 'command', 'command': [c.strip() for c in command]}
    cwd = refresh.get('cwd')
    if cwd:
        if not isinstance(cwd, str) or len(cwd) > 500 or '\x00' in cwd:
            raise McpCredentialError('refresh.cwd 非法')
        out['cwd'] = cwd.strip()
    out['timeoutSec'] = _int(refresh, 'timeoutSec', 60, 1, 300)
    extract = refresh.get('extract') or 'trim'
    if extract not in ('trim', 'last_line') and not (
            isinstance(extract, str) and extract.startswith('json:') and len(extract) > 5):
        raise McpCredentialError('refresh.extract 只支持 trim / last_line / json:<路径>')
    out['extract'] = extract
    return out


def normalize_credential(spec, *, server_type: str = 'remote') -> dict:
    """校验并补全管理员提交的凭据配置；None/空对象 → {}（未启用）。

    运行态键（version/lastRefreshAt/…）由平台维护，入参里出现即丢弃。
    """
    if spec is None:
        return {}
    if not isinstance(spec, dict):
        raise McpCredentialError('credential 必须是对象')
    spec = {k: v for k, v in spec.items() if k not in RUNTIME_KEYS}
    if not spec:
        return {}
    if server_type != 'remote':
        raise McpCredentialError('凭据托管目前只支持 remote 服务的请求头')
    _reject_unknown(spec, {'header', 'prefix', 'refresh', 'trigger', 'ttlMinutes', 'autoRefresh'},
                    'credential')

    header = spec.get('header')
    if not isinstance(header, str) or not _HEADER_RE.match(header.strip()):
        raise McpCredentialError('header 必填，且只能是字母、数字与连字符')
    out = {'header': header.strip()}

    prefix = spec.get('prefix') or ''
    if not isinstance(prefix, str) or len(prefix) > 200 or '\n' in prefix or '\r' in prefix:
        raise McpCredentialError('prefix 必须是不含换行的短字符串')
    if prefix:
        out['prefix'] = prefix
    out['refresh'] = _normalize_refresh(spec.get('refresh'))

    trigger = spec.get('trigger') or 'probe'
    if trigger not in TRIGGERS:
        raise McpCredentialError(f'trigger 只支持 {" / ".join(TRIGGERS)}')
    out['trigger'] = trigger
    ttl = _int(spec, 'ttlMinutes', 0, 0, 525600)
    if trigger == 'expire' and ttl <= 0:
        raise McpCredentialError('trigger=expire 需要 ttlMinutes > 0')
    if ttl:
        out['ttlMinutes'] = ttl

    auto = spec.get('autoRefresh') or {}
    if not isinstance(auto, dict):
        raise McpCredentialError('autoRefresh 必须是对象')
    _reject_unknown(auto, {'enabled', 'intervalMinutes', 'leadMinutes'}, 'autoRefresh')
    auto_out = {'enabled': bool(auto.get('enabled', False)),
                'intervalMinutes': _int(auto, 'intervalMinutes', 10, 1, 1440),
                'leadMinutes': _int(auto, 'leadMinutes', 5, 0, 1440)}
    if ttl and auto_out['leadMinutes'] >= ttl:
        raise McpCredentialError('autoRefresh.leadMinutes 必须小于 ttlMinutes')
    out['autoRefresh'] = auto_out

    out.update(fresh_runtime())
    return out


# ---------------------------------------------------------------- 脚本与探测
def mask_secret(value) -> str:
    """接口返回、操作日志里只允许出现脱敏值。"""
    value = value or ''
    return '****' + value[-4:] if len(value) > 4 else '****'


def extract_value(stdout: str, extract: str) -> str:
    """从脚本输出取出新值。新值必须是单行、不含控制字符（它会被原样放进请求头）。"""
    if extract == 'last_line':
        lines = [line.strip() for line in stdout.splitlines() if line.strip()]
        value = lines[-1] if lines else ''
    elif extract.startswith('json:'):
        try:
            data = json.loads(stdout)
        except ValueError:
            raise McpCredentialError('刷新脚本的输出不是合法 JSON') from None
        path = extract[5:]
        for part in path.split('.'):
            if isinstance(data, dict) and part in data:
                data = data[part]
            else:
                raise McpCredentialError(f'刷新脚本的输出里找不到 {path}') from None
        value = '' if data is None else str(data)
    else:
        value = stdout.strip()
    if not value:
        raise McpCredentialError('刷新脚本没有输出新值')
    if len(value) > _MAX_VALUE or any(ord(ch) < 0x20 or ch == '\x7f' for ch in value):
        raise McpCredentialError('刷新脚本的输出必须是单行且不含控制字符')
    return value


def run_refresh_script(refresh: dict) -> str:
    """执行刷新脚本并返回新值。argv 数组直接执行、不经 shell，带超时。

    stdout 就是密钥：任何路径都不记录它。失败信息只带退出码与 stderr 尾部
    （stderr 是脚本自己的诊断通道；成功路径的 stdout 从不进日志）。
    """
    argv = [str(c) for c in refresh.get('command') or []]
    timeout = int(refresh.get('timeoutSec') or 60)
    popen_kwargs = {'creationflags': _NO_WINDOW} if sys.platform == 'win32' else {}
    try:
        proc = subprocess.run(
            argv, capture_output=True, text=True, encoding='utf-8', errors='replace',
            timeout=timeout, cwd=refresh.get('cwd') or None, shell=False, **popen_kwargs)
    except subprocess.TimeoutExpired as e:
        raise McpCredentialError(f'刷新脚本超时（{timeout}s），已终止') from e
    except OSError as e:
        raise McpCredentialError(f'刷新脚本无法启动：{e.strerror or e}') from e
    if len(proc.stdout or '') > _MAX_OUTPUT:
        raise McpCredentialError('刷新脚本的输出过长')
    if proc.returncode != 0:
        tail = (proc.stderr or '').strip()[-200:]
        raise McpCredentialError(f'刷新脚本退出码 {proc.returncode}' + (f'：{tail}' if tail else ''))
    return extract_value(proc.stdout or '', refresh.get('extract') or 'trim')


_PROBE_SCHEMES = ('http', 'https')


def _allow_private_targets() -> bool:
    return (os.environ.get('AI_MCP_PROBE_ALLOW_PRIVATE') or '').strip().lower() in ('1', 'true', 'yes')


def probe_target_allowed(url: str) -> tuple[bool, str]:
    """探测目标的边界校验（服务端请求只打管理员登记的 MCP 地址）。

    只允许 http/https、禁止 userinfo；域名解析后逐个地址拒绝环回 / 链路本地 /
    未指定 / 保留 / 组播地址。私网与环回目标默认也拒绝——内网或本机的 MCP 需要
    探测时由部署方显式放开（AI_MCP_PROBE_ALLOW_PRIVATE=1），或改用 expire /
    always 触发方式（不探测）。返回 (是否放行, 原因)。
    """
    parts = urlsplit(url)
    if parts.scheme not in _PROBE_SCHEMES:
        return False, 'MCP 地址只支持 http/https'
    host = parts.hostname
    if not host or parts.username or parts.password:
        return False, 'MCP 地址缺少主机名或携带了 userinfo'
    try:
        addrinfos = socket.getaddrinfo(host, None, proto=socket.IPPROTO_TCP)
    except OSError as e:
        return False, f'MCP 地址无法解析：{type(e).__name__}'
    allow_private = _allow_private_targets()
    for info in addrinfos:
        ip = ipaddress.ip_address(info[4][0])
        if (ip.is_link_local or ip.is_unspecified or ip.is_reserved
                or ip.is_multicast or (isinstance(ip, ipaddress.IPv6Address) and ip.is_site_local)):
            return False, 'MCP 地址解析到链路本地/保留地址，拒绝探测'
        if (ip.is_loopback or ip.is_private) and not allow_private:
            return False, 'MCP 地址解析到环回/私网地址，默认拒绝探测（AI_MCP_PROBE_ALLOW_PRIVATE=1 放开）'
    return True, ''


def probe_credential(server: dict) -> str:
    """用当前请求头对上游做一次 MCP initialize。

    返回 ok / unauthorized（401、403）/ error:<原因>。只有 unauthorized 才算凭据
    失效——上游不可达或报别的错时不该去跑刷新脚本。不跟随重定向。
    """
    url = server['url']
    allowed, reason = probe_target_allowed(url)
    if not allowed:
        return f'error:{reason}'
    headers = {'content-type': 'application/json',
               'accept': 'application/json, text/event-stream',
               **{str(k): str(v) for k, v in (server.get('headers') or {}).items()}}
    body = {'jsonrpc': '2.0', 'id': 1, 'method': 'initialize',
            'params': {'protocolVersion': '2025-06-18', 'capabilities': {},
                       'clientInfo': {'name': 'check-manage-credential-probe', 'version': '1'}}}
    try:
        resp = requests.post(url, json=body, headers=headers,
                             timeout=_PROBE_TIMEOUT_SEC, allow_redirects=False)
    except requests.RequestException as e:
        return f'error:{type(e).__name__}'
    if resp.status_code in (401, 403):
        return 'unauthorized'
    if 200 <= resp.status_code < 300:
        return 'ok'
    return f'error:http {resp.status_code}'


def needs_refresh(server: dict) -> bool:
    """定时兜底的判定。已知过期时间且进入提前量时一律刷新；否则按触发方式：
    expire（没有过期时间就先刷一次取得）/ always（每次都跑，值没变则不动）/
    probe（探测到 unauthorized 才跑）。"""
    cred = server.get('credential') or {}
    if not cred:
        return False
    trigger = cred.get('trigger') or 'probe'
    lead = timedelta(minutes=(cred.get('autoRefresh') or {}).get('leadMinutes') or 0)
    expires = _parse_iso(cred.get('expiresAt'))
    if trigger == 'expire':
        return expires is None or _now() >= expires - lead
    if expires is not None and _now() >= expires - lead:
        return True
    if trigger == 'always':
        return True
    return probe_credential(server) == 'unauthorized'


# ---------------------------------------------------------------- 刷新
def _header_value(cred: dict, value: str) -> str:
    """前缀 + 脚本输出。无论新值从哪条路径来，写回请求头前都再校验一次形态：
    单行、不含控制字符（前缀也参与校验，防配置里混入换行）。"""
    value = (cred.get('prefix') or '') + value
    if not value or len(value) > _MAX_VALUE + 200 or any(ord(ch) < 0x20 or ch == '\x7f' for ch in value):
        raise McpCredentialError('新的请求头值必须是单行且不含控制字符')
    return value


def _header_key(headers: dict, header: str) -> str:
    """请求头名大小写不敏感：沿用库里已有的写法，避免写出两个只在大小写不同的键。"""
    for key in headers:
        if key.lower() == header.lower():
            return key
    return header


def _summary(server: dict, status: str, header_value: str = None) -> dict:
    cred = server.get('credential') or {}
    headers = server.get('headers') or {}
    if header_value is None:
        header_value = headers.get(_header_key(headers, cred.get('header') or ''))
    return {
        'id': server['id'], 'name': server['name'], 'status': status,
        'header': cred.get('header'), 'headerValue': mask_secret(header_value),
        'version': cred.get('version') or 0, 'expiresAt': cred.get('expiresAt'),
        'lastRefreshAt': cred.get('lastRefreshAt'), 'lastRefreshBy': cred.get('lastRefreshBy'),
    }


def _store(server: dict, cred: dict, new_value: str, by: str) -> dict:
    """把新值写进 headers，更新运行态。值没变 → 版本不动。返回更新后的服务行。"""
    from db import get_db
    from utils.operation_log import log_operation
    headers = dict(server.get('headers') or {})
    key = _header_key(headers, cred['header'])
    changed = headers.get(key) != new_value
    headers[key] = new_value
    now = _now()
    updated = dict(cred)
    updated['version'] = (cred.get('version') or 0) + (1 if changed else 0)
    updated['lastRefreshAt'] = _iso(now)
    updated['lastRefreshBy'] = by
    updated['lastStatus'] = 'ok'
    updated['lastError'] = None
    if changed and cred.get('ttlMinutes'):
        updated['expiresAt'] = _iso(now + timedelta(minutes=int(cred['ttlMinutes'])))
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_mcp_servers "
                "SET headers = %s::jsonb, credential = %s::jsonb, updated_at = NOW() "
                "WHERE id = %s",
                (json.dumps(headers), json.dumps(updated), server['id']))
        conn.commit()
    status = 'refreshed' if changed else 'unchanged'
    log_operation('update', 'ai_mcp_server_credential', server['id'], server['name'],
                  f'刷新外部 MCP「{server["name"]}」请求头凭据：{status}，'
                  f'v{updated["version"]}（{by}）')
    return {**server, 'headers': headers, 'credential': updated}


def _record_failure(server: dict, message: str) -> None:
    from db import get_db
    updated = dict(server.get('credential') or {})
    updated['lastStatus'] = 'failed'
    updated['lastError'] = message[:500]
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_mcp_servers SET credential = %s::jsonb, updated_at = NOW() "
                "WHERE id = %s",
                (json.dumps(updated), server['id']))
        conn.commit()


# ---------------------------------------------------------------- 热生效
def server_entry(server: dict):
    """utils.mcp_servers.server_entry 的惰性转发（避免模块级循环导入）。"""
    from utils.mcp_servers import server_entry as _entry
    return _entry(server)


def _session_row(session_id: str):
    from psycopg2.extras import RealDictCursor
    from db import get_db
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT id, workspace_path FROM ai_chat_sessions WHERE id = %s",
                        (session_id,))
            row = cur.fetchone()
    return dict(row) if row else None


def _session_client(session_id: str):
    """会话绑定栈的 OpenCode 客户端（与 routes/ai_chat._oc_client 同一取法）。"""
    from utils.runtime.registry import client_for_session
    return client_for_session(session_id)


def _read_workspace_config(workspace_path: str):
    path = Path(workspace_path) / 'opencode.json'
    try:
        cfg = json.loads(path.read_text(encoding='utf-8'))
    except (OSError, ValueError):
        return None
    return cfg if isinstance(cfg, dict) else None


def _rewrite_workspace_entry(workspace_path: str, name: str, entry: dict) -> bool:
    """改写工作区 opencode.json 里该服务的条目，保留其余键。返回是否真的写了
    （文件不存在/损坏/已一致 → False）。只改文件不会让运行中的会话生效，
    它保证的是实例重建、serve 重启之后读到的是新值。"""
    path = Path(workspace_path) / 'opencode.json'
    cfg = _read_workspace_config(workspace_path)
    if cfg is None:
        return False
    mcp = cfg.get('mcp') if isinstance(cfg.get('mcp'), dict) else {}
    if mcp.get(name) == entry:
        return False
    mcp[name] = entry
    cfg['mcp'] = mcp
    path.write_text(json.dumps(cfg, ensure_ascii=False, indent=2), encoding='utf-8')
    return True


def push_session_entry(session_id: str, server: dict) -> dict:
    """让某会话立即用上该服务的当前配置：改写工作区文件（持久）+ 运行时推送
    （立即连接并替换旧客户端）成对执行。只允许在回合边界或工具调用内调用。

    返回 {'pushed', 'status', 'error'}；推送失败时文件已更新，返回 pushed=False。
    """
    entry = server_entry(server)
    if not entry:
        return {'pushed': False, 'status': None, 'error': '服务已停用'}
    row = _session_row(session_id) or {}
    workspace_path = row.get('workspace_path')
    if not workspace_path:
        return {'pushed': False, 'status': None, 'error': '会话工作区不存在'}
    _rewrite_workspace_entry(workspace_path, server['name'], entry)
    try:
        status = _session_client(session_id).push_mcp(workspace_path, server['name'], entry)
    except Exception as e:                       # noqa: BLE001 —— 旁路，任何失败都不能外抛
        logger.warning('mcp credential runtime push failed session=%s server=%s: %s: %s '
                       '(workspace file updated; takes effect after instance reload)',
                       session_id, server['name'], type(e).__name__, e)
        return {'pushed': False, 'status': None, 'error': type(e).__name__}
    logger.info('mcp credential pushed session=%s server=%s status=%s',
                session_id, server['name'], status.get('status'))
    return {'pushed': True, 'status': status.get('status'), 'error': status.get('error')}


def ensure_session_mcp_fresh(session_id: str, workspace_path: str) -> list:
    """回合开始前，把工作区里「托管凭据的服务」条目与库里的当前值对齐。

    任意一个会话都可能在上一次刷新之后才轮到发言：文件与库里不一致就成对地
    改文件 + 推送。只动工作区里已有的托管服务（不为新增服务改写存量工作区，
    也不碰非托管服务）。这是发送路径上的旁路——任何失败只记日志，绝不外抛。
    返回对齐过的服务名。
    """
    try:
        from utils.mcp_servers import list_servers
        cfg = _read_workspace_config(workspace_path)
        if cfg is None:
            return []
        mcp = cfg.get('mcp') if isinstance(cfg.get('mcp'), dict) else {}
        aligned, client = [], None
        for server in list_servers():
            if not server['enabled'] or not server.get('credential'):
                continue
            name = server['name']
            if name not in mcp:
                continue
            entry = server_entry(server)
            if mcp.get(name) == entry:
                continue
            _rewrite_workspace_entry(workspace_path, name, entry)
            if client is None:
                client = _session_client(session_id)
            try:
                status = client.push_mcp(workspace_path, name, entry)
                logger.info('mcp credential aligned session=%s server=%s status=%s',
                            session_id, name, status.get('status'))
            except Exception as e:               # noqa: BLE001 —— 文件已更新，下次重建生效
                logger.warning('mcp credential align push failed session=%s server=%s: '
                               '%s: %s', session_id, name, type(e).__name__, e)
            aligned.append(name)
        return aligned
    except Exception:                           # noqa: BLE001
        logger.warning('ensure_session_mcp_fresh failed session=%s', session_id, exc_info=True)
        return []


def refresh_credential(server_id: str, *, by: str, force: bool = False,
                       dry_run: bool = False, session_id: str = None) -> dict:
    """跑刷新脚本并把新值写回该服务的请求头。

    返回摘要（headerValue 只有脱敏值）。status：
      refreshed  值变了，版本 +1
      unchanged  脚本给出的就是当前值
      cooldown   冷却窗口内不重复跑脚本，直接复用刚刷新的结果
      dry-run    只试跑脚本、不落库（管理员配置时的「测试脚本」）

    传 session_id（模型在会话里触发）时，无论哪种 status 都把该服务的当前配置
    推送给这个会话——模型是因为鉴权失败才来的，即使值没变也需要重连。
    """
    from utils.mcp_servers import get_server
    server = get_server(server_id)
    if not server:
        raise McpCredentialError('外部 MCP 服务不存在')
    cred = server.get('credential') or {}
    if not cred:
        raise McpCredentialError('该服务未配置凭据托管')
    if dry_run:
        value = run_refresh_script(cred.get('refresh') or {})
        return _summary(server, 'dry-run', _header_value(cred, value))

    wait_sec = int((cred.get('refresh') or {}).get('timeoutSec') or 60) + 10
    with _server_lock(server_id, wait_sec):
        server = get_server(server_id)              # 锁内重读：等锁期间可能已被别人刷新
        cred = server.get('credential') or {}
        last = _parse_iso(cred.get('lastRefreshAt'))
        if not force and last is not None and (_now() - last).total_seconds() < COOLDOWN_SEC:
            result, current = _summary(server, 'cooldown'), server
        else:
            try:
                value = run_refresh_script(cred.get('refresh') or {})
                new_value = _header_value(cred, value)
            except McpCredentialError as e:
                _record_failure(server, str(e))
                raise
            current = _store(server, cred, new_value, by)
            changed = current['credential']['version'] != (cred.get('version') or 0)
            result = _summary(current, 'refreshed' if changed else 'unchanged', new_value)
    if session_id:
        result['session'] = push_session_entry(session_id, current)
    return result

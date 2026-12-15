"""External MCP servers: CRUD + the OpenCode `mcp` config they contribute.

An admin registers external MCP servers (remote URL or local command); every
AI-chat session's opencode.json then gets them merged in alongside the platform's
own MCP server, so OpenCode can reach those tools. The platform stays the only
writer of opencode.json — this module just supplies the extra config.
"""
import uuid

from psycopg2.extras import RealDictCursor

from db import get_db
from utils.mcp_credentials import McpCredentialError, RUNTIME_KEYS, normalize_credential


class McpServerError(ValueError):
    """Invalid MCP server definition (bad type, missing url/command, dup name)."""


VALID_TYPES = ('remote', 'local')

# opencode.json 注入名（对外单一呈现名）。改名会破坏存量会话工作区，勿动。
INTERNAL_MCP_NAME = 'check-manage'


def _credential_for(credential, server_type, previous=None):
    """校验凭据配置；None = 未提交该键（沿用旧值），{} = 取消托管。

    同一 header 的运行态（版本 / 上次刷新时间）在改配置时保留；换了 header
    则重新计数。"""
    try:
        cred = normalize_credential(credential, server_type=server_type)
    except McpCredentialError as e:
        raise McpServerError(str(e)) from e
    if cred and previous and previous.get('header') == cred['header']:
        for key in RUNTIME_KEYS:
            if previous.get(key) is not None:
                cred[key] = previous[key]
    return cred


def _normalize(*, name, type, url, command, headers, environment, enabled, credential=None):
    name = (name or '').strip()
    if not name:
        raise McpServerError('name is required')
    type = (type or 'remote').strip()
    if type not in VALID_TYPES:
        raise McpServerError("type must be 'remote' or 'local'")
    url = (url or '').strip()
    command = command or []
    headers = headers or {}
    environment = environment or {}
    if not isinstance(command, list):
        raise McpServerError('command must be a list of strings')
    if not isinstance(headers, dict) or not isinstance(environment, dict):
        raise McpServerError('headers/environment must be objects')
    if type == 'remote' and not url:
        raise McpServerError('remote MCP requires a url')
    if type == 'local' and not [c for c in command if str(c).strip()]:
        raise McpServerError('local MCP requires a command')
    return {
        'name': name, 'type': type, 'url': url,
        'command': [str(c) for c in command],
        'headers': {str(k): str(v) for k, v in headers.items()},
        'environment': {str(k): str(v) for k, v in environment.items()},
        'enabled': bool(enabled),
        'credential': _credential_for(credential, type),
    }


def list_servers():
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM ai_mcp_servers ORDER BY created_at")
            return [dict(r) for r in cur.fetchall()]


def get_server(server_id):
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT * FROM ai_mcp_servers WHERE id = %s", (server_id,))
            row = cur.fetchone()
            return dict(row) if row else None


def create_server(*, name, type='remote', url='', command=None,
                  headers=None, environment=None, enabled=True, credential=None):
    data = _normalize(name=name, type=type, url=url, command=command,
                      headers=headers, environment=environment, enabled=enabled,
                      credential=credential)
    server_id = str(uuid.uuid4())
    import json as _json
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT 1 FROM ai_mcp_servers WHERE name = %s", (data['name'],))
            if cur.fetchone():
                raise McpServerError(f"an MCP server named '{data['name']}' already exists")
            cur.execute(
                "INSERT INTO ai_mcp_servers "
                "  (id, name, type, url, command, headers, environment, enabled, credential) "
                "VALUES (%s, %s, %s, %s, %s::jsonb, %s::jsonb, %s::jsonb, %s, %s::jsonb) RETURNING *",
                (server_id, data['name'], data['type'], data['url'],
                 _json.dumps(data['command']), _json.dumps(data['headers']),
                 _json.dumps(data['environment']), data['enabled'],
                 _json.dumps(data['credential'])),
            )
            row = dict(cur.fetchone())
        conn.commit()
    return row


def update_server(server_id, *, name, type='remote', url='', command=None,
                  headers=None, environment=None, enabled=True, credential=None):
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT credential FROM ai_mcp_servers WHERE id = %s", (server_id,))
            existing = cur.fetchone()
            previous = (dict(existing).get('credential') if existing else None) or {}
    data = _normalize(name=name, type=type, url=url, command=command,
                      headers=headers, environment=environment, enabled=enabled,
                      credential=previous if credential is None else credential)
    import json as _json
    with get_db() as conn:
        with conn.cursor(cursor_factory=RealDictCursor) as cur:
            cur.execute("SELECT 1 FROM ai_mcp_servers WHERE name = %s AND id <> %s",
                        (data['name'], server_id))
            if cur.fetchone():
                raise McpServerError(f"an MCP server named '{data['name']}' already exists")
            cur.execute(
                "UPDATE ai_mcp_servers SET name=%s, type=%s, url=%s, command=%s::jsonb, "
                "  headers=%s::jsonb, environment=%s::jsonb, enabled=%s, credential=%s::jsonb, "
                "  updated_at=NOW() WHERE id=%s RETURNING *",
                (data['name'], data['type'], data['url'], _json.dumps(data['command']),
                 _json.dumps(data['headers']), _json.dumps(data['environment']),
                 data['enabled'], _json.dumps(data['credential']), server_id),
            )
            row = cur.fetchone()
        conn.commit()
    return dict(row) if row else None


def delete_server(server_id):
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute("DELETE FROM ai_mcp_servers WHERE id = %s", (server_id,))
            deleted = cur.rowcount
        conn.commit()
    return deleted > 0


def server_entry(s: dict):
    """One external server's OpenCode `mcp` entry, or None when disabled.

    唯一形态来源：建会话写 opencode.json（enabled_mcp_config）与凭据刷新后的
    运行时推送（utils.mcp_credentials）都从这里取，两条路径不会写出两种条目。
    """
    if not s['enabled']:
        return None
    if s['type'] == 'local':
        entry = {'type': 'local', 'command': list(s['command'] or []), 'enabled': True}
        if s['environment']:
            entry['environment'] = dict(s['environment'])
        return entry
    entry = {'type': 'remote', 'url': s['url'], 'enabled': True}
    if s['headers']:
        entry['headers'] = dict(s['headers'])
    # 托管凭据的服务关闭 OpenCode 自带的 OAuth 处理器：否则连接期失效
    # 显示成 needs_auth（像是需要 OAuth 登录），掩盖真实原因。
    if s.get('credential'):
        entry['oauth'] = False
    return entry


def enabled_mcp_config(reserved_names=()):
    """Return the OpenCode `mcp` map for all ENABLED external servers, ready to
    merge into opencode.json. Entries whose name collides with a reserved name
    (e.g. the platform's own MCP) are skipped so they can't shadow it."""
    reserved = set(reserved_names)
    out = {}
    for s in list_servers():
        if s['name'] in reserved:
            continue
        entry = server_entry(s)
        if entry is not None:
            out[s['name']] = entry
    return out


def internal_mcp_enabled() -> bool:
    """Whether the platform's own (internal) check-manage MCP server should be
    written into NEW/reset session workspaces' opencode.json. Admin-toggled from
    AI settings; existing workspaces are never rewritten, same as external MCP
    changes. Degrades to True on any DB problem — the internal MCP is what
    powers data queries / memory tools / trace analysis, so failing OPEN is the
    safe direction."""
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute("SELECT mcp_internal_enabled FROM ai_settings WHERE id = 1")
            row = cur.fetchone()
        return bool(row[0]) if row else True
    except Exception:
        return True


def set_internal_mcp_enabled(enabled: bool) -> bool:
    """Persist the internal MCP toggle. Returns the resulting state."""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE ai_settings SET mcp_internal_enabled = %s, updated_at = NOW() "
            "WHERE id = 1 RETURNING mcp_internal_enabled",
            (bool(enabled),),
        )
        row = cur.fetchone()
        conn.commit()
    return bool(row[0]) if row else bool(enabled)

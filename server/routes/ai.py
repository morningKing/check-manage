"""AI natural-language query route.

POST /ai/query  — translates a natural-language question to a MongoDB-style
filter JSON without executing the query itself.

GET  /ai/settings — retrieve AI configuration (api_key masked).
PUT  /ai/settings — update AI configuration.
"""

from flask import Blueprint, request, jsonify, g
from db import get_db
from auth import login_required, require_permission
from utils.ai_query import nl_to_mongo_filter, get_ai_settings, update_ai_settings
from utils.operation_log import log_operation
from utils.memory_registry import (
    unavailable_reason, list_memories, delete_memory, add_memory_text,
)
from utils.memory import reset_memory_singleton   # AI 配置页保存后重建 mem0 单例
from utils.mongo_query import translate as mongo_translate, remap_labels, MongoQueryError
from utils.mcp_servers import (
    list_servers, get_server, create_server, update_server, delete_server,
    McpServerError, internal_mcp_enabled, set_internal_mcp_enabled,
    INTERNAL_MCP_NAME,
)
from utils import mcp_credentials
from utils.mcp_credentials import McpCredentialError
from utils.mcp_tool_rules import (
    list_tool_governance, replace_tool_rules, ToolRulesError,
)

ai_bp = Blueprint('ai', __name__, url_prefix='/ai')


@ai_bp.route('/query', methods=['POST'])
@login_required
def ai_query():
    body = request.get_json(force=True)
    collection = body.get('collection', '').strip()
    question = body.get('question', '').strip()

    if not collection or not question:
        return jsonify({'error': 'collection 和 question 不能为空'}), 400

    # Fetch field schema from page_configs
    page_id = f'page-{collection}'
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT fields FROM page_configs WHERE id = %s', (page_id,))
        row = cur.fetchone()

    if not row or not row[0]:
        return jsonify({'error': f'未找到页面配置: {collection}'}), 404

    fields = row[0]

    # Call LLM to translate NL → filter
    try:
        raw_filter = nl_to_mongo_filter(question, fields, collection)
    except RuntimeError as e:
        status = 503 if 'API Key' in str(e) else 500
        return jsonify({'error': str(e)}), status

    # Safety fallback: remap any Chinese labels the LLM may have used
    safe_filter = remap_labels(raw_filter, fields)

    # Validate filter syntax via mongo_translate (dry run)
    try:
        mongo_translate(safe_filter)
    except MongoQueryError as e:
        return jsonify({'error': f'AI 生成的查询语法无效: {e}', 'raw_filter': safe_filter}), 422

    return jsonify({'filter': safe_filter})


@ai_bp.route('/settings', methods=['GET'])
@require_permission('admin.ai_settings')
def get_settings():
    """获取 AI 配置（api_key 掩码处理）"""
    settings = get_ai_settings()
    # Mask api_key: show only last 4 chars
    key = settings.get('apiKey', '')
    if len(key) > 4:
        settings['apiKey'] = '*' * (len(key) - 4) + key[-4:]
    return jsonify(settings)


@ai_bp.route('/settings', methods=['PUT'])
@require_permission('admin.ai_settings')
def put_settings():
    """更新 AI 配置"""
    body = request.get_json(force=True)
    # current 提前取：记忆字段（2026-11-23 迁往「记忆管理」页）不再出现在
    # 本页载荷里，缺省一律回填当前值——保存模型页绝不能误重置记忆配置。
    current = get_ai_settings()

    enabled = body.get('enabled', False)
    api_key = body.get('apiKey', '').strip()
    endpoint = body.get('endpoint', '').strip()
    model = body.get('model', '').strip()
    timeout = body.get('timeout', 30)
    max_tokens = body.get('maxTokens', 1024)

    if not endpoint:
        return jsonify({'error': 'API 端点不能为空'}), 400
    if not model:
        return jsonify({'error': '模型名称不能为空'}), 400
    if not isinstance(timeout, int) or timeout < 1:
        return jsonify({'error': '超时时间必须为正整数'}), 400
    if not isinstance(max_tokens, int) or max_tokens < 1:
        return jsonify({'error': 'max_tokens 必须为正整数'}), 400

    mem0_enabled = bool(body.get('mem0Enabled', current.get('mem0Enabled', False)))
    embedding_model = (body.get('embeddingModel')
                       or current.get('embeddingModel')
                       or 'text-embedding-v3').strip()
    default_chat_model = (body.get('defaultChatModel') or '').strip()

    max_batch_sessions = body.get('maxBatchSessions', 50)
    if not isinstance(max_batch_sessions, int) or isinstance(max_batch_sessions, bool)             or not (1 <= max_batch_sessions <= 10000):
        return jsonify({'error': '批任务子会话个数上限必须是 1-10000 的整数'}), 400

    # 嵌入模型提供方（2026-09-29）：api=原 API 端点 / ollama=本地 Ollama 服务。
    # 仅影响 mem0 记忆的 embedder；摘要 LLM 始终走原 API 端点。
    embedding_provider = (body.get('embeddingProvider')
                          or current.get('embeddingProvider') or 'api').strip()
    if embedding_provider not in ('api', 'ollama'):
        return jsonify({'error': "embeddingProvider 只能是 'api' 或 'ollama'"}), 400
    embedding_ollama_url = (body.get('embeddingOllamaUrl')
                            or current.get('embeddingOllamaUrl')
                            or 'http://localhost:11434').strip()
    if embedding_provider == 'ollama' and not embedding_ollama_url:
        return jsonify({'error': 'Ollama 服务地址不能为空'}), 400
    embedding_dims = body.get('embeddingDims', current.get('embeddingDims', 1024))
    if not isinstance(embedding_dims, int) or isinstance(embedding_dims, bool)             or not (64 <= embedding_dims <= 4096):
        return jsonify({'error': '向量维度必须是 64-4096 的整数'}), 400

    # If api_key is all-masked (unchanged from frontend), keep the old value
    if api_key and set(api_key[:-4]) == {'*'}:
        api_key = current['apiKey']

    settings = update_ai_settings(enabled, api_key, endpoint, model, timeout, max_tokens,
                                  mem0_enabled=mem0_enabled, embedding_model=embedding_model,
                                  default_chat_model=default_chat_model,
                                  max_batch_sessions=max_batch_sessions,
                                  embedding_provider=embedding_provider,
                                  embedding_ollama_url=embedding_ollama_url,
                                  embedding_dims=embedding_dims,
                                  # 记忆后端属记忆页管辖：模型页保存不得改写（回填当前值）
                                  memory_backend=current.get('memoryBackend') or 'mem0')
    reset_memory_singleton()
    # Mask before returning
    key = settings.get('apiKey', '')
    if len(key) > 4:
        settings['apiKey'] = '*' * (len(key) - 4) + key[-4:]
    log_operation('update', 'ai_settings', 'ai-settings', 'AI 配置',
                  f'更新 AI 配置(enabled={enabled}, model={model}, endpoint={endpoint}, '
                  f'mem0={mem0_enabled}, 批任务上限={max_batch_sessions};API Key 明文不记录)')
    return jsonify(settings)


@ai_bp.route('/memories', methods=['GET'])
@login_required
def list_my_memories():
    user = g.current_user
    return jsonify({'memories': list_memories(user['userId'])})


@ai_bp.route('/memories', methods=['POST'])
@login_required
def add_my_memory():
    user = g.current_user
    body = request.get_json(silent=True) or {}
    text = (body.get('text') or '').strip()
    verbatim = bool(body.get('verbatim'))
    if not text:
        return jsonify({'error': '内容不能为空'}), 400
    if len(text) > 2000:
        return jsonify({'error': '内容过长（上限 2000 字符）'}), 400
    reason = unavailable_reason()
    if reason:
        return jsonify({'error': reason,
                        'code': 'MEMORY_UNAVAILABLE'}), 409
    if not add_memory_text(user['userId'], text, infer=not verbatim):
        return jsonify({'error': '写入失败'}), 500
    return jsonify({'ok': True, 'memories': list_memories(user['userId'])})


@ai_bp.route('/memories/<memory_id>', methods=['DELETE'])
@login_required
def delete_my_memory(memory_id):
    user = g.current_user
    owned = {m.get('id') for m in list_memories(user['userId'])}
    if memory_id not in owned:
        return jsonify({'error': 'not found'}), 404
    delete_memory(memory_id)
    log_operation('delete', 'ai_memory', memory_id, memory_id,
                  f'删除用户长期记忆(user={user["userId"]})')
    return jsonify({'ok': True})


# --- External MCP servers (admin) ------------------------------------------
# Registered servers are merged into every AI-chat session's opencode.json so
# OpenCode can reach their tools, alongside the platform's own MCP.

def _mcp_payload(body):
    return {
        'name': body.get('name'),
        'type': body.get('type', 'remote'),
        'url': body.get('url', ''),
        'command': body.get('command') or [],
        'headers': body.get('headers') or {},
        'environment': body.get('environment') or {},
        'enabled': body.get('enabled', True),
        # 凭据托管配置：缺省（None）= 本次保存不改动它，{} = 取消托管
        'credential': body.get('credential'),
    }


@ai_bp.route('/mcp-servers', methods=['GET'])
@require_permission('admin.ai_settings')
def list_mcp_servers():
    from config import MCP_SERVER_URL
    return jsonify({
        'servers': list_servers(),
        # 平台内置 MCP 的管理视图：AI 设置页与外部服务同一张卡片里管理。
        'internal': {
            'name': INTERNAL_MCP_NAME,
            'url': MCP_SERVER_URL,
            'enabled': internal_mcp_enabled(),
        },
    })


@ai_bp.route('/mcp-servers/internal/health', methods=['GET'])
@require_permission('admin.ai_settings')
def internal_mcp_health():
    """Probe the internal MCP server's /health (the trace-analysis outage showed
    this endpoint was the operational blind spot: sessions kept failing with no
    config-level signal). Returns ok + latency, or ok=False with the error."""
    import time
    import urllib.request
    from config import MCP_SERVER_URL
    started = time.monotonic()
    try:
        with urllib.request.urlopen(f'{MCP_SERVER_URL}/health', timeout=3) as resp:
            body = resp.read().decode('utf-8', errors='replace')
            ok = resp.status == 200 and 'ok' in body
    except Exception as e:
        return jsonify({'ok': False, 'error': str(e), 'url': MCP_SERVER_URL}), 502
    latency_ms = int((time.monotonic() - started) * 1000)
    return jsonify({'ok': ok, 'latencyMs': latency_ms, 'url': MCP_SERVER_URL})


@ai_bp.route('/mcp-servers/internal', methods=['PUT'])
@require_permission('admin.ai_settings')
def update_internal_mcp():
    """Toggle the platform's own MCP server for NEW/reset session workspaces.
    Existing workspaces are never rewritten (same semantics as external MCP
    edits). Registered BEFORE the /<server_id> rules so 'internal' is not
    captured as an id."""
    body = request.get_json(silent=True) or {}
    enabled = set_internal_mcp_enabled(bool(body.get('enabled', True)))
    from config import MCP_SERVER_URL
    state_text = '启用' if enabled else '停用'
    log_operation('update', 'ai_mcp_internal', INTERNAL_MCP_NAME, '内置 MCP',
                  f'{state_text}内置 MCP Server({INTERNAL_MCP_NAME})')
    return jsonify({'enabled': enabled, 'name': INTERNAL_MCP_NAME, 'url': MCP_SERVER_URL})


@ai_bp.route('/mcp-servers', methods=['POST'])
@require_permission('admin.ai_settings')
def create_mcp_server():
    body = request.get_json(silent=True) or {}
    try:
        row = create_server(**_mcp_payload(body))
    except McpServerError as e:
        return jsonify({'error': str(e)}), 400
    log_operation('create', 'ai_mcp_server', row.get('id'), row.get('name'),
                  f'新增外部 MCP Server「{row.get("name")}」')
    return jsonify(row), 201


@ai_bp.route('/mcp-servers/<server_id>', methods=['PUT'])
@require_permission('admin.ai_settings')
def update_mcp_server(server_id):
    body = request.get_json(silent=True) or {}
    try:
        row = update_server(server_id, **_mcp_payload(body))
    except McpServerError as e:
        return jsonify({'error': str(e)}), 400
    if row is None:
        return jsonify({'error': 'not found'}), 404
    log_operation('update', 'ai_mcp_server', server_id, row.get('name'),
                  f'更新外部 MCP Server「{row.get("name")}」')
    return jsonify(row)


@ai_bp.route('/mcp-servers/<server_id>', methods=['DELETE'])
@require_permission('admin.ai_settings')
def delete_mcp_server(server_id):
    row = get_server(server_id)
    if not delete_server(server_id):
        return jsonify({'error': 'not found'}), 404
    log_operation('delete', 'ai_mcp_server', server_id,
                  (row or {}).get('name') if isinstance(row, dict) else server_id,
                  f'删除外部 MCP Server {server_id}')
    return jsonify({'ok': True})


@ai_bp.route('/mcp-servers/<server_id>/credential/refresh', methods=['POST'])
@require_permission('admin.ai_settings')
def refresh_mcp_server_credential(server_id):
    """跑该服务的凭据刷新脚本，把新值写回请求头。

    body: {dryRun?: bool, force?: bool, source?: 'user'|'llm', sessionId?: str}

    管理界面直接调用（source 缺省 = user）用于「立即刷新 / 测试脚本」；模型经
    内部转发触发时带 source=llm 与触发会话：刷新后把服务配置推送给该会话，
    模型下一步重试即用新连接。失败信息不含密钥（刷新服务已保证）。
    """
    body = request.get_json(silent=True) or {}
    source = str(body.get('source') or 'user').strip()
    if source not in ('user', 'llm'):
        return jsonify({'error': 'source 只支持 user / llm'}), 400
    session_id = body.get('sessionId')
    if session_id is not None and (not isinstance(session_id, str) or len(session_id) > 100):
        return jsonify({'error': 'sessionId 非法'}), 400
    try:
        result = mcp_credentials.refresh_credential(
            server_id, by=source, force=bool(body.get('force')),
            dry_run=bool(body.get('dryRun')), session_id=session_id)
    except McpCredentialError as e:
        return jsonify({'error': str(e)}), (404 if str(e) == '外部 MCP 服务不存在' else 400)
    return jsonify(result)


@ai_bp.route('/mcp-tools', methods=['GET'])
@require_permission('admin.ai_settings')
def list_mcp_tools():
    """工具治理视图：分组清单 + 角色×工具矩阵（spec §6）。数据来自快照表
    join 矩阵；mcp-server 未同步时 groups 为空（前端提示未同步）。"""
    return jsonify(list_tool_governance())


@ai_bp.route('/mcp-tool-rules', methods=['PUT'])
@require_permission('admin.ai_settings')
def update_mcp_tool_rules():
    """全量替换矩阵（即时生效：mcp-server TTL 3s 内传播，call 时拒绝）。"""
    body = request.get_json(silent=True) or {}
    try:
        result = replace_tool_rules(body.get('rules'))
    except ToolRulesError as e:
        return jsonify({'error': str(e)}), 400
    log_operation('update', 'ai_mcp_tool_rules', 'matrix', '工具治理矩阵',
                  f"{result['updated']} 项变更: {result['diff']}")
    return jsonify(result)

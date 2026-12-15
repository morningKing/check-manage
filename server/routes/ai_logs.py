"""运行日志查看端点（spec 2026-10-14-log-viewer-design §4）。

GET /ai/logs/tail?file=<逻辑名>&offset=&limit= —— 只读跟尾，文件白名单，
路径不接受用户输入；权限 admin.ai_chat_admin（日志含聊天内容与提示词）。
GET /ai/logs/files —— 可用日志清单（是否存在/大小），前端据此只渲染有内容的
日志页签，避免出现"永远等待产生"的死页签。

白名单只收**确实有写侧**的落盘日志（2026-12-05 清理）：
- chat           后端应用日志（utils/logging_setup，AI_CHAT_LOG_FILE 可覆写）
- serve          OpenCode serve stdout/stderr（proxy 与平台重启端点统一落点）
- proxy-backend  受管后端 stdout/stderr（proxy.py）
- proxy-mcp      受管 MCP stdout/stderr（proxy.py）
- proxy-se       智能写作 Node 服务 stdout/stderr（proxy.py）

历史遗留的 flask_stdout/flask_stderr/server.log/proxy-run.log 从未有代码写入、
proxy-opencode.log 已停用（serve 统一写 oc-serve.log），这些条目已从白名单移除
——此前它们在查看器里永远显示"暂无日志文件（等待产生）"，是本次报障的根因。
"""
import logging
import os

from flask import Blueprint, jsonify, request

from auth import require_permission
from utils.log_tail import DEFAULT_LIMIT, MAX_LIMIT, read_tail

log = logging.getLogger(__name__)

ai_logs_bp = Blueprint('ai_logs', __name__, url_prefix='/ai/logs')

# server/ 目录（routes/ 的上一级）——与 logging_setup / opencode_global 落盘同口径
_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def _chat_log_path() -> str:
    """chat 日志路径与写侧同源：尊重 logging_setup 的 AI_CHAT_LOG_FILE 覆写，
    否则默认 <server>/ai-chat.log——不读该变量会在操作员覆写路径后显示旧文件
    （恰好在最需要日志的排障场景下给出误导视图）。"""
    return os.environ.get('AI_CHAT_LOG_FILE') or os.path.join(
        _SERVER_DIR, 'ai-chat.log')


# 逻辑名 → (展示文件名, 落盘路径)。只列有真实写侧的日志。
LOG_FILES = {
    'chat': _chat_log_path(),
    'serve': os.path.join(_SERVER_DIR, 'oc-serve.log'),
    'proxy-backend': os.path.join(_SERVER_DIR, 'proxy-backend.log'),
    'proxy-mcp': os.path.join(_SERVER_DIR, 'proxy-mcp.log'),
    'proxy-se': os.path.join(_SERVER_DIR, 'proxy-se.log'),
    'proxy-openapi': os.path.join(_SERVER_DIR, 'proxy-openapi.log'),
}

LOG_LABELS = {
    'chat': 'ai-chat.log',
    'serve': 'oc-serve.log',
    'proxy-backend': 'proxy-backend.log',
    'proxy-mcp': 'proxy-mcp.log',
    'proxy-se': 'proxy-se.log',
    'proxy-openapi': 'proxy-openapi.log',
}


@ai_logs_bp.get('/files')
@require_permission('admin.ai_chat_admin')
def list_files():
    """可用日志清单：{files:[{name,label,exists,size}]}（按白名单固定顺序）。

    前端据此只渲染 exists && size>0 的页签；文件尚未产生时不出现在切换栏，
    避免"永远等待产生"的空页签。"""
    files = []
    for name, path in LOG_FILES.items():
        try:
            size = os.path.getsize(path)
            exists = True
        except OSError:
            size, exists = 0, False
        files.append({'name': name, 'label': LOG_LABELS.get(name, name),
                      'exists': exists, 'size': size})
    return jsonify({'files': files})


@ai_logs_bp.get('/tail')
@require_permission('admin.ai_chat_admin')
def tail():
    name = (request.args.get('file') or '').strip()
    if name not in LOG_FILES:
        return jsonify({'error': f"file 只支持 {' / '.join(LOG_FILES)}"}), 400
    try:
        offset = int(request.args.get('offset', -1))
        limit = int(request.args.get('limit', DEFAULT_LIMIT))
    except (TypeError, ValueError):
        return jsonify({'error': 'offset/limit 必须是整数'}), 400
    if offset < -1 or limit < 1 or limit > MAX_LIMIT:
        return jsonify({'error': f'offset≥-1；limit 1..{MAX_LIMIT}'}), 400
    try:
        result = read_tail(LOG_FILES[name], offset=offset, limit=limit)
    except Exception as e:  # noqa: BLE001 —— 读失败按不可用上报，留痕
        log.warning('log tail failed file=%s: %s', name, e)
        return jsonify({'error': '读取日志失败'}), 500
    result['file'] = name
    return jsonify(result), 200

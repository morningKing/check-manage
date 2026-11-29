"""运行日志查看端点（spec 2026-10-14-log-viewer-design §4）。

GET /ai/logs/tail?file=<逻辑名>&offset=&limit= —— 只读跟尾，文件白名单，
路径不接受用户输入；权限 admin.ai_chat_admin（日志含聊天内容与提示词）。
前端 1.5s 增量轮询消费；跟尾语义细节见 utils/log_tail.py。

白名单覆盖 server/ 下全部落盘日志：chat/serve 是活跃主文件（跟尾主场景），
flask-*/proxy-* 是生产/历史运行方式的落盘（缺失时端点回 missing=true，
前端显示"等待文件"）——统一收口到一个端点，避免每类日志各开一条路由。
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

# 白名单：逻辑名 → 落盘路径。不接受用户传入路径。
def _chat_log_path() -> str:
    """chat 日志路径与写侧同源：尊重 logging_setup 的 AI_CHAT_LOG_FILE 覆写，
    否则默认 <server>/ai-chat.log——不读该变量会在操作员覆写路径后显示旧文件
    （恰好在最需要日志的排障场景下给出误导视图）。"""
    return os.environ.get('AI_CHAT_LOG_FILE') or os.path.join(
        _SERVER_DIR, 'ai-chat.log')


LOG_FILES = {
    'chat': _chat_log_path(),
    'serve': os.path.join(_SERVER_DIR, 'oc-serve.log'),
    'flask-stdout': os.path.join(_SERVER_DIR, 'flask_stdout.log'),
    'flask-stderr': os.path.join(_SERVER_DIR, 'flask_stderr.log'),
    'server': os.path.join(_SERVER_DIR, 'server.log'),
    'proxy-run': os.path.join(_SERVER_DIR, 'proxy-run.log'),
    'proxy-backend': os.path.join(_SERVER_DIR, 'proxy-backend.log'),
    'proxy-mcp': os.path.join(_SERVER_DIR, 'proxy-mcp.log'),
    'proxy-opencode': os.path.join(_SERVER_DIR, 'proxy-opencode.log'),
}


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

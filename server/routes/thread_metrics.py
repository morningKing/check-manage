"""线程等待现场快照端点（只读，仅本机回环可访问）。

供独立监控进程（monitor）周期采样 / 异常时抓现场。主后端与 OpenAPI 独立
进程共用同一份 blueprint（角色由 app.config['THREAD_SNAPSHOT_ROLE'] 指定）。
"""
from __future__ import annotations

from flask import Blueprint, current_app, jsonify, request

from utils.thread_snapshot import (
    MAX_FRAMES_DEFAULT, MAX_FRAMES_LIMIT, MAX_THREADS_DEFAULT,
    MAX_THREADS_LIMIT, snapshot_threads,
)

thread_metrics_bp = Blueprint('thread_metrics', __name__, url_prefix='/metrics')
_LOOPBACK = {'127.0.0.1', '::1', '::ffff:127.0.0.1'}


@thread_metrics_bp.route('/threads', methods=['GET'])
def threads_snapshot():
    remote = str(request.remote_addr or '').strip()
    if remote not in _LOOPBACK:
        return jsonify({'error': 'forbidden'}), 403
    try:
        max_frames = int(request.args.get('max_frames', MAX_FRAMES_DEFAULT))
        max_threads = int(request.args.get('max_threads', MAX_THREADS_DEFAULT))
    except (TypeError, ValueError):
        return jsonify({'error': 'max_frames/max_threads 必须是整数'}), 400
    max_frames = max(1, min(max_frames, MAX_FRAMES_LIMIT))
    max_threads = max(1, min(max_threads, MAX_THREADS_LIMIT))
    role = current_app.config.get('THREAD_SNAPSHOT_ROLE') or 'backend'
    return jsonify(snapshot_threads(str(role), max_frames=max_frames,
                                    max_threads=max_threads))

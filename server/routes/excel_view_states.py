"""数据页 Excel 视图的按用户格式状态（2026-12-03）。

前端 ExcelView（Univer）把用户对 Excel 视图的格式操作（单元格样式/列宽
行高/冻结/合并/筛选）提取为「格式叠加层」存这里；数据值不落库，进入视图
时用最新数据重建 workbook 再叠加格式。按 (用户, 页面) 唯一，互不干扰。
"""
import json
from datetime import datetime, timezone

import psycopg2.extras
from flask import Blueprint, g, jsonify, request

from auth import login_required, write_required
from db import get_db

excel_view_states_bp = Blueprint(
    'excel_view_states', __name__, url_prefix='/excel-view-states'
)

# 格式叠加层是样式引用 + 列宽/冻结等小对象；正常几十 KB。超大 payload 直接
# 拒绝，避免把 JSONB 行撑爆（也防止前端异常时反复重试大包）。
MAX_STATE_BYTES = 2 * 1024 * 1024


def format_ts(dt):
    """Format datetime to ISO 8601 with trailing Z (UTC)."""
    if dt is None:
        return None
    if hasattr(dt, 'astimezone'):
        dt = dt.astimezone(timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')


@excel_view_states_bp.route('/<page_id>', methods=['GET'])
@login_required
def get_excel_view_state(page_id):
    """当前用户在该数据页的 Excel 格式状态；没有则 state=None。"""
    user_id = g.current_user['userId']

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            'SELECT state, updated_at FROM excel_view_states '
            'WHERE user_id = %s AND collection_id = %s',
            (user_id, page_id),
        )
        row = cur.fetchone()

    if not row:
        return jsonify({'state': None, 'updatedAt': None})

    return jsonify({'state': row[0], 'updatedAt': format_ts(row[1])})


@excel_view_states_bp.route('/<page_id>', methods=['PUT'])
@write_required
def save_excel_view_state(page_id):
    """覆盖保存当前用户在该数据页的 Excel 格式状态（last-write-wins）。"""
    if not page_id or len(page_id) > 100:
        return jsonify({'error': '页面标识不合法'}), 400

    body = request.get_json(silent=True) or {}
    state = body.get('state')
    if not isinstance(state, dict):
        return jsonify({'error': 'state 必须是对象'}), 400

    payload = json.dumps(state, ensure_ascii=False).encode('utf-8')
    if len(payload) > MAX_STATE_BYTES:
        return jsonify({
            'error': '格式状态过大（超过 2MB），已忽略本次保存',
            'code': 'PAYLOAD_TOO_LARGE',
        }), 413

    user_id = g.current_user['userId']

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            'INSERT INTO excel_view_states (user_id, collection_id, state, updated_at) '
            'VALUES (%s, %s, %s, NOW()) '
            'ON CONFLICT (user_id, collection_id) DO UPDATE SET '
            '  state = EXCLUDED.state, '
            '  updated_at = NOW() '
            'RETURNING updated_at',
            (user_id, page_id, psycopg2.extras.Json(state)),
        )
        updated_at = cur.fetchone()[0]

    return jsonify({'success': True, 'updatedAt': format_ts(updated_at)})

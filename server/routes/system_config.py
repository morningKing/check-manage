"""系统配置 API 路由

GET  /system-config — 获取系统配置（所有角色可读）
PUT  /system-config — 更新系统配置（仅管理员）

主题背景（2026-11-29）：管理员上传一张图片作为全站内容区背景。
存储 = <DATA_FILES_ROOT>/theme/background.<ext>（单文件，上传即替换）；
磁盘即状态——有文件即启用，无需额外 DB 列。服务走 GET /background
（登录可见，send_file 自带 Range 支持）；清除走 DELETE。
"""

import os
from pathlib import Path

from flask import Blueprint, request, jsonify, g, send_file
import psycopg2.extras
from db import get_db
from auth import login_required, require_permission
from config import DATA_FILES_ROOT
from utils.operation_log import log_operation

system_config_bp = Blueprint('system_config', __name__, url_prefix='/system-config')

_BG_DIR = Path(DATA_FILES_ROOT) / 'theme'
_BG_ALLOWED = {'.jpg', '.jpeg', '.png', '.webp'}
_BG_MAX_MB = 15
_BG_MIME = {'.jpg': 'image/jpeg', '.jpeg': 'image/jpeg',
            '.png': 'image/png', '.webp': 'image/webp'}
BG_URL = '/system-config/background'


def _bg_path():
    """当前背景图路径；未设置返回 None。"""
    if not _BG_DIR.is_dir():
        return None
    for p in sorted(_BG_DIR.glob('background.*')):
        if p.suffix.lower() in _BG_ALLOWED:
            return p
    return None


def _clear_bg_files():
    for old in _BG_DIR.glob('background.*'):
        try:
            os.remove(old)
        except OSError:
            pass


@system_config_bp.route('', methods=['GET'])
def get_system_config():
    """获取系统配置（公开访问，无需登录）"""
    with get_db() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            'SELECT system_name, system_short_name, logo_url, '
            'login_title, login_subtitle, login_footer '
            'FROM system_config WHERE id = 1'
        )
        row = cur.fetchone()

    if not row:
        return jsonify({'error': '系统配置不存在'}), 404

    return jsonify({
        'systemName': row['system_name'],
        'systemShortName': row['system_short_name'],
        'logoUrl': row['logo_url'],
        'loginTitle': row['login_title'],
        'loginSubtitle': row['login_subtitle'],
        'loginFooter': row['login_footer'],
        'backgroundUrl': BG_URL if _bg_path() else None,
    })


@system_config_bp.post('/background')
@require_permission('admin.system_config')
def upload_background():
    """上传主题背景图（管理员）。multipart 字段 file；上传即替换旧背景。"""
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'error': 'file required'}), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in _BG_ALLOWED:
        return jsonify({'error': '仅支持 jpg / png / webp 图片'}), 400
    _BG_DIR.mkdir(parents=True, exist_ok=True)
    _clear_bg_files()
    dest = _BG_DIR / f'background{ext}'
    f.save(dest)
    if os.path.getsize(dest) > _BG_MAX_MB * 1024 * 1024:
        try:
            os.remove(dest)
        except OSError:
            pass
        return jsonify({'error': f'图片过大（上限 {_BG_MAX_MB} MB）'}), 413
    log_operation('update', 'system_config', 'background', '主题背景',
                  f'上传全站背景图 background{ext}')
    return jsonify({'backgroundUrl': BG_URL})


@system_config_bp.get('/background')
@login_required
def get_background():
    """回主题背景图（登录可见；send_file 默认支持 Range）。"""
    path = _bg_path()
    if not path:
        return jsonify({'error': 'not found'}), 404
    return send_file(path, mimetype=_BG_MIME[path.suffix.lower()],
                     conditional=True)


@system_config_bp.delete('/background')
@require_permission('admin.system_config')
def delete_background():
    """清除主题背景图（回到默认纯色页面背景）。"""
    _clear_bg_files()
    log_operation('delete', 'system_config', 'background', '主题背景',
                  '清除全站背景图')
    return jsonify({'ok': True})


@system_config_bp.route('', methods=['PUT'])
@require_permission('admin.system_config')
def update_system_config():
    """更新系统配置（仅管理员）"""
    body = request.get_json(force=True)

    system_name = body.get('systemName', '').strip()
    system_short_name = body.get('systemShortName', '').strip()
    logo_url = body.get('logoUrl')

    if not system_name:
        return jsonify({'error': '系统名称不能为空'}), 400
    if not system_short_name:
        return jsonify({'error': '系统简称不能为空'}), 400

    # 登录页文案（可选，空字符串归一化为 None）
    def _norm(v):
        v = (v or '').strip()
        return v or None
    login_title = _norm(body.get('loginTitle'))
    login_subtitle = _norm(body.get('loginSubtitle'))
    login_footer = _norm(body.get('loginFooter'))

    # 获取当前用户名作为更新人
    updated_by = g.current_user.get('username', '')

    with get_db() as conn:
        cur = conn.cursor()
        # 检查系统配置是否存在
        cur.execute('SELECT id FROM system_config WHERE id = 1')
        if not cur.fetchone():
            return jsonify({'error': '系统配置不存在'}), 404

        cur.execute("""
            UPDATE system_config
            SET system_name = %s, system_short_name = %s, logo_url = %s,
                login_title = %s, login_subtitle = %s, login_footer = %s,
                updated_at = NOW(), updated_by = %s
            WHERE id = 1
        """, (system_name, system_short_name, logo_url,
              login_title, login_subtitle, login_footer, updated_by))
        conn.commit()

    return jsonify({
        'systemName': system_name,
        'systemShortName': system_short_name,
        'logoUrl': logo_url,
        'loginTitle': login_title,
        'loginSubtitle': login_subtitle,
        'loginFooter': login_footer,
    })
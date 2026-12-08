"""系统配置 API 路由

GET  /system-config — 获取系统配置（所有角色可读）
PUT  /system-config — 更新系统配置（仅管理员）

主题背景（2026-11-29）：管理员上传一张图片作为全站内容区背景。
存储 = <DATA_FILES_ROOT>/theme/background.<ext>（单文件，上传即替换）；
磁盘即状态——有文件即启用，无需额外 DB 列。服务走 GET /background
（登录可见，send_file 自带 Range 支持）；清除走 DELETE。

彩蛋音乐（2026-11-29）：管理员上传多个音频文件，供隐藏彩蛋面板
（Konami ↑↑↓↓）播放。存储 = <DATA_FILES_ROOT>/theme/music/<文件名>；
磁盘即状态、目录列表即曲目表（按上传时间排序 = 默认顺序播放顺序）。
GET /music 列表、GET /music/<name> 播放（登录可见，Range 支持拖动）、
POST 上传、DELETE 删除（均管理员，登录用户可听）。
"""

import os
import re
from pathlib import Path

from flask import Blueprint, request, jsonify, g, send_file
import psycopg2.extras
from db import get_db
from auth import login_required, require_permission
from config import DATA_FILES_ROOT
from common.operation_log import log_operation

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


# ==================== 彩蛋音乐（隐藏面板播放） ====================

_MUSIC_DIR = Path(DATA_FILES_ROOT) / 'theme' / 'music'
_MUSIC_ALLOWED = {'.mp3', '.m4a', '.aac', '.ogg', '.oga', '.wav', '.flac'}
_MUSIC_MAX_MB = 50
_MUSIC_MIME = {
    '.mp3': 'audio/mpeg', '.m4a': 'audio/mp4', '.aac': 'audio/aac',
    '.ogg': 'audio/ogg', '.oga': 'audio/ogg', '.wav': 'audio/wav',
    '.flac': 'audio/flac',
}


def _sanitize_track_name(filename):
    """文件名消毒：去路径、控制符与 Windows 非法字符，保留中文/空格。"""
    base = os.path.basename((filename or '').strip())
    base = re.sub(r'[\\/:*?"<>|\x00-\x1f]', '_', base).strip().lstrip('.')
    stem, ext = os.path.splitext(base)
    stem = (stem or '').strip()[:80] or 'track'
    return stem + ext.lower()


def _list_tracks():
    """扫描音乐目录（磁盘即状态）。排序 = 上传时间（mtime），即顺序播放顺序。"""
    if not _MUSIC_DIR.is_dir():
        return []
    tracks = []
    for p in _MUSIC_DIR.iterdir():
        try:
            if not p.is_file() or p.suffix.lower() not in _MUSIC_ALLOWED:
                continue
            st = p.stat()
            tracks.append({'name': p.name, 'size': st.st_size,
                           'mtime': int(st.st_mtime * 1000)})
        except OSError:
            continue
    tracks.sort(key=lambda t: (t['mtime'], t['name']))
    return tracks


def _find_track(name):
    """按精确文件名查找；遍历目录列表也顺带挡住了路径穿越。"""
    for t in _list_tracks():
        if t['name'] == name:
            return t
    return None


def _unique_track_name(name):
    stem, ext = os.path.splitext(name)
    candidate, i = name, 2
    while (_MUSIC_DIR / candidate).exists():
        candidate = f'{stem} ({i}){ext}'
        i += 1
    return candidate


@system_config_bp.get('/music')
@login_required
def list_easter_egg_music():
    """彩蛋音乐列表（登录可见；面板与管理页共用）。"""
    return jsonify({'tracks': _list_tracks(), 'maxMb': _MUSIC_MAX_MB})


@system_config_bp.post('/music')
@require_permission('admin.system_config')
def upload_easter_egg_music():
    """上传彩蛋音乐（管理员）。multipart 字段 file；同名自动加序号。"""
    f = request.files.get('file')
    if not f or not f.filename:
        return jsonify({'error': 'file required'}), 400
    ext = os.path.splitext(f.filename)[1].lower()
    if ext not in _MUSIC_ALLOWED:
        return jsonify({'error': '仅支持 mp3 / m4a / aac / ogg / wav / flac 音频'}), 400
    name = _sanitize_track_name(f.filename)
    if not name or os.path.splitext(name)[1].lower() not in _MUSIC_ALLOWED:
        return jsonify({'error': '文件名不合法'}), 400
    _MUSIC_DIR.mkdir(parents=True, exist_ok=True)
    dest_name = _unique_track_name(name)
    dest = _MUSIC_DIR / dest_name
    f.save(dest)
    size = dest.stat().st_size if dest.exists() else 0
    if size <= 0:
        try:
            os.remove(dest)
        except OSError:
            pass
        return jsonify({'error': '音频文件为空'}), 400
    if size > _MUSIC_MAX_MB * 1024 * 1024:
        try:
            os.remove(dest)
        except OSError:
            pass
        return jsonify({'error': f'音频过大（上限 {_MUSIC_MAX_MB} MB）'}), 413
    log_operation('create', 'system_config', 'music', '彩蛋音乐',
                  f'上传音频 {dest_name}')
    return jsonify({'track': {'name': dest_name, 'size': size,
                              'mtime': int(dest.stat().st_mtime * 1000)}})


@system_config_bp.get('/music/<path:name>')
@login_required
def get_easter_egg_music(name):
    """播放已上传音频（登录可见）。conditional=True 支持 Range，可拖动进度。"""
    track = _find_track(name)
    if not track:
        return jsonify({'error': 'not found'}), 404
    path = _MUSIC_DIR / track['name']
    return send_file(path, mimetype=_MUSIC_MIME[path.suffix.lower()],
                     conditional=True)


@system_config_bp.delete('/music/<path:name>')
@require_permission('admin.system_config')
def delete_easter_egg_music(name):
    """删除彩蛋音乐（管理员）。"""
    track = _find_track(name)
    if not track:
        return jsonify({'error': 'not found'}), 404
    try:
        os.remove(_MUSIC_DIR / track['name'])
    except OSError as e:
        return jsonify({'error': f'删除失败: {e}'}), 500
    log_operation('delete', 'system_config', 'music', '彩蛋音乐',
                  f'删除音频 {track["name"]}')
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
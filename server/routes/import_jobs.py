"""服务端大文件导入 API（设置中心「大文件导入」）。

与旧链路（浏览器解析 + `/<collection>/batch-create`）完全独立：本蓝图只读写
import_jobs / import_job_files / import_job_rows，并在任务完成时向 import_runs
追加一条汇总行（只增）。

端点
----
POST   /importJobs                                        创建任务（含文件清单）
PUT    /importJobs/<job>/files/<file>/chunks/<index>       上传一个分片（原始字节）
POST   /importJobs/<job>/start                            校验分片齐备并排队
GET    /importJobs                                        任务列表
GET    /importJobs/<job>                                  任务详情（含文件与进度）
POST   /importJobs/<job>/cancel                           取消
POST   /importJobs/<job>/retry                            重试失败行 / 续跑
GET    /importJobs/<job>/failures                         失败明细（分页）
GET    /importJobs/<job>/failures/export                  失败明细 CSV
DELETE /importJobs/<job>                                  删除终态任务及中间产物
"""

import csv
import glob
import io
import os
import uuid
from datetime import datetime, timezone

import psycopg2.extras
from flask import Blueprint, Response, jsonify, request, g

from auth import login_required, require_permission, require_permission_sse
from db import get_db
from common.rbac_guard import require_page_action
from ai.sessions.import_lock import (
    find_active_import, find_any_active_import, find_system_import, lock_error_payload,
)
from ai.sessions.import_parser import SUPPORTED_EXTENSIONS, file_extension
from ai.sessions.import_engine import (
    final_path, ensure_job_dir, job_dir, part_path, remove_job_files,
)

import_jobs_bp = Blueprint('import_jobs', __name__)

# 前端按 8MB 切片；留 4MB 余量用于 multipart/异常实现
CHUNK_MAX_BYTES = 12 * 1024 * 1024
MAX_FILES = 20
MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024
MAX_CHUNKS = 4096
OPTION_KEYS = {'skipValidation', 'fireWebhooks', 'lockScope'}
LOCK_SCOPES = ('collection', 'system')

TERMINAL_STATUSES = ('completed', 'partial', 'failed', 'cancelled')


def _iso(dt):
    if dt is None:
        return None
    if hasattr(dt, 'astimezone'):
        dt = dt.astimezone(timezone.utc)
    return dt.strftime('%Y-%m-%dT%H:%M:%S.000Z')


def _job_dict(row):
    keys = (
        'id', 'page_id', 'collection', 'branch_id', 'status', 'options',
        'total_files', 'total_rows', 'parsed_rows', 'imported_rows',
        'created_count', 'updated_count', 'failed_count', 'error',
        'cancel_requested', 'import_run_id', 'created_by',
        'created_at', 'started_at', 'finished_at', 'heartbeat_at',
    )
    d = dict(zip(keys, row))
    return {
        'id': d['id'],
        'pageId': d['page_id'],
        'collection': d['collection'],
        'branchId': d['branch_id'],
        'status': d['status'],
        'options': d['options'] or {},
        'totalFiles': d['total_files'],
        'totalRows': d['total_rows'],
        'parsedRows': d['parsed_rows'],
        'importedRows': d['imported_rows'],
        'createdCount': d['created_count'],
        'updatedCount': d['updated_count'],
        'failedCount': d['failed_count'],
        'error': d['error'],
        'cancelRequested': d['cancel_requested'],
        'importRunId': d['import_run_id'],
        'createdBy': d['created_by'],
        'createdAt': _iso(d['created_at']),
        'startedAt': _iso(d['started_at']),
        'finishedAt': _iso(d['finished_at']),
        'heartbeatAt': _iso(d['heartbeat_at']),
    }


JOB_COLUMNS = (
    'id, page_id, collection, branch_id, status, options, total_files, total_rows, '
    'parsed_rows, imported_rows, created_count, updated_count, failed_count, error, '
    'cancel_requested, import_run_id, created_by, created_at, started_at, finished_at, '
    'heartbeat_at'
)


def _load_job(cur, job_id):
    cur.execute(f'SELECT {JOB_COLUMNS} FROM import_jobs WHERE id = %s', (job_id,))
    return cur.fetchone()


def _file_dict(row, received=0):
    d = dict(row)
    return {
        'id': d['id'],
        'seq': d['seq'],
        'fileName': d['file_name'],
        'fileBytes': d['file_bytes'],
        'chunksTotal': d['chunks_total'],
        'receivedChunks': received,
        'status': d['status'],
        'totalRows': d['total_rows'],
        'importedRows': d['imported_rows'],
        'createdCount': d['created_count'],
        'updatedCount': d['updated_count'],
        'failedCount': d['failed_count'],
        'error': d['error'],
    }


FILE_COLUMNS = (
    'id, job_id, seq, file_name, file_bytes, chunks_total, status, total_rows, '
    'imported_rows, created_count, updated_count, failed_count, error'
)


def _received_chunks(job_id, file_id):
    return len(glob.glob(os.path.join(job_dir(job_id), f'{file_id}.part.*')))


def _branch_lock(cur, collection, branch_id):
    """按任务的目标分支检查锁定状态（不能复用 check_branch_lock：那是按「当前
    登录用户在该集合的当前分支」判断的，而任务可能写到另一个分支）。"""
    if branch_id == 'main':
        cur.execute(
            'SELECT m.is_main_locked, m.main_locked_by FROM menus m '
            "JOIN menus d ON d.parent_id = m.id AND d.menu_type = 'data' "
            "WHERE d.page_id = %s LIMIT 1", (f'page-{collection}',))
        row = cur.fetchone()
        if row and row[0]:
            return (branch_id, row[1] or '管理员')
        return None
    cur.execute('SELECT is_locked, locked_by FROM project_versions WHERE id = %s',
                (branch_id,))
    row = cur.fetchone()
    if row and row[0]:
        return (branch_id, row[1] or '管理员')
    return None


def _active_lock_conflict(cur, collection, branch_id):
    row = find_active_import(cur, collection, branch_id)
    if not row:
        return None, None
    return lock_error_payload(row), 409


def clean_options(options):
    """校验并规范化任务选项。返回 (cleaned, error_message)。

    lockScope=system 表示「独占模式」：任务运行期间全系统数据写入返回 423。
    """
    unknown = set(options or {}) - OPTION_KEYS
    if unknown:
        return None, f'未知选项：{sorted(unknown)}'
    cleaned = {}
    for key in ('skipValidation', 'fireWebhooks'):
        if key in (options or {}):
            cleaned[key] = bool(options[key])
    if 'lockScope' in (options or {}):
        scope = options['lockScope']
        if scope not in LOCK_SCOPES:
            return None, 'lockScope 只能是 collection 或 system'
        cleaned['lockScope'] = scope
    return cleaned, None


def lock_conflict(cur, requested_scope):
    """创建/启动前的全局冲突检查。返回 (payload, status) 或 (None, None)。

    * 已有独占任务在跑 → 任何新任务都拒绝；
    * 请求独占 → 当前不允许有任何活动导入任务（独占要求系统空闲）。
    """
    system_job = find_system_import(cur)
    if system_job:
        return {'error': f'系统正在执行独占导入（任务 {system_job}），请等待结束后再创建任务'}, 409
    if requested_scope == 'system':
        active = find_any_active_import(cur)
        if active:
            return {'error': f'已有导入任务正在执行（任务 {active[0]}），独占模式需要等其结束'}, 409
    return None, None


def validate_file_specs(files):
    """校验并规范化文件清单。返回 (cleaned, error_message)。

    cleaned: [(name, bytes, chunks), ...]；多页导入组共用同一套校验。
    """
    if not files or len(files) > MAX_FILES:
        return None, f'文件数量必须在 1~{MAX_FILES} 之间'
    cleaned = []
    for item in files:
        name = str(item.get('name') or '').strip()
        size = int(item.get('bytes') or 0)
        chunks = int(item.get('chunks') or 0)
        ext = file_extension(name)
        if ext not in SUPPORTED_EXTENSIONS:
            return None, f'不支持的文件格式：{name}'
        if size <= 0 or size > MAX_FILE_BYTES:
            return None, f'文件大小不合法：{name}'
        if chunks <= 0 or chunks > MAX_CHUNKS:
            return None, f'分片数量不合法：{name}'
        cleaned.append((name, size, chunks))
    return cleaned, None


def check_chunks(cur, job_id):
    """校验某任务的全部分片是否齐备且字节数一致。

    返回 (files, missing)：files 是 file 字典列表；missing 非空表示不能启动。
    单页启动与多页组启动共用。
    """
    cur.execute(
        'SELECT ' + FILE_COLUMNS + ' FROM import_job_files WHERE job_id = %s ORDER BY seq',
        (job_id,))
    names = [c.strip() for c in FILE_COLUMNS.split(',')]
    files = [dict(zip(names, r)) for r in cur.fetchall()]
    missing = []
    for d in files:
        present = 0
        total = 0
        for i in range(d['chunks_total']):
            p = part_path(job_id, d['id'], i)
            if os.path.isfile(p):
                present += 1
                total += os.path.getsize(p)
        if present != d['chunks_total'] or total != d['file_bytes']:
            missing.append({
                'jobId': job_id,
                'fileName': d['file_name'],
                'received': present,
                'chunks': d['chunks_total'],
                'bytes': total,
                'expectedBytes': d['file_bytes'],
            })
    return files, missing


# ---------------------------------------------------------------------------
# 创建 / 上传 / 启动
# ---------------------------------------------------------------------------

@import_jobs_bp.route('/importJobs', methods=['POST'])
@require_permission('admin.bulk_import')
def create_job():
    body = request.get_json(force=True) or {}
    page_id = (body.get('pageId') or '').strip()
    branch_id = (body.get('branchId') or 'main').strip() or 'main'
    files = body.get('files') or []
    options = body.get('options') or {}

    if not page_id.startswith('page-'):
        return jsonify({'error': 'pageId 必须是 page- 前缀的数据页 id'}), 400
    collection = page_id[len('page-'):]

    from routes.dynamic import RESERVED
    if collection in RESERVED:
        return jsonify({'error': 'Not found'}), 404

    denied = require_page_action(collection, 'create')
    if denied:
        return denied

    cleaned, error = validate_file_specs(files)
    if error:
        return jsonify({'error': error}), 400

    options, option_error = clean_options(options)
    if option_error:
        return jsonify({'error': option_error}), 400

    job_id = f'impiob-{uuid.uuid4().hex[:12]}'
    try:
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute('SELECT name FROM page_configs WHERE id = %s', (page_id,))
            if not cur.fetchone():
                return jsonify({'error': '数据页不存在'}), 404

            if branch_id != 'main':
                cur.execute('SELECT 1 FROM project_versions WHERE id = %s', (branch_id,))
                if not cur.fetchone():
                    return jsonify({'error': '目标分支不存在'}), 400

            lock = _branch_lock(cur, collection, branch_id)
            if lock:
                return jsonify({'error': f'分支已被 {lock[1]} 锁定，无法导入'}), 403

            payload, code = _active_lock_conflict(cur, collection, branch_id)
            if payload:
                return jsonify(payload), code
            payload, code = lock_conflict(cur, options.get('lockScope'))
            if payload:
                return jsonify(payload), code

            user = getattr(g, 'current_user', {}) or {}
            cur.execute(
                'INSERT INTO import_jobs (id, page_id, collection, branch_id, status, '
                'options, total_files, created_by) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
                (job_id, page_id, collection, branch_id, 'uploading',
                 psycopg2.extras.Json(options),
                 len(cleaned), user.get('username') or user.get('userId') or ''))
            ensure_job_dir(job_id)
            for seq, (name, size, chunks) in enumerate(cleaned):
                file_id = f'impfile-{uuid.uuid4().hex[:12]}'
                cur.execute(
                    'INSERT INTO import_job_files (id, job_id, seq, file_name, stored_path, '
                    'file_bytes, chunks_total, status) VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
                    (file_id, job_id, seq, name,
                     final_path(job_id, file_id, name), size, chunks, 'uploading'))
            row = _load_job(cur, job_id)
            cur.execute(
                'SELECT ' + FILE_COLUMNS + ' FROM import_job_files WHERE job_id = %s ORDER BY seq',
                (job_id,))
            names = [c.strip() for c in FILE_COLUMNS.split(',')]
            files = [_file_dict(dict(zip(names, r)), 0) for r in cur.fetchall()]
        return jsonify({'job': _job_dict(row), 'files': files}), 201
    except Exception as exc:
        remove_job_files(job_id)
        return jsonify({'error': str(exc)}), 500


@import_jobs_bp.route('/importJobs/<job_id>/files/<file_id>/chunks/<int:index>', methods=['PUT'])
@require_permission('admin.bulk_import')
def upload_chunk(job_id, file_id, index):
    content_length = request.content_length or 0
    if content_length <= 0:
        return jsonify({'error': '空分片'}), 400
    if content_length > CHUNK_MAX_BYTES:
        return jsonify({'error': f'分片超过 {CHUNK_MAX_BYTES // (1024 * 1024)}MB 上限'}), 413

    with get_db() as conn:
        cur = conn.cursor()
        job = _load_job(cur, job_id)
        if not job:
            return jsonify({'error': '任务不存在'}), 404
        status = job[4]
        if status not in ('uploading',):
            return jsonify({'error': f'任务状态 {status} 不允许继续上传'}), 409
        cur.execute(
            'SELECT chunks_total FROM import_job_files WHERE id = %s AND job_id = %s',
            (file_id, job_id))
        row = cur.fetchone()
        if not row:
            return jsonify({'error': '文件不存在'}), 404
        if index < 0 or index >= row[0]:
            return jsonify({'error': '分片序号越界'}), 400

    data = request.get_data(cache=False)
    if len(data) != content_length:
        return jsonify({'error': '分片长度不一致'}), 400
    if len(data) > CHUNK_MAX_BYTES:
        return jsonify({'error': '分片过大'}), 413

    ensure_job_dir(job_id)
    target = part_path(job_id, file_id, index)
    tmp = target + '.tmp'
    with open(tmp, 'wb') as fh:
        fh.write(data)
    os.replace(tmp, target)
    return jsonify({'received': index})


@import_jobs_bp.route('/importJobs/<job_id>/start', methods=['POST'])
@require_permission('admin.bulk_import')
def start_job(job_id):
    with get_db() as conn:
        cur = conn.cursor()
        job = _load_job(cur, job_id)
        if not job:
            return jsonify({'error': '任务不存在'}), 404
        if job[4] != 'uploading':
            return jsonify({'error': f'任务状态 {job[4]} 不能启动'}), 409
        cur.execute('SELECT group_id FROM import_jobs WHERE id = %s', (job_id,))
        if cur.fetchone()[0]:
            return jsonify({'error': '该任务属于多页导入组，请启动整组'}), 409

        collection, branch_id = job[2], job[3]
        lock = _branch_lock(cur, collection, branch_id)
        if lock:
            return jsonify({'error': f'分支已被 {lock[1]} 锁定，无法导入'}), 403
        payload, code = _active_lock_conflict(cur, collection, branch_id)
        if payload:
            return jsonify(payload), code
        options = job[5] or {}
        payload, code = lock_conflict(cur, options.get('lockScope'))
        if payload:
            return jsonify(payload), code

        _files, missing = check_chunks(cur, job_id)
        if missing:
            return jsonify({'error': '上传未完成，存在缺失分片', 'files': missing}), 400

        cur.execute(
            "UPDATE import_job_files SET status = 'ready' WHERE job_id = %s AND status = 'uploading'",
            (job_id,))
        cur.execute("UPDATE import_jobs SET status = 'pending' WHERE id = %s", (job_id,))
        row = _load_job(cur, job_id)
    from ai.sessions.import_lock import mark_active, mark_system_active
    if (job[5] or {}).get('lockScope') == 'system':
        mark_system_active(job_id)
    else:
        mark_active(collection, branch_id)
    return jsonify({'job': _job_dict(row)})


# ---------------------------------------------------------------------------
# 查询 / 控制
# ---------------------------------------------------------------------------

@import_jobs_bp.route('/importJobs', methods=['GET'])
@require_permission('admin.bulk_import')
def list_jobs():
    page = max(1, int(request.args.get('page', 1)))
    page_size = min(max(1, int(request.args.get('pageSize', 20))), 100)
    status = request.args.get('status') or ''
    collection = request.args.get('collection') or ''

    where, params = [], []
    # 单页任务列表只展示独立任务；多页组的子任务在「多页导入任务」里聚合展示
    where.append('group_id IS NULL')
    if status:
        where.append('status = %s')
        params.append(status)
    if collection:
        where.append('collection = %s')
        params.append(collection)
    clause = f'WHERE {" AND ".join(where)}'

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT count(*) FROM import_jobs {clause}', params)
        total = cur.fetchone()[0]
        cur.execute(
            f'SELECT {JOB_COLUMNS} FROM import_jobs {clause} '
            'ORDER BY created_at DESC LIMIT %s OFFSET %s',
            params + [page_size, (page - 1) * page_size])
        rows = cur.fetchall()
    return jsonify({'jobs': [_job_dict(r) for r in rows], 'total': total,
                    'page': page, 'pageSize': page_size})


@import_jobs_bp.route('/importJobs/<job_id>', methods=['GET'])
@require_permission('admin.bulk_import')
def get_job(job_id):
    with get_db() as conn:
        cur = conn.cursor()
        job = _load_job(cur, job_id)
        if not job:
            return jsonify({'error': '任务不存在'}), 404
        cur.execute(
            'SELECT ' + FILE_COLUMNS + ' FROM import_job_files WHERE job_id = %s ORDER BY seq',
            (job_id,))
        names = [c.strip() for c in FILE_COLUMNS.split(',')]
        files = [_file_dict(dict(zip(names, r)), _received_chunks(job_id, r[0]))
                 for r in cur.fetchall()]
    return jsonify({'job': _job_dict(job), 'files': files})


@import_jobs_bp.route('/importJobs/<job_id>/cancel', methods=['POST'])
@require_permission('admin.bulk_import')
def cancel_job(job_id):
    with get_db() as conn:
        cur = conn.cursor()
        job = _load_job(cur, job_id)
        if not job:
            return jsonify({'error': '任务不存在'}), 404
        if job[4] in TERMINAL_STATUSES:
            return jsonify({'error': '任务已结束'}), 409
        if job[4] == 'uploading':
            cur.execute("UPDATE import_jobs SET status='cancelled', finished_at=NOW() WHERE id=%s",
                        (job_id,))
            from ai.sessions.import_lock import mark_inactive
            mark_inactive(job[2], job[3])
        else:
            # 运行中的任务：置取消标记，等引擎在批次边界收尾后解锁
            cur.execute(
                'UPDATE import_jobs SET cancel_requested = TRUE, heartbeat_at = NOW() '
                'WHERE id = %s', (job_id,))
        row = _load_job(cur, job_id)
    return jsonify({'job': _job_dict(row)})


@import_jobs_bp.route('/importJobs/<job_id>/retry', methods=['POST'])
@require_permission('admin.bulk_import')
def retry_job(job_id):
    with get_db() as conn:
        cur = conn.cursor()
        job = _load_job(cur, job_id)
        if not job:
            return jsonify({'error': '任务不存在'}), 404
        if job[4] not in TERMINAL_STATUSES:
            return jsonify({'error': '任务尚未结束'}), 409

        lock = _branch_lock(cur, job[2], job[3])
        if lock:
            return jsonify({'error': f'分支已被 {lock[1]} 锁定，无法导入'}), 403
        options = job[5] or {}
        payload, code = lock_conflict(cur, options.get('lockScope'))
        if payload:
            return jsonify(payload), code

        cur.execute(
            "UPDATE import_job_rows SET status='raw', error=NULL "
            "WHERE job_id = %s AND status = 'failed'", (job_id,))
        cur.execute(
            'SELECT count(*) FILTER (WHERE status = %s), count(*) FROM import_job_rows '
            'WHERE job_id = %s', ('imported', job_id))
        imported, total = cur.fetchone()
        cur.execute(
            "UPDATE import_jobs SET status='pending', cancel_requested=FALSE, "
            "failed_count=0, imported_rows=%s, total_rows=%s, finished_at=NULL, "
            "error=NULL, import_run_id=NULL WHERE id=%s",
            (imported, total, job_id))
        row = _load_job(cur, job_id)
    from ai.sessions.import_lock import mark_active, mark_system_active
    if (job[5] or {}).get('lockScope') == 'system':
        mark_system_active(job_id)
    else:
        mark_active(job[2], job[3])
    return jsonify({'job': _job_dict(row)})


@import_jobs_bp.route('/importJobs/<job_id>', methods=['DELETE'])
@require_permission('admin.bulk_import')
def delete_job(job_id):
    with get_db() as conn:
        cur = conn.cursor()
        job = _load_job(cur, job_id)
        if not job:
            return jsonify({'error': '任务不存在'}), 404
        if job[4] not in TERMINAL_STATUSES:
            return jsonify({'error': '任务运行中，请先取消'}), 409
        cur.execute('DELETE FROM import_job_rows WHERE job_id = %s', (job_id,))
        cur.execute('DELETE FROM import_jobs WHERE id = %s', (job_id,))
    remove_job_files(job_id)
    from ai.sessions.import_lock import mark_inactive
    mark_inactive(job[2], job[3])
    return jsonify({'ok': True})


# ---------------------------------------------------------------------------
# 全局锁状态（只读，任何登录用户可见：数据页据此展示只读横幅）
# ---------------------------------------------------------------------------

@import_jobs_bp.route('/importLocks', methods=['GET'])
@login_required
def list_import_locks():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id, collection, branch_id, status, "
            "       COALESCE(options->>'lockScope', 'collection'), "
            "       parsed_rows, total_rows, imported_rows, group_id "
            'FROM import_jobs '
            'WHERE status = ANY(%s) AND heartbeat_at IS NOT NULL '
            '  AND heartbeat_at > NOW() - make_interval(secs => 180) '
            'ORDER BY created_at DESC',
            (['parsing', 'importing', 'finalizing'],))
        rows = cur.fetchall()
    locks = [{
        'jobId': r[0],
        'collection': r[1],
        'branchId': r[2],
        'status': r[3],
        'scope': r[4],
        'groupId': r[8],
        'progress': {
            'parsedRows': r[5] or 0,
            'totalRows': r[6] or 0,
            'importedRows': r[7] or 0,
        },
    } for r in rows]
    return jsonify({
        'locks': locks,
        'systemLocked': any(l['scope'] == 'system' for l in locks),
    })


# ---------------------------------------------------------------------------
# 失败明细
# ---------------------------------------------------------------------------

@import_jobs_bp.route('/importJobs/<job_id>/failures', methods=['GET'])
@require_permission('admin.bulk_import')
def list_failures(job_id):
    limit = min(max(1, int(request.args.get('limit', 50))), 500)
    offset = max(0, int(request.args.get('offset', 0)))

    with get_db() as conn:
        cur = conn.cursor()
        if not _load_job(cur, job_id):
            return jsonify({'error': '任务不存在'}), 404
        cur.execute(
            "SELECT count(*) FROM import_job_rows WHERE job_id = %s AND status = 'failed'",
            (job_id,))
        total = cur.fetchone()[0]
        cur.execute(
            'SELECT seq, record_id, payload, error FROM import_job_rows '
            "WHERE job_id = %s AND status = 'failed' ORDER BY seq LIMIT %s OFFSET %s",
            (job_id, limit, offset))
        rows = cur.fetchall()
    return jsonify({
        'total': total,
        'failures': [
            {'seq': seq, 'recordId': record_id, 'payload': payload, 'reason': error}
            for seq, record_id, payload, error in rows
        ],
    })


@import_jobs_bp.route('/importJobs/<job_id>/failures/export', methods=['GET'])
@require_permission_sse('admin.bulk_import')
def export_failures(job_id):
    with get_db() as conn:
        cur = conn.cursor()
        if not _load_job(cur, job_id):
            return jsonify({'error': '任务不存在'}), 404
        cur.execute(
            'SELECT seq, record_id, payload, error FROM import_job_rows '
            "WHERE job_id = %s AND status = 'failed' ORDER BY seq LIMIT 10000",
            (job_id,))
        rows = cur.fetchall()

    buf = io.StringIO()
    buf.write('\ufeff')
    writer = csv.writer(buf)
    writer.writerow(['序号', '记录ID', '失败原因', '原始数据(JSON)'])
    import json as _json
    for seq, record_id, payload, error in rows:
        writer.writerow([seq, record_id, error or '', _json.dumps(payload or {}, ensure_ascii=False)])

    filename = f'导入失败明细_{job_id}.csv'
    ascii_name = f'import-failures-{job_id}.csv'
    # HTTP 头按 latin-1 编码（waitress 会直接 encode("latin-1")），中文文件名
    # 必须走 RFC 5987 的 filename*=UTF-8''，否则整个响应 500。
    from urllib.parse import quote
    disposition = (
        f'attachment; filename="{ascii_name}"; '
        f"filename*=UTF-8''{quote(filename)}"
    )
    return Response(
        buf.getvalue(),
        mimetype='text/csv; charset=utf-8',
        headers={'Content-Disposition': disposition},
    )

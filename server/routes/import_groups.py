"""多页导入组 API（M2，设置中心「大文件导入 → 多页导入」）。

一个组包含若干普通 import_jobs 子任务（每个目标数据页一个，可多文件），
worker 按 reference / quoteSelect 的跨页依赖拓扑序依次执行。子任务复用 M1
的全部机制（分片上传、staging、依赖解析、写锁、断点续跑），组只做三件事：
排序、聚合状态、传播取消。

端点
----
POST   /importGroups                    创建组（每个文件带 pageId）
POST   /importGroups/<id>/start         校验所有子任务分片齐备并排队
GET    /importGroups                    组列表
GET    /importGroups/<id>               组详情（含子任务与文件）
POST   /importGroups/<id>/cancel        取消（传播到当前运行中的子任务）
POST   /importGroups/<id>/retry         重试失败/取消的子任务并重新排队
DELETE /importGroups/<id>               删除终态组及中间产物
"""

import uuid

import psycopg2.extras
from flask import Blueprint, jsonify, request, g

from auth import require_permission
from db import get_db
from common.rbac_guard import require_page_action
from ai.sessions.import_engine import ensure_job_dir, final_path, remove_job_files
from routes.import_jobs import (
    _active_lock_conflict, _branch_lock, _file_dict, _iso, _job_dict, _load_job,
    _received_chunks, check_chunks, clean_options, lock_conflict, validate_file_specs,
    FILE_COLUMNS, JOB_COLUMNS, OPTION_KEYS, TERMINAL_STATUSES,
)

import_groups_bp = Blueprint('import_groups', __name__)

GROUP_COLUMNS = (
    'id, status, total_jobs, done_jobs, cancel_requested, error, created_by, '
    'created_at, started_at, finished_at, heartbeat_at'
)


def _group_dict(row):
    keys = [c.strip() for c in GROUP_COLUMNS.split(',')]
    d = dict(zip(keys, row))
    return {
        'id': d['id'],
        'status': d['status'],
        'totalJobs': d['total_jobs'],
        'doneJobs': d['done_jobs'],
        'cancelRequested': d['cancel_requested'],
        'error': d['error'],
        'createdBy': d['created_by'],
        'createdAt': _iso(d['created_at']),
        'startedAt': _iso(d['started_at']),
        'finishedAt': _iso(d['finished_at']),
        'heartbeatAt': _iso(d['heartbeat_at']),
    }


def _load_group(cur, group_id):
    cur.execute(f'SELECT {GROUP_COLUMNS} FROM import_groups WHERE id = %s', (group_id,))
    return cur.fetchone()


def _group_jobs(cur, group_id):
    cur.execute(
        f'SELECT {JOB_COLUMNS} FROM import_jobs WHERE group_id = %s ORDER BY group_seq, id',
        (group_id,))
    rows = cur.fetchall()
    out = []
    for row in rows:
        job = _job_dict(row)
        cur.execute(
            'SELECT ' + FILE_COLUMNS + ' FROM import_job_files WHERE job_id = %s ORDER BY seq',
            (job['id'],))
        names = [c.strip() for c in FILE_COLUMNS.split(',')]
        job['files'] = [
            _file_dict(dict(zip(names, r)), _received_chunks(job['id'], r[0]))
            for r in cur.fetchall()
        ]
        out.append(job)
    return out


# ---------------------------------------------------------------------------
# 创建 / 启动
# ---------------------------------------------------------------------------

@import_groups_bp.route('/importGroups', methods=['POST'])
@require_permission('admin.bulk_import')
def create_group():
    body = request.get_json(force=True) or {}
    branch_id = (body.get('branchId') or 'main').strip() or 'main'
    files = body.get('files') or []
    options = body.get('options') or {}

    cleaned, error = validate_file_specs(files)
    if error:
        return jsonify({'error': error}), 400

    options, option_error = clean_options(options)
    if option_error:
        return jsonify({'error': option_error}), 400

    # 文件 → pageId，保持用户选择顺序（同页多文件合并成一个子任务）
    from routes.dynamic import RESERVED
    specs = []
    for item, (name, size, chunks) in zip(files, cleaned):
        page_id = str(item.get('pageId') or '').strip()
        if not page_id.startswith('page-'):
            return jsonify({'error': f'文件「{name}」缺少合法的 pageId'}), 400
        collection = page_id[len('page-'):]
        if collection in RESERVED:
            return jsonify({'error': f'文件「{name}」的目标页不可导入'}), 404
        specs.append({'page_id': page_id, 'collection': collection,
                      'name': name, 'bytes': size, 'chunks': chunks})

    group_id = f'impgrp-{uuid.uuid4().hex[:12]}'
    try:
        with get_db() as conn:
            cur = conn.cursor()

            # 权限 / 页面存在性 / 分支锁 / 活动任务冲突：每个目标页各查一次
            checked = set()
            for spec in specs:
                collection, page_id = spec['collection'], spec['page_id']
                if collection in checked:
                    continue
                checked.add(collection)
                denied = require_page_action(collection, 'create')
                if denied:
                    return denied
                cur.execute('SELECT 1 FROM page_configs WHERE id = %s', (page_id,))
                if not cur.fetchone():
                    return jsonify({'error': f'数据页不存在：{page_id}'}), 404
                lock = _branch_lock(cur, collection, branch_id)
                if lock:
                    return jsonify({
                        'error': f'数据页 {collection} 的分支已被 {lock[1]} 锁定，无法导入'
                    }), 403
                payload, code = _active_lock_conflict(cur, collection, branch_id)
                if payload:
                    return jsonify(payload), code
            payload, code = lock_conflict(cur, options.get('lockScope'))
            if payload:
                return jsonify(payload), code

            if branch_id != 'main':
                cur.execute('SELECT 1 FROM project_versions WHERE id = %s', (branch_id,))
                if not cur.fetchone():
                    return jsonify({'error': '目标分支不存在'}), 400

            # 按 page 首次出现顺序分组
            grouped = {}
            group_order = []
            for spec in specs:
                if spec['page_id'] not in grouped:
                    grouped[spec['page_id']] = []
                    group_order.append(spec['page_id'])
                grouped[spec['page_id']].append(spec)

            user = getattr(g, 'current_user', {}) or {}
            cur.execute(
                'INSERT INTO import_groups (id, status, total_jobs, created_by) '
                'VALUES (%s, %s, %s, %s)',
                (group_id, 'uploading', len(group_order),
                 user.get('username') or user.get('userId') or ''))

            jobs = []
            for seq, page_id in enumerate(group_order):
                page_specs = grouped[page_id]
                collection = page_specs[0]['collection']
                job_id = f'impiob-{uuid.uuid4().hex[:12]}'
                ensure_job_dir(job_id)
                cur.execute(
                    'INSERT INTO import_jobs (id, page_id, collection, branch_id, status, '
                    'options, total_files, created_by, group_id, group_seq) '
                    'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
                    (job_id, page_id, collection, branch_id, 'uploading',
                     psycopg2.extras.Json(options),
                     len(page_specs), user.get('username') or user.get('userId') or '',
                     group_id, seq))
                for file_seq, spec in enumerate(page_specs):
                    file_id = f'impfile-{uuid.uuid4().hex[:12]}'
                    cur.execute(
                        'INSERT INTO import_job_files (id, job_id, seq, file_name, stored_path, '
                        'file_bytes, chunks_total, status) '
                        'VALUES (%s, %s, %s, %s, %s, %s, %s, %s)',
                        (file_id, job_id, file_seq, spec['name'],
                         final_path(job_id, file_id, spec['name']),
                         spec['bytes'], spec['chunks'], 'uploading'))
                jobs.append(_load_job(cur, job_id))

            group_row = _load_group(cur, group_id)
            jobs_with_files = _group_jobs(cur, group_id)

        return jsonify({
            'group': _group_dict(group_row),
            'jobs': [
                {'job': {k: v for k, v in job.items() if k != 'files'},
                 'files': job['files']}
                for job in jobs_with_files
            ],
        }), 201
    except Exception as exc:
        remove_job_files(group_id)
        for job in locals().get('jobs', []):
            remove_job_files(job[0])
        return jsonify({'error': str(exc)}), 500


@import_groups_bp.route('/importGroups/<group_id>/start', methods=['POST'])
@require_permission('admin.bulk_import')
def start_group(group_id):
    with get_db() as conn:
        cur = conn.cursor()
        group_row = _load_group(cur, group_id)
        if not group_row:
            return jsonify({'error': '任务组不存在'}), 404
        if group_row[1] != 'uploading':
            return jsonify({'error': f'任务组状态 {group_row[1]} 不能启动'}), 409

        cur.execute(
            'SELECT id FROM import_jobs WHERE group_id = %s ORDER BY group_seq, id',
            (group_id,))
        job_ids = [r[0] for r in cur.fetchall()]
        cur.execute(
            'SELECT options FROM import_jobs WHERE group_id = %s LIMIT 1', (group_id,))
        first_options = (cur.fetchone() or [{}])[0] or {}
        payload, code = lock_conflict(cur, first_options.get('lockScope'))
        if payload:
            return jsonify(payload), code

        missing = []
        for job_id in job_ids:
            job = _load_job(cur, job_id)
            if not job:
                continue
            collection, branch_id = job[2], job[3]
            lock = _branch_lock(cur, collection, branch_id)
            if lock:
                return jsonify({
                    'error': f'数据页 {collection} 的分支已被 {lock[1]} 锁定，无法导入'
                }), 403
            payload, code = _active_lock_conflict(cur, collection, branch_id)
            if payload:
                return jsonify(payload), code
            _files, job_missing = check_chunks(cur, job_id)
            missing.extend(job_missing)

        if missing:
            return jsonify({'error': '上传未完成，存在缺失分片', 'files': missing}), 400

        for job_id in job_ids:
            cur.execute(
                "UPDATE import_job_files SET status = 'ready' "
                "WHERE job_id = %s AND status = 'uploading'", (job_id,))
            cur.execute(
                "UPDATE import_jobs SET status = 'grouped' WHERE id = %s", (job_id,))
        cur.execute("UPDATE import_groups SET status = 'pending' WHERE id = %s", (group_id,))
        row = _load_group(cur, group_id)
    return jsonify({'group': _group_dict(row)})


# ---------------------------------------------------------------------------
# 查询 / 控制
# ---------------------------------------------------------------------------

@import_groups_bp.route('/importGroups', methods=['GET'])
@require_permission('admin.bulk_import')
def list_groups():
    page = max(1, int(request.args.get('page', 1)))
    page_size = min(max(1, int(request.args.get('pageSize', 20))), 100)
    status = request.args.get('status') or ''

    where, params = [], []
    if status:
        where.append('status = %s')
        params.append(status)
    clause = f'WHERE {" AND ".join(where)}' if where else ''

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT count(*) FROM import_groups {clause}', params)
        total = cur.fetchone()[0]
        cur.execute(
            f'SELECT {GROUP_COLUMNS} FROM import_groups {clause} '
            'ORDER BY created_at DESC LIMIT %s OFFSET %s',
            params + [page_size, (page - 1) * page_size])
        rows = cur.fetchall()
    return jsonify({'groups': [_group_dict(r) for r in rows], 'total': total,
                    'page': page, 'pageSize': page_size})


@import_groups_bp.route('/importGroups/<group_id>', methods=['GET'])
@require_permission('admin.bulk_import')
def get_group(group_id):
    with get_db() as conn:
        cur = conn.cursor()
        row = _load_group(cur, group_id)
        if not row:
            return jsonify({'error': '任务组不存在'}), 404
        return jsonify({'group': _group_dict(row), 'jobs': _group_jobs(cur, group_id)})


@import_groups_bp.route('/importGroups/<group_id>/cancel', methods=['POST'])
@require_permission('admin.bulk_import')
def cancel_group(group_id):
    with get_db() as conn:
        cur = conn.cursor()
        row = _load_group(cur, group_id)
        if not row:
            return jsonify({'error': '任务组不存在'}), 404
        if row[1] in TERMINAL_STATUSES:
            return jsonify({'error': '任务组已结束'}), 409
        if row[1] == 'uploading':
            cur.execute(
                "UPDATE import_groups SET status = 'cancelled', finished_at = NOW() "
                'WHERE id = %s', (group_id,))
            cur.execute(
                "UPDATE import_jobs SET status = 'cancelled', finished_at = NOW() "
                "WHERE group_id = %s AND status = ANY(%s)",
                (group_id, ['uploading', 'grouped']))
        else:
            cur.execute(
                'UPDATE import_groups SET cancel_requested = TRUE, heartbeat_at = NOW() '
                'WHERE id = %s', (group_id,))
            # 传播到当前运行中的子任务（未开始的由 worker 在轮到时跳过）
            cur.execute(
                'UPDATE import_jobs SET cancel_requested = TRUE, heartbeat_at = NOW() '
                'WHERE group_id = %s AND status = ANY(%s)',
                (group_id, ['parsing', 'importing', 'finalizing', 'pending']))
        updated = _load_group(cur, group_id)
    return jsonify({'group': _group_dict(updated)})


@import_groups_bp.route('/importGroups/<group_id>/retry', methods=['POST'])
@require_permission('admin.bulk_import')
def retry_group(group_id):
    with get_db() as conn:
        cur = conn.cursor()
        row = _load_group(cur, group_id)
        if not row:
            return jsonify({'error': '任务组不存在'}), 404
        if row[1] not in TERMINAL_STATUSES:
            return jsonify({'error': '任务组尚未结束'}), 409

        cur.execute(
            "SELECT id, status, collection, branch_id, options FROM import_jobs "
            "WHERE group_id = %s ORDER BY group_seq, id", (group_id,))
        children = cur.fetchall()
        first_options = (children[0][4] if children else {}) or {}
        payload, code = lock_conflict(cur, first_options.get('lockScope'))
        if payload:
            return jsonify(payload), code
        reset = 0
        for job_id, status, collection, branch_id, _options in children:
            if status in ('completed',):
                continue
            lock = _branch_lock(cur, collection, branch_id)
            if lock:
                return jsonify({
                    'error': f'数据页 {collection} 的分支已被 {lock[1]} 锁定，无法重试'
                }), 403
            payload, code = _active_lock_conflict(cur, collection, branch_id)
            if payload:
                return jsonify(payload), code
            cur.execute(
                "UPDATE import_job_rows SET status='raw', error=NULL "
                "WHERE job_id = %s AND status = 'failed'", (job_id,))
            cur.execute(
                'SELECT count(*) FILTER (WHERE status = %s), count(*) '
                'FROM import_job_rows WHERE job_id = %s', ('imported', job_id))
            imported, total = cur.fetchone()
            cur.execute(
                "UPDATE import_jobs SET status='grouped', cancel_requested=FALSE, "
                "failed_count=0, imported_rows=%s, total_rows=%s, finished_at=NULL, "
                "error=NULL, import_run_id=NULL WHERE id=%s",
                (imported, total, job_id))
            reset += 1

        cur.execute(
            'SELECT count(*) FROM import_jobs WHERE group_id = %s AND status = %s',
            (group_id, 'completed'))
        done = cur.fetchone()[0]
        cur.execute(
            "UPDATE import_groups SET status='pending', cancel_requested=FALSE, "
            "error=NULL, finished_at=NULL, done_jobs=%s WHERE id=%s", (done, group_id))
        updated = _load_group(cur, group_id)
    return jsonify({'group': _group_dict(updated), 'resetJobs': reset})


@import_groups_bp.route('/importGroups/<group_id>', methods=['DELETE'])
@require_permission('admin.bulk_import')
def delete_group(group_id):
    with get_db() as conn:
        cur = conn.cursor()
        row = _load_group(cur, group_id)
        if not row:
            return jsonify({'error': '任务组不存在'}), 404
        if row[1] not in TERMINAL_STATUSES:
            return jsonify({'error': '任务组运行中，请先取消'}), 409
        cur.execute('SELECT id FROM import_jobs WHERE group_id = %s', (group_id,))
        job_ids = [r[0] for r in cur.fetchall()]
        if job_ids:
            cur.execute('DELETE FROM import_job_rows WHERE job_id = ANY(%s)', (job_ids,))
        cur.execute('DELETE FROM import_groups WHERE id = %s', (group_id,))
    for job_id in job_ids:
        remove_job_files(job_id)
    return jsonify({'ok': True})

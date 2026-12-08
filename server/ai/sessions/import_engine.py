"""服务端大文件导入引擎（M1）。

一个 import_jobs 行的完整生命周期：

    pending → parsing → importing → finalizing
            → completed | partial | failed | cancelled

设计要点
--------
* **staging 表是唯一真源**：解析产物落在 `import_job_rows`（UNLOGGED），导入
  阶段只按批读 staging，进程内存与文件大小无关。崩溃/重启后从未完成批次续跑
  （主表按 id upsert 幂等）。
* **依赖解析在导入阶段按批完成**：开始前按字段收集 staging 里的去重值，一次
  查询目标集合建映射（id / 主键值 / 显示值 → id）；同一 job 内的行（自引用）
  也纳入映射。不再像旧前端链路那样把目标集合全量拉进内存。
* **并发**：`IMPORT_CONCURRENCY` 个线程、各自独立连接，处理互不重叠的 seq
  切片。job 内重复 id / 重复主键在导入前用两条 SQL 标记失败，切片之间不会
  争同一行或同一主键。
* **webhook**：默认不逐条触发（百万行 × 每条 HTTP 不可接受），任务选项里
  显式打开 `fireWebhooks` 才逐条触发；这是新链路自己的语义，旧链路不变。
"""

import logging
import os
import shutil
import traceback
import uuid
from array import array
from concurrent.futures import ThreadPoolExecutor, as_completed
from datetime import datetime, timezone

import psycopg2
import psycopg2.extras
import psycopg2.pool

from db import get_db
from config import DB_CONFIG, DATA_FILES_ROOT
from ai.sessions.import_ids import derive_record_id
from ai.sessions.import_parser import iter_file_records, file_extension
from common.operation_log import get_page_info, log_operation
from common.search_text import compute_search_text
from data.sequences import allocate_sequence, reseed_sequences
from data.field_indexes import sql_literal

logger = logging.getLogger(__name__)

STAGING_BATCH = max(200, min(20000, int(os.getenv('IMPORT_STAGING_BATCH', '3000'))))
# 每批处理行数：大文件可通过 IMPORT_BATCH_SIZE 调大（100~20000）
IMPORT_BATCH = max(100, min(20000, int(os.getenv('IMPORT_BATCH_SIZE', '2000'))))
IMPORT_CONCURRENCY = max(1, int(os.getenv('IMPORT_CONCURRENCY', '2')))
# 导入批次的事务持久性开关。默认开启同步提交；设为 1 时每批
# SET LOCAL synchronous_commit=off（提交更快，进程崩溃不丢、机器掉电可能丢
# 最后几批——导入可重跑，属于可接受的吞吐换稳定性取舍）。
IMPORT_FAST_COMMIT = os.getenv('IMPORT_FAST_COMMIT', '0').strip() not in ('', '0', 'false', 'no')
# 失败明细落库上限：超过后仍标记行失败（重试可用），但不再存错误文本。
MAX_STORED_FAILURES = 10000
# JSON 是整体解析（无法流式），超过这个体积提示拆分文件。
MAX_JSON_FILE_BYTES = 200 * 1024 * 1024
# 同步到旧 import_run_failures 的条数上限（旧弹窗只做展示/重试）
MAX_LEGACY_FAILURE_ROWS = 2000

STAGING_ROOT = os.getenv('IMPORT_STAGING_ROOT') or os.path.join(DATA_FILES_ROOT, 'import-staging')


class ImportCancelled(Exception):
    pass


# ---------------------------------------------------------------------------
# 路径与 job 读写
# ---------------------------------------------------------------------------

def _job_dir(job_id):
    return os.path.join(STAGING_ROOT, job_id)


def ensure_job_dir(job_id):
    path = _job_dir(job_id)
    os.makedirs(path, exist_ok=True)
    return path


def job_dir(job_id):
    """只读访问：不创建目录（路由查分片数时用）。"""
    return _job_dir(job_id)


def part_path(job_id, file_id, index):
    return os.path.join(_job_dir(job_id), f'{file_id}.part.{index}')


def final_path(job_id, file_id, filename):
    ext = file_extension(filename) or 'bin'
    return os.path.join(_job_dir(job_id), f'{file_id}.{ext}')


def remove_job_files(job_id):
    path = _job_dir(job_id)
    if os.path.isdir(path):
        shutil.rmtree(path, ignore_errors=True)


_JOB_COLUMNS = (
    'id, page_id, collection, branch_id, status, options, total_files, '
    'total_rows, parsed_rows, imported_rows, created_count, updated_count, '
    'failed_count, error, cancel_requested, created_by, started_at'
)
_JOB_KEYS = (
    'id', 'page_id', 'collection', 'branch_id', 'status', 'options', 'total_files',
    'total_rows', 'parsed_rows', 'imported_rows', 'created_count', 'updated_count',
    'failed_count', 'error', 'cancel_requested', 'created_by', 'started_at',
)


def _load_job(job_id):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(f'SELECT {_JOB_COLUMNS} FROM import_jobs WHERE id = %s', (job_id,))
        row = cur.fetchone()
    if not row:
        return None
    job = dict(zip(_JOB_KEYS, row))
    job['options'] = job['options'] or {}
    return job


def _set_status(job_id, status, **extra):
    sets = ['status = %s', 'heartbeat_at = NOW()']
    params = [status]
    for key, value in extra.items():
        sets.append(f'{key} = %s')
        params.append(value)
    params.append(job_id)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(f'UPDATE import_jobs SET {", ".join(sets)} WHERE id = %s', params)


def _heartbeat(job_id):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute('UPDATE import_jobs SET heartbeat_at = NOW() WHERE id = %s', (job_id,))


def _cancel_requested(cur, job_id):
    cur.execute('SELECT cancel_requested FROM import_jobs WHERE id = %s', (job_id,))
    row = cur.fetchone()
    return bool(row and row[0])


def _raise_if_cancelled(cur, job_id):
    if _cancel_requested(cur, job_id):
        raise ImportCancelled()


def _chunk(items, size):
    for i in range(0, len(items), size):
        yield items[i:i + size]


# ---------------------------------------------------------------------------
# 分片装配
# ---------------------------------------------------------------------------

def assemble_chunks(job_id, file_row):
    """校验分片齐全并拼成最终文件，返回最终路径。"""
    file_id, filename = file_row['id'], file_row['file_name']
    chunks_total, expected_bytes = file_row['chunks_total'], file_row['file_bytes']
    target = final_path(job_id, file_id, filename)
    parts = [part_path(job_id, file_id, i) for i in range(chunks_total)]
    missing = [i for i, p in enumerate(parts) if not os.path.isfile(p)]
    if missing:
        raise ValueError(f'文件「{filename}」分片缺失：{missing[:10]}')

    os.makedirs(os.path.dirname(target), exist_ok=True)
    total = 0
    with open(target, 'wb') as out:
        for p in parts:
            with open(p, 'rb') as fh:
                shutil.copyfileobj(fh, out, length=1024 * 1024)
            total += os.path.getsize(p)
    if expected_bytes and total != expected_bytes:
        raise ValueError(
            f'文件「{filename}」大小校验失败：收到 {total} 字节，声明 {expected_bytes} 字节')
    return target


# ---------------------------------------------------------------------------
# 解析阶段
# ---------------------------------------------------------------------------

def _load_fields(cur, collection, skip_validation=False):
    page_name, fields = get_page_info(cur, collection)
    # 懒引用：这些 helper 目前住在 routes/dynamic.py（不搬动存量代码）
    from routes.dynamic import get_primary_key_fields, get_validation_script
    pk_fields = get_primary_key_fields(cur, collection)
    validation_script = None if skip_validation else get_validation_script(cur, collection)
    return page_name, fields, pk_fields, validation_script


def _file_rows(job_id):
    with get_db() as conn:
        cur = conn.cursor(cursor_factory=psycopg2.extras.RealDictCursor)
        cur.execute(
            'SELECT id, job_id, seq, file_name, stored_path, file_bytes, chunks_total, '
            'status, total_rows FROM import_job_files WHERE job_id = %s ORDER BY seq',
            (job_id,),
        )
        return cur.fetchall()


def _apply_fast_commit(cur):
    if not IMPORT_FAST_COMMIT:
        return
    try:
        cur.execute('SET LOCAL synchronous_commit = off')
    except Exception:
        logger.warning('SET LOCAL synchronous_commit failed; fallback to sync commit')


def _flush_staging(rows):
    with get_db() as conn:
        cur = conn.cursor()
        # staging 是可重解析的中间产物（UNLOGGED + 原始文件保留），丢批次只会
        # 让解析重来。这里始终关闭同步提交：否则每批一次 fsync，10 万行在
        # Windows/机械盘上仅解析入库就要 70s+（实测）。业务数据的导入批次
        # 仍由 IMPORT_FAST_COMMIT 控制，默认同步提交。
        cur.execute('SET LOCAL synchronous_commit = off')
        psycopg2.extras.execute_values(
            cur,
            'INSERT INTO import_job_rows (job_id, file_id, seq, record_id, payload, status, error) '
            'VALUES %s',
            rows, page_size=STAGING_BATCH)


def _parse_phase(job, fields, pk_fields):
    job_id = job['id']
    collection = job['collection']

    for f in _file_rows(job_id):
        if f['status'] == 'parsed':
            continue

        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE import_jobs SET status='parsing', heartbeat_at=NOW() WHERE id=%s",
                (job_id,))
            # 未完成/中断的文件先清空已写入的行，再从头解析（可重入）
            cur.execute(
                'DELETE FROM import_job_rows WHERE job_id = %s AND file_id = %s',
                (job_id, f['id']))
            cur.execute(
                'SELECT COALESCE(MAX(seq), -1) + 1 FROM import_job_rows WHERE job_id = %s',
                (job_id,))
            next_seq = cur.fetchone()[0]
            # parsed_rows 以 staging 实际行数为准（中断重入时可能多算过）
            cur.execute('SELECT count(*) FROM import_job_rows WHERE job_id = %s', (job_id,))
            staging_rows = cur.fetchone()[0]
            cur.execute(
                'UPDATE import_jobs SET parsed_rows = %s WHERE id = %s',
                (staging_rows, job_id))
            cur.execute(
                "UPDATE import_job_files SET status='parsing', error=NULL, total_rows=0 "
                'WHERE id = %s', (f['id'],))

        path = assemble_chunks(job_id, f)
        if file_extension(f['file_name']) == 'json' and \
                os.path.getsize(path) > MAX_JSON_FILE_BYTES:
            raise ValueError(
                f'JSON 文件「{f["file_name"]}」超过 '
                f'{MAX_JSON_FILE_BYTES // (1024 * 1024)}MB，请拆分为多个文件后再导入')

        count = 0
        pending = []
        try:
            for record in iter_file_records(path, f['file_name'], fields):
                record_id = derive_record_id(collection, record, pk_fields, count)
                pending.append((job_id, f['id'], next_seq, record_id,
                                psycopg2.extras.Json(record), 'raw', None))
                next_seq += 1
                count += 1
                if len(pending) >= STAGING_BATCH:
                    _flush_staging(pending)
                    with get_db() as conn:
                        cur = conn.cursor()
                        _raise_if_cancelled(cur, job_id)
                        cur.execute(
                            'UPDATE import_jobs SET parsed_rows = parsed_rows + %s, '
                            'heartbeat_at = NOW() WHERE id = %s',
                            (len(pending), job_id))
                    pending = []
            if pending:
                _flush_staging(pending)
                with get_db() as conn:
                    cur = conn.cursor()
                    cur.execute(
                        'UPDATE import_jobs SET parsed_rows = parsed_rows + %s, '
                        'heartbeat_at = NOW() WHERE id = %s', (len(pending), job_id))
        except ImportCancelled:
            raise
        except Exception as exc:
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE import_job_files SET status='failed', error=%s WHERE id=%s",
                    (str(exc)[:2000], f['id']))
            raise

        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE import_job_files SET status='parsed', total_rows=%s WHERE id=%s",
                (count, f['id']))
            cur.execute('UPDATE import_jobs SET heartbeat_at = NOW() WHERE id = %s', (job_id,))


# ---------------------------------------------------------------------------
# 导入前去重（job 内重复 id / 重复主键）
# ---------------------------------------------------------------------------

def _mark_seqs_failed(cur, job_id, seqs, reason):
    """把一批 seq 标记为失败（分块，避免超长参数）。返回标记数。"""
    total = 0
    for part in _chunk(list(seqs), 2000):
        cur.execute(
            "UPDATE import_job_rows SET status = 'failed', error = %s "
            'WHERE job_id = %s AND seq = ANY(%s)',
            (reason[:1000], job_id, part))
        total += cur.rowcount
    return total


def _mark_intra_job_duplicates(job, pk_fields):
    """标记文件内重复 id / 重复主键。

    刻意不用 `UPDATE ... FROM (窗口 CTE)`：那条语句在 UNLOGGED staging 上
    统计信息不足时可能退化成嵌套循环 + 反复全表扫描（10 万行实测卡住 10 分钟）。
    改成「先 SELECT 出重复 seq，再按 seq 分块 UPDATE」——重复行通常极少，
    更新是主键等值定位，与表大小无关。
    """
    job_id = job['id']
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            'SELECT seq FROM ('
            '  SELECT seq, row_number() OVER (PARTITION BY record_id ORDER BY seq) AS rn'
            "  FROM import_job_rows WHERE job_id = %s AND status = 'raw'"
            ') t WHERE rn > 1', (job_id,))
        dup_id_seqs = [r[0] for r in cur.fetchall()]

        dup_pk_seqs = []
        if pk_fields:
            # 主键比较键：NULL 与真实值要区分开（与 routes.dynamic 的 _PK_* 语义一致）
            key_expr = 'ARRAY[' + ', '.join(
                f"COALESCE(payload->>{sql_literal(f)}, E'\\x02')" for f in pk_fields) + ']'
            cur.execute(
                f'SELECT seq FROM ('
                f'  SELECT seq, row_number() OVER (PARTITION BY {key_expr} ORDER BY seq) AS rn'
                f"  FROM import_job_rows WHERE job_id = %s AND status = 'raw'"
                f') t WHERE rn > 1', (job_id,))
            dup_pk_seqs = [r[0] for r in cur.fetchall()]

        dup_ids = _mark_seqs_failed(cur, job_id, dup_id_seqs, 'ID 重复（文件内）')
        dup_pk = _mark_seqs_failed(cur, job_id, dup_pk_seqs, '主键重复（文件内）')

        if dup_ids or dup_pk:
            cur.execute(
                'UPDATE import_jobs SET failed_count = failed_count + %s WHERE id = %s',
                (dup_ids + dup_pk, job_id))
        cur.execute('SELECT count(*) FROM import_job_rows WHERE job_id = %s', (job_id,))
        total = cur.fetchone()[0]
        cur.execute('UPDATE import_jobs SET total_rows = %s WHERE id = %s', (total, job_id))
        # 给 planner 一份新鲜统计（staging 是 UNLOGGED，自动 analyze 可能滞后）
        cur.execute('ANALYZE import_job_rows')
    return dup_ids + dup_pk


def _mark_db_pk_conflicts(job, pk_fields):
    """导入前一次性标记「主键与库中其它记录冲突」的 staging 行。

    旧实现是每批调用 find_existing_pk_conflicts —— 每批一次 `data->>'pk'`
    表达式全表扫描，批数 × 表大小 = O(N²)（大文件导入慢的主因之一）。
    这里改成 staging 与 dynamic_data 的一次 hash join：同 id 的自更新用
    `d.id <> r.record_id` 排除，不同记录撞同一组主键值才标记失败。
    """
    if not pk_fields:
        return 0
    job_id, collection, branch_id = job['id'], job['collection'], job['branch_id']

    def key_expr(col):
        return " || E'\\x1f' || ".join(
            f"(CASE WHEN {col}->>{sql_literal(f)} IS NULL THEN E'\\x02' "
            f"ELSE E'\\x01' || ({col}->>{sql_literal(f)}) END)"
            for f in pk_fields)

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            f'SELECT r.seq FROM import_job_rows r '
            f'JOIN dynamic_data d ON d.collection = %s AND d.branch_id = %s '
            f'  AND d.id <> r.record_id '
            f"WHERE r.job_id = %s AND r.status = 'raw' "
            f'  AND ({key_expr("d.data")}) = ({key_expr("r.payload")})',
            (collection, branch_id, job_id))
        seqs = [r[0] for r in cur.fetchall()]
        if not seqs:
            return 0
        marked = _mark_seqs_failed(cur, job_id, seqs, '主键重复：与已有记录冲突')
        if marked:
            cur.execute(
                'UPDATE import_jobs SET failed_count = failed_count + %s WHERE id = %s',
                (marked, job_id))
    return marked


# ---------------------------------------------------------------------------
# 依赖解析上下文
# ---------------------------------------------------------------------------

def _target_pk_field(cur, collection):
    from routes.dynamic import get_primary_key_fields
    fields = get_primary_key_fields(cur, collection)
    return fields[0] if fields else None


def _distinct_values(cur, job_id, field_name, multi):
    if multi:
        cur.execute(
            "SELECT DISTINCT v FROM import_job_rows r "
            "CROSS JOIN LATERAL jsonb_array_elements_text("
            "  CASE WHEN jsonb_typeof(r.payload->%s) = 'array' "
            "       THEN r.payload->%s ELSE '[]'::jsonb END) AS v "
            "WHERE r.job_id = %s AND r.status <> 'failed'",
            (field_name, field_name, job_id))
    else:
        cur.execute(
            "SELECT DISTINCT r.payload->>%s FROM import_job_rows r "
            "WHERE r.job_id = %s AND r.status <> 'failed' AND r.payload ? %s",
            (field_name, job_id, field_name))
    return [r[0] for r in cur.fetchall() if r[0] not in (None, '')]


def _lookup_target(cur, target, branch_id, values, pk_field, display_field):
    """按去重值查目标集合，返回 (id_set, pk_map, disp_map)。分块查询避免超长 ANY。"""
    id_set, pk_map, disp_map = set(), {}, {}
    for part in _chunk(values, 5000):
        clauses, params = [], []
        if pk_field:
            clauses.append('data->>%s = ANY(%s)')
            params.extend([pk_field, part])
        if display_field:
            clauses.append('data->>%s = ANY(%s)')
            params.extend([display_field, part])
        if not clauses:
            continue
        cur.execute(
            'SELECT id, data->>%s, data->>%s FROM dynamic_data '
            'WHERE collection = %s AND branch_id = %s AND (' + ' OR '.join(clauses) + ')',
            [pk_field or 'id', display_field or 'id', target, branch_id] + params)
        for rid, pk_val, disp_val in cur.fetchall():
            id_set.add(rid)
            if pk_val:
                pk_map[pk_val] = rid
            if disp_val:
                disp_map[disp_val] = rid

    # 「值本身已经是内部 id」也要认（前端 idSet 语义）
    for part in _chunk(values, 5000):
        cur.execute(
            'SELECT id FROM dynamic_data WHERE collection = %s AND branch_id = %s '
            'AND id = ANY(%s)', (target, branch_id, part))
        id_set.update(r[0] for r in cur.fetchall())
    return id_set, pk_map, disp_map


def _merge_self_rows(cur, job_id, entry, pk_field, multi=False):
    """自引用：把本 job 的行也纳入 id/主键映射（DB 已有值优先）。"""
    if not pk_field:
        cur.execute(
            'SELECT record_id FROM import_job_rows WHERE job_id = %s AND status <> %s',
            (job_id, 'failed'))
        for (record_id,) in cur.fetchall():
            entry['id_set'].add(record_id)
        return

    cur.execute(
        'SELECT record_id, payload->>%s FROM import_job_rows '
        'WHERE job_id = %s AND status <> %s', (pk_field, job_id, 'failed'))
    for record_id, pk_val in cur.fetchall():
        entry['id_set'].add(record_id)
        if pk_val in (None, ''):
            continue
        pk_val = str(pk_val)
        if multi:
            entry['pk_map'].setdefault(pk_val, []).append(record_id)
        else:
            entry['pk_map'].setdefault(pk_val, record_id)


def _collection_option_map(cur, job_id, fname, target, branch_id,
                           label_field, value_field):
    values = _distinct_values(cur, job_id, fname, multi=False)
    mapping = {}
    if not values:
        return mapping
    for part in _chunk(values, 5000):
        label_expr = 'id' if label_field == 'id' else 'data->>%s'
        value_expr = 'id' if value_field == 'id' else 'data->>%s'
        select_params = []
        if label_field != 'id':
            select_params.append(label_field)
        if value_field != 'id':
            select_params.append(value_field)
        where_params = []
        if label_field != 'id':
            where_params.append(label_field)
        cur.execute(
            f'SELECT {label_expr} AS label, {value_expr} AS value FROM dynamic_data '
            'WHERE collection = %s AND branch_id = %s AND '
            f'({label_expr}) = ANY(%s)',
            select_params + [target, branch_id] + where_params + [part])
        for label, value in cur.fetchall():
            if label not in (None, ''):
                mapping[str(label)] = value
    return mapping


def _merge_self_options(cur, job_id, label_field, value_field, mapping):
    select_label = 'record_id' if label_field == 'id' else f'payload->>{sql_literal(label_field)}'
    select_value = 'record_id' if value_field == 'id' else f'payload->>{sql_literal(value_field)}'
    cur.execute(
        f'SELECT {select_label}, {select_value} FROM import_job_rows '
        'WHERE job_id = %s AND status <> %s', (job_id, 'failed'))
    for label, value in cur.fetchall():
        if label in (None, ''):
            continue
        if value in (None, ''):
            continue
        mapping.setdefault(str(label), value)


def _build_ctx(cur, job, fields):
    """为 relation / reference / quoteSelect / collection-select 字段建映射。"""
    job_id, collection, branch_id = job['id'], job['collection'], job['branch_id']
    ctx = {'relation': {}, 'reference': {}, 'quote': {}, 'collection_select': {}}

    for field in fields or []:
        ct = field.get('controlType')
        fname = field.get('fieldName')
        if not fname:
            continue

        if ct == 'relation' and field.get('relationConfig'):
            cfg = field['relationConfig']
            target = cfg.get('targetCollection')
            if not target:
                continue
            pk_field = _target_pk_field(cur, target)
            values = _distinct_values(cur, job_id, fname, multi=True)
            entry = {'id_set': set(), 'pk_map': {}, 'disp_map': {}}
            if values:
                entry['id_set'], entry['pk_map'], entry['disp_map'] = _lookup_target(
                    cur, target, branch_id, values, pk_field, cfg.get('displayField'))
            if target == collection:
                _merge_self_rows(cur, job_id, entry, pk_field)
            ctx['relation'][fname] = entry

        elif ct == 'reference' and field.get('referenceConfig'):
            cfg = field['referenceConfig']
            target = cfg.get('targetCollection')
            if not target:
                continue
            pk_field = _target_pk_field(cur, target)
            values = _distinct_values(cur, job_id, fname, multi=False)
            entry = {'id_set': set(), 'pk_map': {}, 'disp_map': {}}
            if values:
                entry['id_set'], entry['pk_map'], entry['disp_map'] = _lookup_target(
                    cur, target, branch_id, values, pk_field, cfg.get('displayField'))
            if target == collection:
                _merge_self_rows(cur, job_id, entry, pk_field)
            ctx['reference'][fname] = entry

        elif ct == 'quoteSelect' and field.get('quoteConfig'):
            cfg = field['quoteConfig']
            target = cfg.get('targetCollection')
            if not target:
                continue
            pk_field = _target_pk_field(cur, target)
            values = _distinct_values(cur, job_id, fname, multi=True)
            entry = {'id_set': set(), 'pk_map': {}, 'disp_map': {}}
            if values:
                id_set, pk_map, disp_map = _lookup_target(
                    cur, target, branch_id, values, pk_field, cfg.get('displayField'))
                entry['id_set'] = id_set
                entry['pk_map'] = {k: [v] for k, v in pk_map.items()}
                entry['disp_map'] = {k: [v] for k, v in disp_map.items()}
            if target == collection:
                _merge_self_rows(cur, job_id, entry, pk_field, multi=True)
            ctx['quote'][fname] = entry

        elif ct in ('select', 'multiSelect', 'radio', 'checkbox'):
            source = field.get('optionsSource') or {}
            if source.get('type') != 'collection' or not source.get('collection'):
                continue
            target = source['collection']
            label_field = source.get('labelField') or 'id'
            value_field = source.get('valueField') or 'id'
            mapping = _collection_option_map(
                cur, job_id, fname, target, branch_id, label_field, value_field)
            if target == collection:
                _merge_self_options(cur, job_id, label_field, value_field, mapping)
            ctx['collection_select'][fname] = mapping

    return ctx


# ---------------------------------------------------------------------------
# 行级解析
# ---------------------------------------------------------------------------

def _resolve_multi(values, entry, keep_unresolved):
    out, seen = [], set()
    for value in values:
        value = str(value)
        ids = None
        if value in entry['id_set']:
            ids = [value]
        elif value in entry['pk_map']:
            ids = entry['pk_map'][value]
        elif value in entry['disp_map']:
            ids = entry['disp_map'][value]
        if ids is None:
            if keep_unresolved and value not in seen:
                seen.add(value)
                out.append(value)
            continue
        # relation/reference 的映射值是单个 id（str），quote 是 id 列表；
        # 统一成列表，否则 for 循环会把字符串拆成单个字符。
        if isinstance(ids, str):
            ids = [ids]
        for rid in ids:
            if rid not in seen:
                seen.add(rid)
                out.append(rid)
    return out


def _resolve_payload(payload, field_meta, ctx):
    """payload（文件原始值）→ (data 存 JSONB, relations 存 data_relations)。

    规则与前端 importPageRecords 的各 resolve* 方法逐条对齐：
    relation 未命中丢弃；reference 未命中保留原值；quote 未命中保留原值；
    collection-select 未命中保留原值。
    """
    payload = payload or {}
    relation_fields = field_meta['relation_fields']
    data = {k: v for k, v in payload.items() if k not in relation_fields}
    relations = {}

    for fname in field_meta['relation_names']:
        values = payload.get(fname)
        if isinstance(values, list) and values:
            ids = _resolve_multi(values, ctx['relation'][fname], keep_unresolved=False)
            if ids:
                relations[fname] = ids

    for fname in field_meta['reference_names']:
        value = payload.get(fname)
        if value in (None, ''):
            continue
        resolved = _resolve_multi([value], ctx['reference'][fname], keep_unresolved=True)
        data[fname] = resolved[0] if resolved else value

    for fname in field_meta['quote_names']:
        values = payload.get(fname)
        if isinstance(values, list) and values:
            data[fname] = _resolve_multi(values, ctx['quote'][fname], keep_unresolved=True)

    for fname, mapping in ctx['collection_select'].items():
        value = payload.get(fname)
        if value in (None, ''):
            continue
        field = field_meta['fields_by_name'].get(fname) or {}
        if field.get('controlType') in ('multiSelect', 'checkbox') and isinstance(value, list):
            data[fname] = [mapping.get(str(v), v) for v in value]
        else:
            data[fname] = mapping.get(str(value), value)

    return data, relations


def _relation_row_values(collection, branch_id, record_id, relations,
                         fields_by_name, pending_relations):
    forward, reverse = [], []
    for fname, ids in relations.items():
        field = fields_by_name.get(fname) or {}
        cfg = field.get('relationConfig') or {}
        target_collection = cfg.get('targetCollection')
        target_field = cfg.get('targetField')
        if not target_collection:
            continue
        for rid in ids:
            forward.append((collection, record_id, fname, target_collection, rid, branch_id))
            if target_field:
                reverse.append((target_collection, rid, target_field,
                                collection, record_id, branch_id))

    for rel in pending_relations or []:
        fname = rel.get('fieldName')
        target_collection = rel.get('targetCollection')
        target_field = rel.get('targetField')
        for rid in rel.get('ids') or []:
            forward.append((collection, record_id, fname, target_collection, rid, branch_id))
            if target_field:
                reverse.append((target_collection, rid, target_field,
                                collection, record_id, branch_id))
    return forward, reverse


# ---------------------------------------------------------------------------
# 导入阶段
# ---------------------------------------------------------------------------

def _raw_seq_list(job_id):
    """一次性取出待导入 seq 列表（array('q')，百万行约 8MB）。"""
    out = array('q')
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT seq FROM import_job_rows WHERE job_id = %s AND status = 'raw' ORDER BY seq",
            (job_id,))
        for (seq,) in cur.fetchall():
            out.append(seq)
    return out


def _import_pool():
    return psycopg2.pool.ThreadedConnectionPool(
        minconn=1, maxconn=IMPORT_CONCURRENCY + 1, **DB_CONFIG)


def _process_batch(conn, job, field_meta, pk_fields, validation_script, ctx, seqs,
                   fire_webhooks, operator):
    job_id, collection, branch_id = job['id'], job['collection'], job['branch_id']
    seqs = list(seqs)
    cur = conn.cursor()
    _apply_fast_commit(cur)

    cur.execute(
        'SELECT failed_count FROM import_jobs WHERE id = %s', (job_id,))
    base_failed = cur.fetchone()[0] or 0
    _raise_if_cancelled(cur, job_id)

    cur.execute(
        'SELECT seq, file_id, record_id, payload FROM import_job_rows '
        'WHERE job_id = %s AND seq = ANY(%s) AND status = %s ORDER BY seq',
        (job_id, seqs, 'raw'))
    rows = cur.fetchall()
    if not rows:
        return {'created': 0, 'updated': 0, 'failed': 0}

    existing_ids = set()
    for part in _chunk([r[2] for r in rows], 5000):
        cur.execute(
            'SELECT id FROM dynamic_data WHERE collection = %s AND branch_id = %s '
            'AND id = ANY(%s)', (collection, branch_id, part))
        existing_ids.update(x[0] for x in cur.fetchall())

    prepared, failures = [], []
    for seq, file_id, record_id, payload in rows:
        try:
            data, relations = _resolve_payload(payload, field_meta, ctx)
        except Exception as exc:  # 单行解析异常不应中断整批
            failures.append((seq, f'字段解析失败：{exc}'))
            continue

        prepared.append({
            'seq': seq, 'file_id': file_id, 'record_id': record_id,
            'data': data, 'relations': relations, 'pending': [],
            'is_update': record_id in existing_ids,
        })

    # autoSequence：整批一次取号再分配。逐行 allocate_sequence 会在同一计数行上
    # 反复 FOR UPDATE，把并发批次串行化（每笔锁到事务提交才释放）。
    for field in field_meta['sequence_fields']:
        fname = field['fieldName']
        needy = [p for p in prepared if p['data'].get(fname) in (None, '')]
        if not needy:
            continue
        cfg = field.get('sequenceConfig') or {}
        values = allocate_sequence(
            cur, collection, branch_id, fname, cfg.get('prefix', ''),
            len(str(cfg.get('max', 999))), count=len(needy))
        for p, value in zip(needy, values):
            p['data'][fname] = value

    if validation_script:
        from data.script_runner import run_validation_script
        kept = []
        for p in prepared:
            try:
                errors, _warnings, pending = run_validation_script(
                    validation_script, p['data'], 'create', None,
                    field_meta['fields'], collection, conn)
            except Exception as exc:
                failures.append((p['seq'], f'校验脚本执行错误：{exc}'))
                continue
            if errors:
                failures.append((p['seq'], '；'.join(str(e) for e in errors)))
                continue
            p['pending'] = pending or []
            kept.append(p)
        prepared = kept

    created = updated = 0
    file_counts = {}
    if prepared:
        values = [(
            p['record_id'], collection, psycopg2.extras.Json(p['data']), branch_id,
            compute_search_text(p['data'], field_meta['fields']),
        ) for p in prepared]
        psycopg2.extras.execute_values(
            cur,
            'INSERT INTO dynamic_data (id, collection, data, branch_id, search_text) VALUES %s '
            'ON CONFLICT (id, branch_id) DO UPDATE SET '
            '  data = EXCLUDED.data, search_text = EXCLUDED.search_text, '
            '  updated_at = NOW(), version = dynamic_data.version + 1',
            values, page_size=IMPORT_BATCH)
        created = sum(1 for p in prepared if not p['is_update'])
        updated = len(prepared) - created

        forward, reverse = [], []
        for p in prepared:
            f, r = _relation_row_values(
                collection, branch_id, p['record_id'], p['relations'],
                field_meta['fields_by_name'], p['pending'])
            forward.extend(f)
            reverse.extend(r)
        for part in _chunk(forward, 5000):
            psycopg2.extras.execute_values(
                cur,
                'INSERT INTO data_relations (collection, record_id, field_name, '
                'related_collection, related_id, branch_id) VALUES %s ON CONFLICT DO NOTHING',
                part)
        for part in _chunk(reverse, 5000):
            psycopg2.extras.execute_values(
                cur,
                'INSERT INTO data_relations (collection, record_id, field_name, '
                'related_collection, related_id, branch_id) VALUES %s ON CONFLICT DO NOTHING',
                part)

        cur.execute(
            "UPDATE import_job_rows SET status = 'imported' WHERE job_id = %s AND seq = ANY(%s)",
            (job_id, [p['seq'] for p in prepared]))
        for p in prepared:
            c = file_counts.setdefault(p['file_id'], {'imported': 0, 'created': 0, 'updated': 0})
            c['imported'] += 1
            c['created' if not p['is_update'] else 'updated'] += 1

    for offset, (seq, reason) in enumerate(failures):
        if base_failed + offset < MAX_STORED_FAILURES:
            stored = reason[:1000]
        else:
            stored = f'（失败明细过多，仅保留前 {MAX_STORED_FAILURES} 条）'
        cur.execute(
            "UPDATE import_job_rows SET status = 'failed', error = %s "
            'WHERE job_id = %s AND seq = %s', (stored, job_id, seq))

    for file_id, c in file_counts.items():
        cur.execute(
            'UPDATE import_job_files SET imported_rows = imported_rows + %s, '
            'created_count = created_count + %s, updated_count = updated_count + %s, '
            'failed_count = failed_count + %s WHERE id = %s',
            (c['imported'], c['created'], c['updated'], 0, file_id))
    # 每文件失败数：按 file_id 统计（本批失败行来自哪个文件）
    if failures:
        cur.execute(
            "SELECT file_id, count(*) FROM import_job_rows "
            "WHERE job_id = %s AND seq = ANY(%s) AND status = 'failed' GROUP BY file_id",
            (job_id, [seq for seq, _ in failures]))
        for file_id, count in cur.fetchall():
            cur.execute(
                'UPDATE import_job_files SET failed_count = failed_count + %s WHERE id = %s',
                (count, file_id))

    cur.execute(
        'UPDATE import_jobs SET imported_rows = imported_rows + %s, '
        'created_count = created_count + %s, updated_count = updated_count + %s, '
        'failed_count = failed_count + %s, heartbeat_at = NOW() WHERE id = %s',
        (len(prepared), created, updated, len(failures), job_id))

    if fire_webhooks and prepared:
        try:
            from collab.webhook_engine import fire_webhooks
            for p in prepared:
                event = 'update' if p['is_update'] else 'create'
                fire_webhooks(event, collection, p['record_id'], None, p['data'],
                              operator, branch_id=branch_id)
        except Exception:
            logger.exception('import webhook firing failed job=%s', job_id)

    return {'created': created, 'updated': updated, 'failed': len(failures)}


def _run_import(job, field_meta, pk_fields, validation_script, ctx, fire_webhooks):
    seqs = _raw_seq_list(job['id'])
    if not seqs:
        return
    slices = list(_chunk(seqs, IMPORT_BATCH))
    operator = job.get('created_by') or ''
    pool = _import_pool()
    cancelled = False
    try:
        def work(slice_):
            conn = pool.getconn()
            try:
                stats = _process_batch(
                    conn, job, field_meta, pk_fields, validation_script, ctx,
                    slice_, fire_webhooks, operator)
                conn.commit()
                return stats
            except Exception:
                conn.rollback()
                raise
            finally:
                pool.putconn(conn)

        with ThreadPoolExecutor(max_workers=IMPORT_CONCURRENCY) as executor:
            futures = [executor.submit(work, s) for s in slices]
            for future in as_completed(futures):
                try:
                    future.result()
                except ImportCancelled:
                    cancelled = True
                except Exception:
                    logger.exception('import batch failed job=%s', job['id'])
                    raise
    finally:
        pool.closeall()
    if cancelled:
        raise ImportCancelled()
    _heartbeat(job['id'])


# ---------------------------------------------------------------------------
# 收尾
# ---------------------------------------------------------------------------

def _write_import_run(cur, job, page_name):
    """向旧 import_runs 追加一条汇总行（只增不改，旧历史弹窗可见）。"""
    status = 'success' if job['failed_count'] == 0 else 'partial'
    run_id = f'imprun-{uuid.uuid4().hex[:12]}'
    names = [f['file_name'] for f in _file_rows(job['id'])]
    file_name = ', '.join(names)[:500] or '(服务端导入)'
    cur.execute(
        'INSERT INTO import_runs (id, page_id, collection, branch_id, file_name, '
        'success_count, created_count, updated_count, failed_count, status, operator) '
        'VALUES (%s, %s, %s, %s, %s, %s, %s, %s, %s, %s, %s)',
        (run_id, job['page_id'], job['collection'], job['branch_id'], file_name,
         job['imported_rows'], job['created_count'], job['updated_count'],
         job['failed_count'], status, job['created_by']))

    cur.execute(
        "SELECT record_id, payload, error FROM import_job_rows "
        "WHERE job_id = %s AND status = 'failed' ORDER BY seq LIMIT %s",
        (job['id'], MAX_LEGACY_FAILURE_ROWS))
    values = [
        (f'imprunf-{uuid.uuid4().hex[:12]}', run_id, record_id,
         psycopg2.extras.Json(payload or {}),
         psycopg2.extras.Json({'id': record_id, 'data': payload or {}, 'relations': {}}),
         (error or '导入失败')[:1000])
        for record_id, payload, error in cur.fetchall()
    ]
    if values:
        psycopg2.extras.execute_values(
            cur,
            'INSERT INTO import_run_failures '
            '(id, run_id, record_id, original_record, payload, reason) VALUES %s',
            values)
    return run_id


def _finalize(job_id, page_name, cancelled=False):
    job = _load_job(job_id)
    if not job:
        return 'failed'
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT count(*) FILTER (WHERE status='imported'), "
            "       count(*) FILTER (WHERE status='failed') "
            'FROM import_job_rows WHERE job_id = %s', (job_id,))
        imported, failed = cur.fetchone()
        cur.execute(
            'UPDATE import_jobs SET imported_rows = %s, failed_count = %s, '
            'heartbeat_at = NOW() WHERE id = %s', (imported, failed, job_id))
        job['imported_rows'], job['failed_count'] = imported, failed

        if imported:
            reseed_sequences(cur, collections=[job['collection']],
                             branch_id=job['branch_id'])

        run_id = None
        if imported > 0 or failed > 0:
            run_id = _write_import_run(cur, job, page_name)
        if imported:
            summary = (f'{job["created_count"]} 条记录' if not job['updated_count']
                       else f'新增 {job["created_count"]} 条 / 更新 {job["updated_count"]} 条')
            log_operation('create', 'dynamic_data', job['collection'],
                          summary, f'服务端导入{page_name}「{summary}」',
                          branch_id=job['branch_id'])

        if cancelled:
            status = 'cancelled'
        elif failed == 0:
            status = 'completed'
        elif imported > 0:
            status = 'partial'
        else:
            status = 'failed'
        cur.execute(
            'UPDATE import_jobs SET status = %s, finished_at = NOW(), '
            'import_run_id = %s WHERE id = %s', (status, run_id, job_id))
    return status


# ---------------------------------------------------------------------------
# 入口
# ---------------------------------------------------------------------------

def run_job(job_id):
    """执行一条 import_jobs 行。由 worker 认领后调用（同步、可能耗时很久）。"""
    job = _load_job(job_id)
    if not job:
        logger.warning('import job %s disappeared before run', job_id)
        return

    from ai.sessions.import_lock import (
        mark_active, mark_inactive, mark_system_active, mark_system_inactive,
    )
    lock_scope = (job.get('options') or {}).get('lockScope')
    if lock_scope == 'system':
        mark_system_active(job_id)
    else:
        mark_active(job['collection'], job['branch_id'])

    page_name = job['collection']
    options = job.get('options') or {}
    try:
        with get_db() as conn:
            cur = conn.cursor()
            page_name, fields, pk_fields, validation_script = _load_fields(
                cur, job['collection'], skip_validation=bool(options.get('skipValidation')))
            cur.execute(
                "UPDATE import_jobs SET status='parsing', "
                "started_at=COALESCE(started_at, NOW()), finished_at=NULL, "
                "error=NULL, heartbeat_at=NOW() WHERE id=%s", (job_id,))

        fields = fields or []
        fields_by_name = {f['fieldName']: f for f in fields if f.get('fieldName')}
        field_meta = {
            'fields': fields,
            'fields_by_name': fields_by_name,
            'relation_fields': {f['fieldName'] for f in fields
                                if f.get('controlType') == 'relation' and f.get('fieldName')},
            'relation_names': [f['fieldName'] for f in fields
                               if f.get('controlType') == 'relation' and f.get('fieldName')],
            'reference_names': [f['fieldName'] for f in fields
                                if f.get('controlType') == 'reference' and f.get('fieldName')],
            'quote_names': [f['fieldName'] for f in fields
                            if f.get('controlType') == 'quoteSelect' and f.get('fieldName')],
            'sequence_fields': [f for f in fields
                                if f.get('controlType') == 'autoSequence'],
        }

        _parse_phase(job, fields, pk_fields)

        with get_db() as conn:
            cur = conn.cursor()
            _raise_if_cancelled(cur, job_id)
            cur.execute(
                "UPDATE import_jobs SET status='importing', heartbeat_at=NOW() WHERE id=%s",
                (job_id,))

        _mark_intra_job_duplicates(job, pk_fields)
        _mark_db_pk_conflicts(job, pk_fields)

        job = _load_job(job_id)
        with get_db() as conn:
            cur = conn.cursor()
            ctx = _build_ctx(cur, job, fields)

        _run_import(job, field_meta, pk_fields, validation_script, ctx,
                    fire_webhooks=bool(options.get('fireWebhooks')))

        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE import_jobs SET status='finalizing', heartbeat_at=NOW() WHERE id=%s",
                (job_id,))
        _finalize(job_id, page_name)

    except ImportCancelled:
        logger.info('import job %s cancelled', job_id)
        try:
            _finalize(job_id, page_name, cancelled=True)
        except Exception:
            logger.exception('import job %s finalize-after-cancel failed', job_id)
            _set_status(job_id, 'cancelled')
    except Exception as exc:
        logger.error('import job %s failed: %s', job_id, exc)
        logger.error(traceback.format_exc())
        with get_db() as conn:
            cur = conn.cursor()
            cur.execute(
                "UPDATE import_jobs SET status='failed', finished_at=NOW(), "
                'heartbeat_at=NOW(), error=%s WHERE id=%s',
                (f'{type(exc).__name__}: {exc}'[:2000], job_id))
    finally:
        # 终态（成功/部分/失败/取消）一律解锁；重试会由路由重新上锁。
        mark_inactive(job['collection'], job['branch_id'])
        mark_system_inactive(job_id)

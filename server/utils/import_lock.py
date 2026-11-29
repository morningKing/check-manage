"""服务端大文件导入的写锁（collection 级 + 可选全系统独占）。

语义：一个 collection（+ 分支）存在活动导入任务时，该集合的普通写入拒绝；
任务勾选「独占模式」时，**所有**数据写入拒绝。

实现要点
--------
* **锁的事实来源是 `import_jobs` 行**（status ∈ 活动态 + 心跳新鲜，且
  `options->>'lockScope'='system'` 表示独占），不另建锁表。
* **写入口不查库**：日常 CRUD 走进程内的 `_active` / `_system` 集合。集合由
  导入路由/引擎在状态切换时维护，worker 启动审计用 `refresh_active_from_db()`
  从库补齐（进程重启后仍能锁住续跑中的任务）。普通写入没有额外 DB 往返。
* 心跳超时的活动任务视为孤儿（进程崩溃），不阻塞写入；worker 启动审计会把它
  重新排队，从断点续跑。
"""

import threading

# 与 import_jobs.status 的活动态保持一致
ACTIVE_STATUSES = ('parsing', 'importing', 'finalizing')

# 心跳超过这个秒数未更新 → 认为执行进程已崩溃，不再当作锁。
STALE_SECONDS = 180

_active = set()          # {(collection, branch_id)}
_system = set()          # {job_id}
_guard = threading.Lock()


def mark_active(collection, branch_id='main'):
    with _guard:
        _active.add((collection, branch_id or 'main'))


def mark_inactive(collection, branch_id='main'):
    with _guard:
        _active.discard((collection, branch_id or 'main'))


def mark_system_active(job_id):
    with _guard:
        _system.add(job_id)


def mark_system_inactive(job_id):
    with _guard:
        _system.discard(job_id)


def is_system_locked():
    with _guard:
        return bool(_system)


def system_job_ids():
    with _guard:
        return set(_system)


def is_active(collection, branch_id='main'):
    with _guard:
        return bool(_system) or (collection, branch_id or 'main') in _active


def lock_scope(collection, branch_id='main'):
    """返回当前阻塞该集合写入的锁类型：'system' / 'collection' / None。"""
    with _guard:
        if _system:
            return 'system'
        if (collection, branch_id or 'main') in _active:
            return 'collection'
    return None


def refresh_active_from_db():
    """从库重建活动锁集合（worker 启动时调用）。"""
    from db import get_db
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT collection, branch_id, id, COALESCE(options->>'lockScope', 'collection') "
            'FROM import_jobs '
            'WHERE status = ANY(%s) AND heartbeat_at IS NOT NULL '
            '  AND heartbeat_at > NOW() - make_interval(secs => %s)',
            (list(ACTIVE_STATUSES), STALE_SECONDS))
        rows = cur.fetchall()
    with _guard:
        _active.clear()
        _system.clear()
        for collection, branch_id, job_id, scope in rows:
            if scope == 'system':
                _system.add(job_id)
            else:
                _active.add((collection, branch_id or 'main'))
    return len(rows)


# ---------------------------------------------------------------------------
# DB 级查询（仅用于创建/启动任务时的冲突检测）
# ---------------------------------------------------------------------------

def find_active_import(cur, collection, branch_id='main'):
    """返回阻塞该集合写入的导入任务
    (job_id, status, parsed_rows, total_rows, imported_rows)，没有则 None。"""
    cur.execute(
        'SELECT id, status, parsed_rows, total_rows, imported_rows '
        'FROM import_jobs '
        'WHERE collection = %s AND branch_id = %s AND status = ANY(%s) '
        '  AND heartbeat_at IS NOT NULL '
        '  AND heartbeat_at > NOW() - make_interval(secs => %s) '
        'ORDER BY created_at DESC LIMIT 1',
        (collection, branch_id or 'main', list(ACTIVE_STATUSES), STALE_SECONDS),
    )
    return cur.fetchone()


def find_any_active_import(cur):
    """任意一个活动导入任务 (job_id, collection, branch_id)；没有则 None。"""
    cur.execute(
        'SELECT id, collection, branch_id FROM import_jobs '
        'WHERE status = ANY(%s) AND heartbeat_at IS NOT NULL '
        '  AND heartbeat_at > NOW() - make_interval(secs => %s) '
        'ORDER BY created_at DESC LIMIT 1',
        (list(ACTIVE_STATUSES), STALE_SECONDS),
    )
    return cur.fetchone()


def find_system_import(cur):
    """当前正在独占导入的任务 id；没有则 None。"""
    cur.execute(
        "SELECT id FROM import_jobs "
        "WHERE status = ANY(%s) AND heartbeat_at IS NOT NULL "
        "  AND heartbeat_at > NOW() - make_interval(secs => %s) "
        "  AND COALESCE(options->>'lockScope', 'collection') = 'system' "
        'ORDER BY created_at DESC LIMIT 1',
        (list(ACTIVE_STATUSES), STALE_SECONDS),
    )
    row = cur.fetchone()
    return row[0] if row else None


# ---------------------------------------------------------------------------
# 响应体
# ---------------------------------------------------------------------------

def lock_error_payload(row):
    """把 find_active_import 的行转成 423 响应体。"""
    return {
        'error': {
            'code': 'IMPORT_LOCKED',
            'message': f'该数据页正在执行服务端导入（任务 {row[0]}），暂时只读',
            'jobId': row[0],
            'status': row[1],
            'progress': {
                'parsedRows': row[2] or 0,
                'totalRows': row[3] or 0,
                'importedRows': row[4] or 0,
            },
        }
    }


def write_lock_payload(collection, branch_id='main'):
    """写入口（无 DB 查询版）的 423 响应体。"""
    scope = lock_scope(collection, branch_id) or 'collection'
    if scope == 'system':
        message = '系统正在执行独占导入，所有数据写入暂时禁用'
    else:
        message = '该数据页正在执行服务端导入，暂时只读'
    return {
        'error': {
            'code': 'IMPORT_LOCKED',
            'scope': scope,
            'message': message,
            'collection': collection,
            'branchId': branch_id,
        }
    }

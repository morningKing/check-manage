"""服务端大文件导入的 collection / branch 级写锁。

语义：一个 collection（+ 分支）存在活动导入任务时，该集合的普通写入（单条/
批量/删除、对外 API、关系编辑）一律拒绝，避免导入过程中有人改数据导致主键、
序列、引用解析出现并发错乱。

实现要点
--------
* **锁的事实来源是 `import_jobs` 行**（status ∈ 活动态 + 心跳新鲜），不另建
  锁表，避免「锁与任务状态」两份状态漂移。
* **写入口不查库**：日常 CRUD 走进程内的 `_active` 集合（集合元素是
  (collection, branch_id)）。集合由导入路由/引擎在状态切换时维护，worker 启动
  审计用 `refresh_active_from_db()` 从库补齐（进程重启后仍能锁住续跑中的任务）。
  这样普通写入没有额外 DB 往返，也不会干扰既有单元测试里对游标的 mock 序列。
* 心跳超时的活动任务视为孤儿（进程崩溃），不阻塞写入；worker 启动审计会把它
  重新排队，从断点续跑。
"""

import threading

# 与 import_jobs.status 的活动态保持一致
ACTIVE_STATUSES = ('parsing', 'importing', 'finalizing')

# 心跳超过这个秒数未更新 → 认为执行进程已崩溃，不再当作锁。
STALE_SECONDS = 180

_active = set()
_guard = threading.Lock()


def mark_active(collection, branch_id='main'):
    with _guard:
        _active.add((collection, branch_id or 'main'))


def mark_inactive(collection, branch_id='main'):
    with _guard:
        _active.discard((collection, branch_id or 'main'))


def is_active(collection, branch_id='main'):
    with _guard:
        return (collection, branch_id or 'main') in _active


def refresh_active_from_db():
    """从库重建活动集合（worker 启动时调用）。解析/导入中的任务续跑期间，
    普通写入必须仍然被挡住。"""
    from db import get_db
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            'SELECT collection, branch_id FROM import_jobs '
            'WHERE status = ANY(%s) AND heartbeat_at IS NOT NULL '
            '  AND heartbeat_at > NOW() - make_interval(secs => %s)',
            (list(ACTIVE_STATUSES), STALE_SECONDS))
        rows = cur.fetchall()
    with _guard:
        _active.clear()
        _active.update((r[0], r[1] or 'main') for r in rows)
    return len(rows)


def find_active_import(cur, collection, branch_id='main'):
    """DB 级检查：返回阻塞该集合写入的导入任务
    (job_id, status, parsed_rows, total_rows, imported_rows)，没有则 None。
    只用于创建/启动任务时的冲突检测（此时必须看到跨进程的真实状态）。"""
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
    return {
        'error': {
            'code': 'IMPORT_LOCKED',
            'message': '该数据页正在执行服务端导入，暂时只读',
            'collection': collection,
            'branchId': branch_id,
        }
    }

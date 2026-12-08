"""服务端大文件导入 worker：DB 队列 + 单实例租约。

与 `utils/etl_scheduler.py` 同一模式：
* APScheduler interval tick（max_instances=1 + coalesce），一个 tick 里跑完
  一个任务才轮到下一个——天然串行，不需要自己维护线程池唤醒；
* `FOR UPDATE SKIP LOCKED` 认领 pending 行，防止多进程/多线程重复执行；
* `execution_lease` 保证多实例部署只有一个进程启动 worker。

与 ETL 的关键差异：**中断的任务重新排队续跑，而不是判定为失败**。导入主表
按 (id, branch) upsert、staging 有行级状态，重跑是幂等的；解析阶段会先清空
未完成文件的行再重解析。
"""

import logging
import time
import traceback

from apscheduler.schedulers.background import BackgroundScheduler

from db import get_db
from ai.batch import execution_lease
from ai.sessions.import_engine import run_job, remove_job_files
from ai.sessions.import_lock import STALE_SECONDS

logger = logging.getLogger(__name__)

TICK_INTERVAL_SEC = 2
CLEANUP_INTERVAL_SEC = 3600
# 终态任务的 staging / 原始文件保留时长（天）。失败明细与汇总行在业务表里
# 另有留存（import_runs），这里只清大体积的中间产物。
RETENTION_DAYS = 7

_scheduler = None
_last_cleanup = 0.0
_owner = None
_audited = False


def _ensure_lease():
    """每个 tick 续租：进程重启快于租约 TTL 时不会永久失去执行权。

    只抢一次（原实现）的问题：进程重启后 90s 内新进程抢不到旧租约，就直接
    放弃启动 worker，任务永远停在 pending。改为按 tick 抢占/续租——旧租约到期
    后自动接管，多实例仍然只有一个执行者。
    """
    global _owner
    if _owner is None:
        _owner = execution_lease.owner_id()
    ok, _ = execution_lease.acquire('import', _owner, lease_kind='scheduler')
    return ok


def _claim_one():
    """认领一条 pending 任务并置 parsing（真正执行由 run_job 覆盖状态）。"""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "WITH picked AS ("
            "  SELECT id FROM import_jobs WHERE status = 'pending' AND group_id IS NULL "
            "  ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED"
            ") "
            "UPDATE import_jobs j SET status = 'parsing', "
            "  started_at = COALESCE(j.started_at, NOW()), heartbeat_at = NOW() "
            "FROM picked WHERE j.id = picked.id "
            "RETURNING j.id"
        )
        row = cur.fetchone()
    return row[0] if row else None


def _restart_audit():
    """把心跳超时的活动任务重新排队（续跑）。

    只处理**心跳过期**的行：另一个进程可能正在跑（租约已保证不会），但即使
    出现竞态，最坏也只是同一任务被两个进程续跑——主表 upsert 幂等，行级
    UPDATE 用 seq 定位，不会产生重复记录。
    """
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "UPDATE import_jobs SET status = 'pending', heartbeat_at = NULL, "
            "  parsed_rows = (SELECT count(*) FROM import_job_rows r "
            "                 WHERE r.job_id = import_jobs.id) "
            "WHERE status = ANY(%s) "
            "  AND (heartbeat_at IS NULL OR heartbeat_at < NOW() - make_interval(secs => %s))",
            (['parsing', 'importing', 'finalizing'], STALE_SECONDS),
        )
        reset = cur.rowcount
        # 组级：running 且心跳过期 → 重新排队（子任务由 _run_group 跳过已完成项）
        cur.execute(
            "UPDATE import_groups SET status = 'pending', heartbeat_at = NULL, "
            "  done_jobs = (SELECT count(*) FROM import_jobs j WHERE j.group_id = import_groups.id "
            "               AND j.status IN ('completed', 'partial', 'failed', 'cancelled')) "
            "WHERE status = 'running' "
            "  AND (heartbeat_at IS NULL OR heartbeat_at < NOW() - make_interval(secs => %s))",
            (STALE_SECONDS,),
        )
        reset_groups = cur.rowcount
    if reset:
        logger.info('import worker: %d stale job(s) re-queued for resume', reset)
    if reset_groups:
        logger.info('import worker: %d stale group(s) re-queued for resume', reset_groups)


def _cleanup():
    """删除超过保留期的终态任务及其 staging 目录。"""
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < CLEANUP_INTERVAL_SEC:
        return
    _last_cleanup = now
    with get_db() as conn:
        cur = conn.cursor()
        # 独立单页任务（group_id IS NULL）到期清理
        cur.execute(
            "SELECT id FROM import_jobs "
            "WHERE group_id IS NULL AND status IN ('completed', 'partial', 'failed', 'cancelled') "
            "  AND finished_at < NOW() - make_interval(days => %s)",
            (RETENTION_DAYS,))
        ids = [r[0] for r in cur.fetchall()]
        if ids:
            cur.execute('DELETE FROM import_job_rows WHERE job_id = ANY(%s)', (ids,))
            cur.execute('DELETE FROM import_jobs WHERE id = ANY(%s)', (ids,))

        # 多页任务组：子任务随组级联删除，staging 手动清
        cur.execute(
            "SELECT id FROM import_groups "
            "WHERE status IN ('completed', 'partial', 'failed', 'cancelled') "
            "  AND finished_at < NOW() - make_interval(days => %s)",
            (RETENTION_DAYS,))
        group_ids = [r[0] for r in cur.fetchall()]
        group_job_ids = []
        for group_id in group_ids:
            cur.execute('SELECT id FROM import_jobs WHERE group_id = %s', (group_id,))
            group_job_ids.extend(r[0] for r in cur.fetchall())
        if group_job_ids:
            cur.execute('DELETE FROM import_job_rows WHERE job_id = ANY(%s)',
                        (group_job_ids,))
        for group_id in group_ids:
            cur.execute('DELETE FROM import_groups WHERE id = %s', (group_id,))
        ids = ids + group_job_ids
    for job_id in ids:
        try:
            remove_job_files(job_id)
        except Exception:
            logger.warning('import worker: cleanup files failed job=%s', job_id)


def _claim_group():
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "WITH picked AS ("
            "  SELECT id FROM import_groups WHERE status = 'pending' "
            "  ORDER BY created_at LIMIT 1 FOR UPDATE SKIP LOCKED"
            ") "
            "UPDATE import_groups g SET status = 'running', "
            "  started_at = COALESCE(g.started_at, NOW()), heartbeat_at = NOW() "
            "FROM picked WHERE g.id = picked.id "
            "RETURNING g.id"
        )
        row = cur.fetchone()
    return row[0] if row else None


def _group_statuses(group_id):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            'SELECT status FROM import_jobs WHERE group_id = %s', (group_id,))
        return [r[0] for r in cur.fetchall()]


def _group_cancel_requested(group_id):
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute('SELECT cancel_requested FROM import_groups WHERE id = %s', (group_id,))
        row = cur.fetchone()
    return bool(row and row[0])


def _set_group(group_id, status=None, **extra):
    sets, params = [], []
    if status:
        sets.append('status = %s')
        params.append(status)
    for key, value in extra.items():
        sets.append(f'{key} = %s')
        params.append(value)
    sets.append('heartbeat_at = NOW()')
    params.append(group_id)
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(f'UPDATE import_groups SET {", ".join(sets)} WHERE id = %s', params)


def _run_group(group_id):
    """按跨页依赖拓扑序依次执行组内子任务（每个子任务就是一次 M1 导入）。"""
    from ai.sessions.import_topology import order_page_ids

    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            'SELECT id, page_id, status, collection FROM import_jobs '
            'WHERE group_id = %s ORDER BY group_seq, id', (group_id,))
        children = cur.fetchall()
        if not children:
            with get_db() as conn:
                cur = conn.cursor()
                cur.execute(
                    "UPDATE import_groups SET status='failed', error='任务组没有子任务', "
                    "finished_at=NOW(), heartbeat_at=NOW() WHERE id=%s", (group_id,))
            return
        page_order, _cycles = order_page_ids(cur, [c[1] for c in children])

    order_index = {pid: i for i, pid in enumerate(page_order)}
    children.sort(key=lambda c: (order_index.get(c[1], 9999), c[0]))

    cancelled = False
    for job_id, page_id, status, collection in children:
        if _group_cancel_requested(group_id):
            cancelled = True
            break
        if status in ('completed', 'partial', 'failed', 'cancelled'):
            continue                      # 续跑：已终态的子任务直接跳过
        logger.info('import worker: group %s -> job %s (%s)', group_id, job_id, collection)
        run_job(job_id)

    statuses = _group_statuses(group_id)
    done = sum(1 for s in statuses if s in (
        'completed', 'partial', 'failed', 'cancelled'))
    with get_db() as conn:
        cur = conn.cursor()
        if _group_cancel_requested(group_id):
            cancelled = True
        if cancelled:
            cur.execute(
                "UPDATE import_jobs SET status = 'cancelled', finished_at = NOW() "
                "WHERE group_id = %s AND status = 'grouped'", (group_id,))
            statuses = _group_statuses(group_id)
            done = len(statuses)
        if not statuses:
            final = 'failed'
        elif all(s == 'completed' for s in statuses):
            final = 'completed'
        elif any(s in ('completed', 'partial') for s in statuses):
            final = 'partial'
        else:
            final = 'cancelled' if cancelled else 'failed'
        cur.execute(
            'UPDATE import_groups SET status = %s, done_jobs = %s, finished_at = NOW(), '
            'heartbeat_at = NOW() WHERE id = %s', (final, done, group_id))
    logger.info('import worker: group %s finished %s', group_id, final)


def _tick():
    global _audited
    if not _ensure_lease():
        return
    if not _audited:
        # 只有租约持有者做启动审计（避免把别的进程正在跑的任务重置）
        try:
            _restart_audit()
        except Exception:
            traceback.print_exc()
        try:
            from ai.sessions.import_lock import refresh_active_from_db
            refreshed = refresh_active_from_db()
            if refreshed:
                logger.info('import worker: %d active job(s) re-locked', refreshed)
        except Exception:
            traceback.print_exc()
        _audited = True

    _cleanup()
    group_id = _claim_group()
    if group_id:
        logger.info('import worker: running group %s', group_id)
        _run_group(group_id)
        return
    job_id = _claim_one()
    if not job_id:
        return
    logger.info('import worker: running job %s', job_id)
    run_job(job_id)


def _safe_tick():
    try:
        _tick()
    except Exception:
        traceback.print_exc()


def start_import_worker(app=None):
    global _scheduler
    if _scheduler is not None:
        return
    # 不在这里一次性放弃：租约在 _tick 内按需续租/接管。首次抢到租约的 tick
    # 会补做启动审计（重置心跳过期的任务并把活动锁写回进程内集合）。
    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(_safe_tick, 'interval', seconds=TICK_INTERVAL_SEC, id='import_tick',
                       max_instances=1, coalesce=True)
    _scheduler.start()
    logger.info('import worker started (tick=%ss, concurrency=%s)',
                TICK_INTERVAL_SEC, __import__('os').getenv('IMPORT_CONCURRENCY', '2'))

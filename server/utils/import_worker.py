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
from utils import execution_lease
from utils.import_engine import run_job, remove_job_files
from utils.import_lock import STALE_SECONDS

logger = logging.getLogger(__name__)

TICK_INTERVAL_SEC = 2
CLEANUP_INTERVAL_SEC = 3600
# 终态任务的 staging / 原始文件保留时长（天）。失败明细与汇总行在业务表里
# 另有留存（import_runs），这里只清大体积的中间产物。
RETENTION_DAYS = 7

_scheduler = None
_last_cleanup = 0.0


def _claim_one():
    """认领一条 pending 任务并置 parsing（真正执行由 run_job 覆盖状态）。"""
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "WITH picked AS ("
            "  SELECT id FROM import_jobs WHERE status = 'pending' "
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
    if reset:
        logger.info('import worker: %d stale job(s) re-queued for resume', reset)


def _cleanup():
    """删除超过保留期的终态任务及其 staging 目录。"""
    global _last_cleanup
    now = time.time()
    if now - _last_cleanup < CLEANUP_INTERVAL_SEC:
        return
    _last_cleanup = now
    with get_db() as conn:
        cur = conn.cursor()
        cur.execute(
            "SELECT id FROM import_jobs "
            "WHERE status IN ('completed', 'partial', 'failed', 'cancelled') "
            "  AND finished_at < NOW() - make_interval(days => %s)",
            (RETENTION_DAYS,))
        ids = [r[0] for r in cur.fetchall()]
        if not ids:
            return
        cur.execute('DELETE FROM import_job_rows WHERE job_id = ANY(%s)', (ids,))
        cur.execute('DELETE FROM import_jobs WHERE id = ANY(%s)', (ids,))
    for job_id in ids:
        try:
            remove_job_files(job_id)
        except Exception:
            logger.warning('import worker: cleanup files failed job=%s', job_id)


def _tick():
    _cleanup()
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
    ok, _ = execution_lease.acquire(
        'import', execution_lease.owner_id(), lease_kind='scheduler')
    if not ok:
        logger.warning('import worker lease NOT acquired; disabled in this process')
        return
    try:
        _restart_audit()
    except Exception:
        traceback.print_exc()
    # 重启后仍活动的任务（别的进程正在跑 / 本进程刚才发现心跳仍新鲜）继续挡写
    try:
        from utils.import_lock import refresh_active_from_db
        refreshed = refresh_active_from_db()
        if refreshed:
            logger.info('import worker: %d active job(s) re-locked', refreshed)
    except Exception:
        traceback.print_exc()
    _scheduler = BackgroundScheduler(daemon=True)
    _scheduler.add_job(_safe_tick, 'interval', seconds=TICK_INTERVAL_SEC, id='import_tick',
                       max_instances=1, coalesce=True)
    _scheduler.start()
    logger.info('import worker started (tick=%ss, concurrency=%s)',
                TICK_INTERVAL_SEC, __import__('os').getenv('IMPORT_CONCURRENCY', '2'))

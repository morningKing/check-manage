# -*- coding: utf-8 -*-
"""外部 MCP 请求头凭据的定时兜底。

沿用 scan/status_badge 调度器的骨架：DB 租约（多实例部署只有一份在跑）+ 按服务
加锁；tick 用 IntervalWorker 不重叠线程循环（跑完一轮再等 60s——刷新脚本超时可到
数分钟，一轮可能超过 1 分钟，APScheduler 会因此刷「maximum number of running
instances」告警）。每个开了自动刷新的服务按各自的间隔判定一次：需要就跑刷新脚本
并更新库（utils.mcp_credentials）。

硬约束：**只更新库，绝不向运行中的会话推送**。推送会关闭旧连接，而某一步的工具
在步首已绑定旧连接——回合进行中推送会让那一步的调用得到 Not connected
（e2e/manual/mcp-credential-probe S6）。各会话在自己的回合边界对齐
（routes/ai_chat.send_message 与 batch_engine._run_one 调 ensure_session_mcp_fresh）。
"""
import json
import logging
import threading
from datetime import datetime, timezone

from utils.interval_worker import IntervalWorker

logger = logging.getLogger(__name__)

TICK_INTERVAL_SEC = 60

_scheduler = None
_locks: dict = {}
_locks_guard = threading.Lock()


def _is_due(cred: dict, now: datetime) -> bool:
    """按 autoRefresh.intervalMinutes 判断这个服务本轮要不要检查。"""
    auto = (cred or {}).get('autoRefresh') or {}
    if not auto.get('enabled'):
        return False
    from utils.mcp_credentials import _parse_iso
    last = _parse_iso(cred.get('lastCheckAt'))
    if last is None:
        return True
    interval = int(auto.get('intervalMinutes') or 10) * 60
    return (now - last).total_seconds() >= interval


def auto_refresh(server: dict, *, now: datetime = None) -> dict:
    """对一个服务做一轮兜底：记「上次检查」→ 判定 → 需要才跑刷新脚本。

    返回 {'server', 'action', ...}，action ∈ disabled / skipped / refreshed /
    unchanged / cooldown / failed。不抛错：一个服务失败不影响同轮的其它服务。
    """
    from db import get_db
    from utils.mcp_credentials import McpCredentialError, _iso, needs_refresh, refresh_credential
    cred = server.get('credential') or {}
    name = server.get('name')
    if not server.get('enabled') or not cred or not (cred.get('autoRefresh') or {}).get('enabled'):
        return {'server': name, 'action': 'disabled'}
    now = now or datetime.now(timezone.utc)
    updated = dict(cred)
    updated['lastCheckAt'] = _iso(now)
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "UPDATE ai_mcp_servers SET credential = %s::jsonb WHERE id = %s",
                (json.dumps(updated), server['id']))
        conn.commit()
    if not needs_refresh(server):
        return {'server': name, 'action': 'skipped'}
    try:
        out = refresh_credential(server['id'], by='scheduler')
    except McpCredentialError as e:                  # 已记进 credential.lastError
        logger.warning('mcp credential auto refresh failed server=%s: %s', name, e)
        return {'server': name, 'action': 'failed', 'error': str(e)}
    logger.info('mcp credential auto refresh server=%s status=%s v%s',
                name, out['status'], out['version'])
    return {'server': name, 'action': out['status'], 'version': out['version']}


def _tick():
    # 与 scan scheduler 同一纪律：tick 级租约，多实例只有一个真正执行本轮。
    try:
        from utils import execution_lease
        owner = execution_lease.owner_id()
        ok, _ = execution_lease.acquire('mcp_credential_scheduler', owner,
                                        lease_kind='mcp_credential_scheduler')
        if not ok:
            return
    except Exception:
        pass  # 租约基建不可用 → 退化为单实例内互斥，不阻断兜底
    from utils.mcp_servers import list_servers
    now = datetime.now(timezone.utc)
    for server in list_servers():
        if not _is_due(server.get('credential'), now):
            continue
        with _locks_guard:
            lock = _locks.setdefault(server['id'], threading.Lock())
        if not lock.acquire(blocking=False):
            continue
        try:
            auto_refresh(server, now=now)        # 刷新失败在内部转为 action=failed
        except Exception:
            logger.exception('mcp credential auto refresh crashed server=%s',
                             server.get('name'))
        finally:
            lock.release()


def start_mcp_credential_scheduler(app):
    global _scheduler
    if _scheduler is not None:
        return
    # 统一租约框架：start 入口抢占 scheduler 租约，抢不到不启动本进程的调度器。
    from utils import execution_lease
    ok, _ = execution_lease.acquire('mcp_credential_refresh',
                                    execution_lease.owner_id(), lease_kind='scheduler')
    if not ok:
        logger.warning('mcp credential scheduler lease NOT acquired; '
                       'disabled in this process')
        return
    _scheduler = IntervalWorker(
        _tick, TICK_INTERVAL_SEC, name='mcp-credential-tick', logger=logger)
    _scheduler.start()

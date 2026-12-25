"""批任务/单会话排队位置估算（对外 OpenAPI 的 queueAheadCount）。

口径与 worker 实际认领完全一致（utils.batch_engine.BatchWorker._claim_pending_sessions）：
- 候选：status='pending'、未删除、有批任务/API Key/编排来源、未被取消或暂停标记；
- 排除：所在批任务达到 max_concurrency 上限（concurrency_blocked_batches）或预算
  on_exceed='drain'/'abort' 且已超限的批次；
- 顺序：批任务 priority 降序 -> created_at 升序 -> batch_seq 升序。

"前面还有多少个任务" = 候选队列中排在该任务前的任务（子会话）数，0 表示下一个
就会被认领；只统计 pending 任务，不把当前运行中的任务算进"前面"。结果 best-effort：
调用方捕获异常后应为 null，不能影响状态查询接口。
"""
from __future__ import annotations

from db import get_db

_BLOCKED_NONE = ('__none__',)


def _blocked_batches() -> tuple:
    try:
        from utils.execution_budget import concurrency_blocked_batches
        blocked = concurrency_blocked_batches()
        return tuple(str(k) for k in blocked.keys()) or _BLOCKED_NONE
    except Exception:
        # 与 engine claim 同口径：封锁计算失败时不排除任何批次（fail-open）
        return _BLOCKED_NONE


def _row_value(row, key: str, index: int):
    if isinstance(row, dict):
        return row.get(key)
    return row[index]


def queue_ahead_counts(session_ids) -> dict[str, int]:
    """返回 {session_id: 前面可被认领的 pending 子任务数}；不在候选集的会话不返回。"""
    ids = [str(s) for s in (session_ids or []) if s]
    if not ids:
        return {}
    blocked = _blocked_batches()
    with get_db() as conn:
        with conn.cursor() as cur:
            cur.execute(
                "WITH candidates AS ("
                "  SELECT s.id,"
                "         COALESCE((SELECT b.priority FROM ai_chat_batches b"
                "                   WHERE b.id = s.batch_id), 0) AS priority,"
                "         s.created_at, s.batch_seq"
                "    FROM ai_chat_sessions s"
                "   WHERE s.status = 'pending'"
                "     AND s.deleted_at IS NULL"
                "     AND COALESCE(s.cancel_requested, false) = false"
                "     AND COALESCE(s.pause_requested, false) = false"
                "     AND (s.batch_id IS NOT NULL OR s.api_key_id IS NOT NULL"
                "          OR s.orchestration_run_id IS NOT NULL)"
                "     AND (s.batch_id IS NULL OR s.batch_id::text NOT IN %(blocked)s)"
                "     AND NOT EXISTS ("
                "       SELECT 1 FROM ai_execution_budgets b"
                "        WHERE b.scope_type = 'batch' AND b.scope_id = s.batch_id"
                "          AND b.enabled AND b.on_exceed IN ('drain', 'abort')"
                "          AND ("
                "            (SELECT COALESCE(SUM(tokens_input + tokens_output), 0)"
                "               FROM ai_execution_usage WHERE batch_id = b.scope_id) >= b.max_tokens"
                "            OR (SELECT COALESCE(SUM(cost), 0)"
                "               FROM ai_execution_usage WHERE batch_id = b.scope_id) >= b.max_cost"
                "          ))"
                "), ranked AS ("
                "  SELECT id,"
                "         row_number() OVER ("
                "           ORDER BY priority DESC, created_at ASC, batch_seq ASC"
                "         ) - 1 AS ahead_count"
                "    FROM candidates"
                ")"
                " SELECT id, ahead_count FROM ranked WHERE id = ANY(%(ids)s)",
                {'blocked': blocked, 'ids': ids},
            )
            rows = cur.fetchall()
    out: dict[str, int] = {}
    for row in rows:
        sid = _row_value(row, 'id', 0)
        cnt = _row_value(row, 'ahead_count', 1)
        if sid is not None and cnt is not None:
            out[str(sid)] = int(cnt)
    return out


def _first_pending_children(cur, batch_ids: list[str]) -> dict[str, str]:
    cur.execute(
        "SELECT DISTINCT ON (batch_id) batch_id, id "
        "  FROM ai_chat_sessions "
        " WHERE batch_id = ANY(%s) AND status = 'pending' AND deleted_at IS NULL "
        "   AND COALESCE(cancel_requested, false) = false "
        "   AND COALESCE(pause_requested, false) = false "
        " ORDER BY batch_id, batch_seq ASC NULLS LAST",
        (batch_ids,),
    )
    out: dict[str, str] = {}
    for row in cur.fetchall():
        bid = _row_value(row, 'batch_id', 0)
        sid = _row_value(row, 'id', 1)
        if bid is not None and sid is not None:
            out[str(bid)] = str(sid)
    return out


def batch_queue_ahead_count(batch_id: str) -> int | None:
    """单个批任务以批内最早的 pending 子任务计队列位置；无 pending 子任务返回 None。"""
    with get_db() as conn:
        with conn.cursor() as cur:
            first = _first_pending_children(cur, [str(batch_id)])
    sid = first.get(str(batch_id))
    if not sid:
        return None
    return queue_ahead_counts([sid]).get(sid)


def batch_queue_ahead_counts(batch_ids) -> dict[str, int]:
    """批量版：{batch_id: 以批内最早 pending 子任务计的 ahead 数}；无 pending 的不返回。"""
    ids = [str(b) for b in (batch_ids or []) if b]
    if not ids:
        return {}
    with get_db() as conn:
        with conn.cursor() as cur:
            first = _first_pending_children(cur, ids)
    if not first:
        return {}
    counts = queue_ahead_counts(list(first.values()))
    out: dict[str, int] = {}
    for bid, sid in first.items():
        if sid in counts:
            out[bid] = counts[sid]
    return out

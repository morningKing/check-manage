"""utils/batch_queue.py —— OpenAPI 排队位置（queueAheadCount）与 worker 认领同口径。"""
import os
import sys
import uuid
from datetime import datetime, timedelta, timezone

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils.batch_queue import (  # noqa: E402
    batch_queue_ahead_count, batch_queue_ahead_counts, queue_ahead_counts)
from utils.execution_budget import upsert_batch_concurrency  # noqa: E402


@pytest.fixture
def user_id(db_conn):
    uid = str(uuid.uuid4())
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO users (id, username, password_hash, display_name, role) "
            "VALUES (%s, %s, %s, %s, 'developer')",
            (uid, f'q_user_{uid[:8]}', 'x', f'Queue User {uid[:8]}'),
        )
    db_conn.commit()
    yield uid
    with db_conn.cursor() as cur:
        cur.execute(
            "DELETE FROM ai_execution_budgets WHERE scope_id IN "
            "(SELECT id FROM ai_chat_batches WHERE user_id = %s)", (uid,))
        cur.execute("DELETE FROM ai_chat_sessions WHERE user_id = %s", (uid,))
        cur.execute("DELETE FROM ai_chat_batches WHERE user_id = %s", (uid,))
        cur.execute("DELETE FROM api_keys WHERE id LIKE %s", (f'ak-q-{uid[:8]}%',))
        cur.execute("DELETE FROM users WHERE id = %s", (uid,))
    db_conn.commit()


def _seed_batch(db_conn, user_id, *, priority=0, created_at=None, statuses=('pending',),
                name='queue-test', batch_seq_start=0):
    bid = str(uuid.uuid4())
    sids = []
    ts = created_at or datetime.now(timezone.utc)
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO ai_chat_batches "
            "  (id, user_id, name, prompt, total, priority, status, created_at) "
            "VALUES (%s, %s, %s, 'p', %s, %s, 'pending', %s)",
            (bid, user_id, name, len(statuses), priority, ts),
        )
        for i, st in enumerate(statuses):
            sid = str(uuid.uuid4())
            cur.execute(
                "INSERT INTO ai_chat_sessions "
                "  (id, user_id, status, batch_id, batch_seq, batch_input_file, created_at) "
                "VALUES (%s, %s, %s, %s, %s, 'x', %s)",
                (sid, user_id, st, bid, batch_seq_start + i, ts),
            )
            sids.append(sid)
    db_conn.commit()
    return bid, sids


def _seed_standalone(db_conn, user_id, *, status='pending', cancel_requested=False,
                     created_at=None):
    key_id = f'ak-q-{user_id[:8]}-{uuid.uuid4().hex[:6]}'
    sid = str(uuid.uuid4())
    ts = created_at or datetime.now(timezone.utc)
    with db_conn.cursor() as cur:
        cur.execute(
            "INSERT INTO api_keys (id, name, key_hash) VALUES (%s, %s, %s)",
            (key_id, 'queue-test-key', f'hash-{key_id}'),
        )
        cur.execute(
            "INSERT INTO ai_chat_sessions "
            "  (id, user_id, status, batch_id, batch_seq, api_key_id, "
            "   cancel_requested, created_at) "
            "VALUES (%s, %s, %s, NULL, NULL, %s, %s, %s)",
            (sid, user_id, status, key_id, bool(cancel_requested), ts),
        )
    db_conn.commit()
    return sid


def test_queue_ahead_counts_matches_priority_fifo_and_batch_seq(user_id, db_conn):
    now = datetime.now(timezone.utc)
    c_bid, [c0] = _seed_batch(db_conn, user_id, priority=50,
                              created_at=now - timedelta(minutes=50),
                              name='queue-test-c')
    a_bid, [a0, a1] = _seed_batch(db_conn, user_id, priority=100,
                                  created_at=now - timedelta(minutes=40),
                                  statuses=('pending', 'pending'),
                                  name='queue-test-a')
    b_bid, [b0] = _seed_batch(db_conn, user_id, priority=100,
                              created_at=now - timedelta(minutes=30),
                              name='queue-test-b')
    s0 = _seed_standalone(db_conn, user_id, created_at=now - timedelta(minutes=10))

    counts = queue_ahead_counts([c0, a0, a1, b0, s0])
    assert set(counts) == {c0, a0, a1, b0, s0}
    # 同批内按 batch_seq：后一个子任务恰好排在批内前一个之后
    assert counts[a1] == counts[a0] + 1
    # 同优先级按创建时间
    assert counts[b0] > counts[a1]
    # 优先级高的先于优先级低的（即使创建更晚）
    assert counts[c0] > counts[b0]
    # 单会话 priority 视为 0，排在有优先级批次之后
    assert counts[s0] > counts[c0]
    # 单批查询以批内最早 pending 子任务为准
    assert batch_queue_ahead_count(a_bid) == counts[a0]
    assert batch_queue_ahead_counts([a_bid, b_bid, c_bid]) == {
        a_bid: counts[a0], b_bid: counts[b0], c_bid: counts[c0],
    }


def test_non_pending_and_cancel_requested_not_in_queue(user_id, db_conn):
    now = datetime.now(timezone.utc)
    run_sid = _seed_standalone(db_conn, user_id, status='running', created_at=now)
    cancelled = _seed_standalone(db_conn, user_id, cancel_requested=True,
                                 created_at=now - timedelta(minutes=5))
    pending = _seed_standalone(db_conn, user_id, created_at=now)
    counts = queue_ahead_counts([run_sid, cancelled, pending])
    assert run_sid not in counts
    assert cancelled not in counts
    assert pending in counts

    # 整批非 pending（无 pending 子任务）→ None
    done_bid, _ = _seed_batch(db_conn, user_id, statuses=('running',),
                              created_at=now, name='queue-test-done')
    assert batch_queue_ahead_count(done_bid) is None


def test_blocked_batch_pending_children_not_counted_ahead(user_id, db_conn):
    now = datetime.now(timezone.utc)
    y = _seed_standalone(db_conn, user_id, created_at=now)
    base = queue_ahead_counts([y])[y]

    # 更早创建、更高优先级的批次达到并发上限：其 pending 子任务本轮不被认领
    x_bid, [x_running, x_pending] = _seed_batch(
        db_conn, user_id, priority=100, created_at=now - timedelta(minutes=10),
        statuses=('running', 'pending'), name='queue-test-blocked')
    upsert_batch_concurrency(x_bid, 1)
    for s in (x_running, x_pending):
        row = queue_ahead_counts([s])
        assert s not in row
    after = queue_ahead_counts([y])[y]
    assert after == base, '被并发上限封锁的批次的 pending 子任务不应计入前面任务数'


def test_queue_ahead_counts_empty_input_skips_db():
    assert queue_ahead_counts([]) == {}
    assert batch_queue_ahead_counts([]) == {}


def test_children_and_results_expose_per_child_queue_ahead(user_id, db_conn):
    """批任务详情 children[] 与 /results 的每个 pending 子任务都有独立 queueAheadCount。"""
    now = datetime.now(timezone.utc)
    bid, [s0, s1, s2] = _seed_batch(
        db_conn, user_id, priority=80, created_at=now,
        statuses=('pending', 'running', 'pending'), name='queue-test-children')
    from utils.batch_repo import get_batch_results, get_children_progress
    children = get_children_progress(bid)
    assert [c['status'] for c in children] == ['pending', 'running', 'pending']
    assert isinstance(children[0]['queueAheadCount'], int)
    assert children[1]['queueAheadCount'] is None
    assert children[2]['queueAheadCount'] == children[0]['queueAheadCount'] + 1
    results = get_batch_results(bid)
    assert [r['status'] for r in results] == ['pending', 'running', 'pending']
    assert results[0]['queueAheadCount'] == children[0]['queueAheadCount']
    assert results[1]['queueAheadCount'] is None
    assert results[2]['queueAheadCount'] == children[2]['queueAheadCount']


def test_claim_ordering_predicate_shared_with_engine():
    """源码层防漂移：our SQL 的 ORDER BY 与 claim 查询的 ORDER BY 同序。"""
    import inspect
    from utils import batch_engine, batch_queue
    claim_sql = inspect.getsource(batch_engine.BatchWorker._claim_pending_sessions)
    queue_sql = inspect.getsource(batch_queue.queue_ahead_counts)
    for frag in ('priority', 'created_at', 'batch_seq'):
        assert frag in claim_sql and frag in queue_sql
    assert 'ORDER BY priority DESC, created_at ASC, batch_seq ASC' in queue_sql
    assert 'on_exceed IN' in queue_sql and 'concurrency_blocked_batches' in inspect.getsource(
        batch_queue)
    assert 'cancel_requested' in queue_sql and 'pause_requested' in queue_sql

"""batch_engine._PgNotifier：对外 API 独立进程里的跨进程 worker 唤醒。

独立进程不运行 BatchWorker，但对外接口沿用的 get_worker().notify() 语义是
「让 worker 立刻看一眼库」。进程内 Event 跨不过进程，改为 pg_notify 走主后端
dispatcher 已有的 LISTEN 连接（频道 batch_claim_ready）。"""
import os
import select
import sys
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import batch_engine


@pytest.fixture(autouse=True)
def _isolate_worker_globals():
    saved_worker = batch_engine._WORKER
    batch_engine._WORKER = None
    batch_engine.reset_notifier()
    yield
    batch_engine._WORKER = saved_worker
    batch_engine.reset_notifier()


def test_without_injection_get_worker_still_builds_a_batch_worker():
    w = batch_engine.get_worker()
    assert w is batch_engine._WORKER
    assert type(w).__name__ == 'BatchWorker'


def test_injection_returns_a_notifier_and_never_builds_a_worker():
    batch_engine.use_pg_notifier()
    w = batch_engine.get_worker()
    assert isinstance(w, batch_engine._PgNotifier)
    assert batch_engine._WORKER is None, '注入后不得构建 BatchWorker'
    with pytest.raises(AttributeError):
        w.start()          # 只有 notify()：用到别的方法立刻暴露


def test_notify_issues_pg_notify_on_the_pooled_connection():
    seen = []

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            seen.append(sql)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return _Cur()

    @contextmanager
    def fake_get_db():
        yield _Conn()

    batch_engine.use_pg_notifier()
    orig = batch_engine.get_db
    batch_engine.get_db = fake_get_db
    try:
        batch_engine.get_worker().notify()
    finally:
        batch_engine.get_db = orig
    assert seen == ["SELECT pg_notify('batch_claim_ready', '')"]


def test_notify_failure_is_swallowed(monkeypatch):
    @contextmanager
    def boom():
        raise RuntimeError('db down')
        yield  # pragma: no cover

    monkeypatch.setattr(batch_engine, 'get_db', boom)
    batch_engine.use_pg_notifier()
    batch_engine.get_worker().notify()      # 唤醒是尽力而为，不抛


def test_real_pg_notify_reaches_a_listener(db_conn):
    """真链路：notify() 经真实池连接发出的 pg_notify，能唤醒 LISTEN 同一频道的连接。"""
    db_conn.autocommit = True
    cur = db_conn.cursor()
    cur.execute('LISTEN batch_claim_ready')
    try:
        batch_engine.use_pg_notifier()
        batch_engine.get_worker().notify()
        readable, _, _ = select.select([db_conn], [], [], 3.0)
        assert readable, '3s 内未收到通知'
        db_conn.poll()
        assert [n.channel for n in db_conn.notifies] == ['batch_claim_ready']
    finally:
        cur.execute('UNLISTEN batch_claim_ready')

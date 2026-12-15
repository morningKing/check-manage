"""interval_worker.IntervalWorker 单测：长 tick 不重叠、异常不终止、慢告警节流。"""
import logging
import threading
import time

from utils.interval_worker import IntervalWorker


def test_long_tick_runs_serially_and_warns_throttled(caplog):
    state = {'active': 0, 'max': 0, 'runs': 0}
    lock = threading.Lock()
    two_runs_done = threading.Event()

    def tick():
        with lock:
            state['active'] += 1
            state['max'] = max(state['max'], state['active'])
            state['runs'] += 1
        try:
            time.sleep(0.18)
        finally:
            with lock:
                state['active'] -= 1
                if state['runs'] >= 2:
                    two_runs_done.set()

    worker = IntervalWorker(
        tick, 0.01, name='test-long-tick',
        logger=logging.getLogger('test.interval_worker'),
        initial_delay=0, slow_warn_sec=0.05, slow_warn_interval_sec=10)
    with caplog.at_level(logging.WARNING, logger='test.interval_worker'):
        worker.start()
        try:
            assert two_runs_done.wait(3)
        finally:
            worker.stop(timeout=2)

    assert state['max'] == 1, '同一 worker 的 tick 不能重叠'
    assert state['runs'] >= 2
    warns = [r.getMessage() for r in caplog.records
             if 'still running after' in r.getMessage()]
    assert warns, '长 tick 应保留低频慢告警'
    assert all('test-long-tick' in m for m in warns)
    # 每个 0.18s tick 只告警一次，而不是像 APScheduler 每个 interval 打一条
    assert len(warns) <= 2


def test_tick_exception_is_logged_and_loop_continues(caplog):
    calls = 0
    second_call = threading.Event()

    def tick():
        nonlocal calls
        calls += 1
        if calls == 1:
            raise RuntimeError('boom')
        second_call.set()

    worker = IntervalWorker(
        tick, 0.01, name='test-crash-tick',
        logger=logging.getLogger('test.interval_worker'),
        initial_delay=0, slow_warn_sec=0)
    with caplog.at_level(logging.ERROR, logger='test.interval_worker'):
        worker.start()
        try:
            assert second_call.wait(3), '异常不应终止循环'
        finally:
            worker.stop(timeout=2)

    assert calls >= 2
    crash_records = [r for r in caplog.records if 'tick crashed' in r.getMessage()]
    assert crash_records
    assert crash_records[0].exc_info is not None


def test_fast_tick_no_slow_warning_and_stop_joins(caplog):
    runs = 0
    lock = threading.Lock()
    enough = threading.Event()

    def tick():
        nonlocal runs
        with lock:
            runs += 1
            if runs >= 3:
                enough.set()

    worker = IntervalWorker(
        tick, 0.01, name='test-fast-tick',
        logger=logging.getLogger('test.interval_worker'),
        initial_delay=0, slow_warn_sec=0.05, slow_warn_interval_sec=10)
    assert worker.is_alive() is False
    with caplog.at_level(logging.WARNING, logger='test.interval_worker'):
        worker.start()
        try:
            assert enough.wait(3)
        finally:
            worker.stop(timeout=2)

    assert runs >= 3
    assert not worker.is_alive()
    assert not any('still running after' in r.getMessage()
                   for r in caplog.records)

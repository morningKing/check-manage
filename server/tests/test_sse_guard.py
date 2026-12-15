"""SSE 并发准入 / 死连接快速探测 / 生命周期上限测试（饱和线修复）。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import pytest

from utils import sse_guard


@pytest.fixture(autouse=True)
def _clean_sse_guard(monkeypatch):
    monkeypatch.delenv('BACKEND_THREADS', raising=False)
    monkeypatch.delenv('AI_SSE_MAX_CONCURRENT', raising=False)
    monkeypatch.delenv('AI_SSE_PING_PAD_BYTES', raising=False)
    sse_guard.reset_for_tests()
    yield
    sse_guard.reset_for_tests()


def test_max_concurrent_reserves_rest_threads_by_default(monkeypatch):
    # 默认 waitress 64 线程：留 1/4（16）给 REST，SSE 最多 48
    assert sse_guard.max_concurrent_sse() == 48
    monkeypatch.setenv('BACKEND_THREADS', '120')
    assert sse_guard.max_concurrent_sse() == 90
    # 显式 env 优先
    monkeypatch.setenv('AI_SSE_MAX_CONCURRENT', '7')
    assert sse_guard.max_concurrent_sse() == 7
    # 非法值回退推导上限
    monkeypatch.setenv('AI_SSE_MAX_CONCURRENT', 'not-a-number')
    assert sse_guard.max_concurrent_sse() == 90


def test_slot_acquire_busy_and_idempotent_release(monkeypatch):
    monkeypatch.setenv('AI_SSE_MAX_CONCURRENT', '2')
    s1 = sse_guard.acquire_sse_slot()
    s2 = sse_guard.acquire_sse_slot()
    assert s1 is not None and s2 is not None
    assert sse_guard.active_sse_count() == 2
    assert sse_guard.acquire_sse_slot() is None   # 满载拒绝
    s1.release()
    assert sse_guard.active_sse_count() == 1
    s1.release()                                  # 幂等：重复 release 不扣多
    assert sse_guard.active_sse_count() == 1
    s3 = sse_guard.acquire_sse_slot()
    assert s3 is not None
    s2.release()
    s3.release()
    assert sse_guard.active_sse_count() == 0


def test_ping_frame_padding_is_single_sse_comment_line(monkeypatch):
    monkeypatch.setenv('AI_SSE_PING_PAD_BYTES', '64')
    frame = sse_guard.ping_frame()
    assert frame.startswith(': ping ')
    assert frame.endswith('\n\n')
    body = frame[:-2]
    assert '\n' not in body
    assert len(body) == len(': ping') + 64
    # 0 关闭填充
    monkeypatch.setenv('AI_SSE_PING_PAD_BYTES', '0')
    assert sse_guard.ping_frame() == ': ping\n\n'
    # 默认 16KB 填充
    monkeypatch.delenv('AI_SSE_PING_PAD_BYTES', raising=False)
    assert len(sse_guard.ping_frame()) == len(': ping') + 16 * 1024 + 2

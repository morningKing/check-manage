"""Flask 主后端进程看门狗回归。

2026-12-21 生产「接口全部 502」实证：Flask backend 进程崩溃后 proxy 仍在
服务，但所有 /api/* 转发到已断开的 127.0.0.1:3001 → Backend unavailable 502。
修复：proxy 内 backend-watchdog 线程发现 Popen 退出后自动重启（退避 + 日志
留痕），proxy 正常 shutdown 时停止看门狗不误拉起。
"""
import inspect
import os
import sys
import threading
import time

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import proxy


@pytest.fixture(autouse=True)
def _isolate_crash_events(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, 'CRASH_EVENTS_LOG', str(tmp_path / 'crash-events.jsonl'))


class _FakeProc:
    _seq = 100

    def __init__(self, returncode=None, pid=None):
        type(self)._seq += 1
        self.pid = pid or type(self)._seq
        self.returncode = returncode

    def poll(self):
        return self.returncode


def _wait(predicate, timeout=3.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_backend_restart_delay_backoff_schedule():
    assert proxy._backend_restart_delay(1, 60) == 0.0
    assert proxy._backend_restart_delay(2, 60) == 1.0
    assert proxy._backend_restart_delay(3, 60) == 2.0
    assert proxy._backend_restart_delay(4, 60) == 5.0
    assert proxy._backend_restart_delay(5, 60) == 10.0
    assert proxy._backend_restart_delay(6, 60) == 30.0
    assert proxy._backend_restart_delay(7, 60) == 60.0
    assert proxy._backend_restart_delay(100, 60) == 60.0
    assert proxy._backend_restart_delay(5, 3) == 3.0
    assert proxy._backend_restart_delay(5, 0) == 0.0


def test_backend_watchdog_restarts_exited_process(tmp_path):
    dead = _FakeProc(returncode=7, pid=101)
    new = _FakeProc(returncode=None, pid=202)
    state = {'proc': dead, 'started_at': time.monotonic()}
    procs = [dead]
    stop = threading.Event()
    started = threading.Event()
    waited = threading.Event()

    def start_fn():
        started.set()
        return new

    def wait_fn():
        waited.set()
        return True

    t = threading.Thread(
        target=proxy._backend_watchdog_loop,
        args=(state, procs),
        kwargs=dict(stop_event=stop, start_fn=start_fn, wait_fn=wait_fn,
                    interval=0.02, max_backoff=0,
                    log_path=str(tmp_path / 'proxy-backend.log')),
        daemon=True, name='test-backend-watchdog')
    t.start()
    try:
        assert started.wait(2.0), '进程退出后看门狗未触发重启'
        assert waited.wait(2.0), '自动重启后未执行探活回调'
        assert _wait(lambda: state['proc'] is new)
        assert procs == [dead, new]
    finally:
        stop.set()
        t.join(2.0)
    assert not t.is_alive()


def test_backend_watchdog_retries_after_spawn_error(tmp_path):
    dead = _FakeProc(returncode=1, pid=301)
    new = _FakeProc(returncode=None, pid=402)
    state = {'proc': dead, 'started_at': time.monotonic()}
    procs = [dead]
    stop = threading.Event()
    calls = []
    started = threading.Event()

    def start_fn():
        calls.append(1)
        if len(calls) == 1:
            raise OSError('spawn failed once')
        started.set()
        return new

    t = threading.Thread(
        target=proxy._backend_watchdog_loop,
        args=(state, procs),
        kwargs=dict(stop_event=stop, start_fn=start_fn,
                    wait_fn=lambda: True, interval=0.02, max_backoff=0,
                    log_path=str(tmp_path / 'none.log')),
        daemon=True)
    t.start()
    try:
        assert started.wait(2.0), '第一次拉起异常后看门狗应继续重试'
        assert len(calls) >= 2
        assert _wait(lambda: procs[-1] is new)
    finally:
        stop.set()
        t.join(2.0)
    assert not t.is_alive()


def test_backend_watchdog_disabled_interval_zero(tmp_path):
    dead = _FakeProc(returncode=1)
    state = {'proc': dead, 'started_at': time.monotonic()}
    procs = [dead]
    calls = []

    proxy._backend_watchdog_loop(
        state, procs, stop_event=threading.Event(),
        start_fn=lambda: calls.append(1) or _FakeProc(None),
        wait_fn=lambda: True, interval=0,
        log_path=str(tmp_path / 'none.log'))
    assert calls == []


def test_backend_watchdog_does_not_restart_live_process(tmp_path):
    live = _FakeProc(returncode=None)
    state = {'proc': live, 'started_at': time.monotonic()}
    procs = [live]
    stop = threading.Event()
    calls = []

    def start_fn():
        calls.append(1)
        return _FakeProc(None)

    t = threading.Thread(
        target=proxy._backend_watchdog_loop,
        args=(state, procs),
        kwargs=dict(stop_event=stop, start_fn=start_fn,
                    wait_fn=lambda: True, interval=0.01, max_backoff=0,
                    log_path=str(tmp_path / 'none.log')),
        daemon=True)
    t.start()
    time.sleep(0.08)
    stop.set()
    t.join(2.0)
    assert calls == []
    assert procs == [live]
    assert not t.is_alive()


def test_start_backend_append_log_preserves_crash_tail(tmp_path, monkeypatch):
    log = tmp_path / 'proxy-backend.log'
    log.write_text('old traceback line\nRuntimeError: boom\n', encoding='utf-8')
    monkeypatch.setattr(proxy, 'BACKEND_LOG', str(log))
    monkeypatch.setattr(proxy, '_BACKEND_LOG_ROOT', str(tmp_path))
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')

    def fake_popen(cmd, **kwargs):
        # 校验调用期间日志已保留旧故障内容并写入 respawn 分隔行
        text = log.read_text(encoding='utf-8')
        assert 'old traceback line' in text
        assert 'backend respawn' in text
        return _FakeProc(None, pid=909)

    monkeypatch.setattr(proxy.subprocess, 'Popen', fake_popen)
    proc = proxy.start_backend(append_log=True)
    assert proc.pid == 909
    # file handle 已在 start_backend 内关闭（可立即删除/重写）
    text = log.read_text(encoding='utf-8')
    assert 'old traceback line' in text and 'backend respawn' in text


def test_open_backend_log_rejects_traversal_and_escape(tmp_path, monkeypatch):
    monkeypatch.setattr(proxy, '_BACKEND_LOG_ROOT', str(tmp_path))
    monkeypatch.setattr(proxy, 'BACKEND_LOG', str(tmp_path / '..' / 'evil.log'))
    with pytest.raises(ValueError):
        proxy._open_backend_log(append_log=True)
    other = tmp_path.parent / 'outside-watchdog.log'
    monkeypatch.setattr(proxy, 'BACKEND_LOG', str(other))
    with pytest.raises(ValueError):
        proxy._open_backend_log(append_log=True)


def test_main_wires_backend_watchdog_and_stops_on_shutdown():
    src = inspect.getsource(proxy.main)
    assert '_backend_watchdog_loop' in src
    assert 'backend-watchdog' in src
    assert 'backend_watchdog_stop.set()' in src
    # 默认开启，env 可设 0 关闭（.env.example 已文档化）
    assert proxy.BACKEND_WATCHDOG_INTERVAL_SEC > 0

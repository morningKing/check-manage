"""proxy 崩溃取证：proxy.log tee/faulthandler 与 crash-events.jsonl 结构化事件。"""
import faulthandler
import json
import os
import sys
import threading
import time
from pathlib import Path

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import proxy


def test_record_crash_event_appends_json_and_clips(tmp_path, monkeypatch):
    events = tmp_path / 'crash-events.jsonl'
    monkeypatch.setattr(proxy, 'CRASH_EVENTS_LOG', str(events))
    ok = proxy._record_crash_event(
        'proxy-watchdog', 'backend', pid=123, exit_code=1, uptime_sec=3.456,
        message='m' * 2000, traceback_text='t' * 7000, log_tail='l' * 7000)
    assert ok is True
    ok2 = proxy._record_crash_event(
        'proxy-exit', 'proxy', pid='not-a-pid', exit_code='boom', ts=1234.5)
    assert ok2 is True
    lines = [json.loads(line) for line in events.read_text(encoding='utf-8').splitlines()]
    assert len(lines) == 2
    first = lines[0]
    assert first['role'] == 'backend' and first['source'] == 'proxy-watchdog'
    assert first['pid'] == 123 and first['exitCode'] == 1 and first['uptimeSec'] == 3.5
    assert len(first['message']) == 1000
    assert len(first['traceback']) == 6000
    assert len(first['logTail']) == 6000
    second = lines[1]
    assert 'pid' not in second and second['exitCode'] == 'boom'
    assert second['ts'] == 1234.5

    # 不可写目标（目录）应静默失败，不影响调用方
    monkeypatch.setattr(proxy, 'CRASH_EVENTS_LOG', str(tmp_path))
    assert proxy._record_crash_event('x', 'proxy') is False


def test_tee_stream_writes_original_and_log(tmp_path):
    log = tmp_path / 'proxy.log'
    orig_path = tmp_path / 'orig.txt'
    original = orig_path.open('w', encoding='utf-8')
    log_file = log.open('a', encoding='utf-8')
    try:
        tee = proxy._TeeStream(original, log_file)
        assert tee.write('hello\n') == 6
        tee.flush()
        assert 'hello' in log.read_text(encoding='utf-8')
        assert 'hello' in orig_path.read_text(encoding='utf-8')
    finally:
        original.close()
        log_file.close()


def test_setup_proxy_log_tees_stdout_and_rotates(tmp_path, monkeypatch):
    proxy_log = tmp_path / 'proxy.log'
    proxy_log.write_text('old-proxy-log\n', encoding='utf-8')
    monkeypatch.setattr(proxy, 'PROXY_LOG', str(proxy_log))
    monkeypatch.setattr(proxy, '_PROXY_LOG_MAX_BYTES', 10)
    old_out, old_err = sys.stdout, sys.stderr
    handle = None
    try:
        handle = proxy._setup_proxy_log()
        assert handle is not None
        print('hello-proxy-log')
        sys.stdout.flush()
        content = proxy_log.read_text(encoding='utf-8')
        assert '===== proxy start' in content
        assert 'hello-proxy-log' in content
        assert 'old-proxy-log' not in content
        rotated = tmp_path / 'proxy.log.1'
        assert rotated.is_file() and 'old-proxy-log' in rotated.read_text(encoding='utf-8')
    finally:
        sys.stdout, sys.stderr = old_out, old_err
        try:
            faulthandler.disable()
        except Exception:  # noqa: BLE001
            pass
        if handle is not None:
            handle.close()


class _FakeProc:
    def __init__(self, rc=None, pid=101):
        self.returncode = rc
        self.pid = pid

    def poll(self):
        return self.returncode


def test_watchdog_records_crash_event_with_exit_and_tail(tmp_path, monkeypatch):
    events = tmp_path / 'crash-events.jsonl'
    monkeypatch.setattr(proxy, 'CRASH_EVENTS_LOG', str(events))
    log = tmp_path / 'proxy-backend.log'
    log.write_text('INFO start\nTraceback (most recent call last):\nRuntimeError: boom\n',
                   encoding='utf-8')
    dead = _FakeProc(rc=7, pid=101)
    new = _FakeProc(rc=None, pid=202)
    state = {'proc': dead, 'started_at': time.monotonic() - 5.0}
    procs = [dead]
    stop = threading.Event()
    started = threading.Event()

    def start_fn():
        started.set()
        return new

    t = threading.Thread(
        target=proxy._backend_watchdog_loop,
        args=(state, procs),
        kwargs=dict(stop_event=stop, start_fn=start_fn, wait_fn=lambda: True,
                    interval=0.02, max_backoff=0, log_path=str(log)),
        daemon=True)
    t.start()
    try:
        assert started.wait(2.0)
    finally:
        stop.set()
        t.join(2.0)
    rows = [json.loads(line) for line in events.read_text(encoding='utf-8').splitlines()
            if line.strip()]
    event = next(row for row in rows if row.get('role') == 'backend')
    assert event['source'] == 'proxy-watchdog'
    assert event['pid'] == 101 and event['exitCode'] == 7
    assert event['uptimeSec'] >= 4
    assert 'RuntimeError: boom' in event['logTail']


def test_report_dead_subprocess_records_startup_event(tmp_path, monkeypatch):
    events = tmp_path / 'crash-events.jsonl'
    monkeypatch.setattr(proxy, 'CRASH_EVENTS_LOG', str(events))
    log = tmp_path / 'proxy-backend.log'
    log.write_text("ModuleNotFoundError: No module named 'waitress'\n", encoding='utf-8')
    proc = _FakeProc(rc=1, pid=9)
    assert proxy._report_dead_subprocess('Backend', proc, str(log)) is True
    rows = [json.loads(line) for line in events.read_text(encoding='utf-8').splitlines()
            if line.strip()]
    event = rows[-1]
    assert event['source'] == 'proxy-startup'
    assert event['role'] == 'backend'
    assert event['pid'] == 9 and event['exitCode'] == 1
    assert "No module named 'waitress'" in event['logTail']


def test_main_guard_wires_proxy_log_and_crash_events():
    source = Path(proxy.__file__).read_text(encoding='utf-8')
    assert '_setup_proxy_log()' in source
    assert 'proxy-exception' in source and 'proxy-exit' in source

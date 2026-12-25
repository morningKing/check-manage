import json
import secrets
from datetime import datetime, timezone
from types import SimpleNamespace

import pytest

from monitor.crash_diag import (
    CrashDiagnostics, classify_incident, extract_exception,
    parse_windows_crash_events_xml)
from monitor.store import MonitorStore


def _cfg(tmp_path, log_files=None):
    server = tmp_path / 'server'
    server.mkdir(parents=True, exist_ok=True)
    logs = log_files or {
        'chat': str(server / 'ai-chat.log'),
        'serve': str(server / 'oc-serve.log'),
        'proxy': str(server / 'proxy.log'),
        'proxy-backend': str(server / 'proxy-backend.log'),
        'proxy-mcp': str(server / 'proxy-mcp.log'),
        'proxy-se': str(server / 'proxy-se.log'),
        'proxy-openapi': str(server / 'proxy-openapi.log'),
    }
    stack = SimpleNamespace(
        log_files=logs,
        crash_events_file=str(server / 'crash-events.jsonl'),
        db_password=secrets.token_hex(8))
    return SimpleNamespace(
        deploy_root=str(tmp_path), stack=stack, token='T' * 32,
        sample_interval=3, persist_interval=15, db_interval=10,
        retention_days=7, http_timeout=2,
    )


def _snap(roles, *, mem=70.0, cpu=10.0):
    return {
        'host': {'cpu_pct': cpu, 'mem_available_pct': mem,
                 'disks': [{'device': 'C:', 'free_pct': 50.0}]},
        'processes': {'roles': roles},
    }


def _roles(**overrides):
    base = {role: {'status': 'running', 'pids': [], 'cpu_pct': 1.0,
                   'rss_mb': 10.0, 'threads': 2, 'uptime_sec': 100}
            for role in ('proxy', 'backend', 'openapi', 'mcp', 'opencode',
                         'suggest-editor')}
    for role, value in overrides.items():
        base[role] = value
    return base


def test_extract_exception_returns_last_traceback():
    lines = [
        'INFO start',
        'Traceback (most recent call last):',
        '  File "app.py", line 1, in <module>',
        'ModuleNotFoundError: No module named \'waitress\'',
        'WARNING later line',
    ]
    exc = extract_exception(lines)
    assert exc['type'] == 'ModuleNotFoundError'
    assert "No module named 'waitress'" in exc['message']
    assert exc['traceback'][0] == 'Traceback (most recent call last):'
    assert extract_exception(['INFO only']) is None


@pytest.mark.parametrize('lines,exit_code,windows,category,expect', [
    (['Traceback (most recent call last):', 'ValueError: boom'], None, [],
     'python_exception', 'ValueError: boom'),
    (["ModuleNotFoundError: No module named 'waitress'"], None, [],
     'dependency_error', '依赖'),
    (['MemoryError'], None, [], 'memory_error', '内存不足'),
    (['OSError: [WinError 10048] 通常每个套接字地址只允许使用一次'], None, [],
     'port_bind_error', '端口绑定失败'),
    (['psycopg2.OperationalError: connection refused'], None, [],
     'database_error', '数据库异常'),
    (["SyntaxError: invalid syntax (app.py, line 3)"], None, [],
     'syntax_error', '语法错误'),
    ([], 0, [], 'clean_exit', '退出码 0'),
    ([], 3, [], 'abnormal_exit', '退出码 3'),
    ([], None, [], 'unknown', '外部终止'),
])
def test_classify_incident_rules(lines, exit_code, windows, category, expect):
    cat, summary = classify_incident('backend', {
        'logTail': lines, 'exitCode': exit_code, 'windowsEvents': windows,
        'metricsBefore': [{'memAvailablePct': 60.0}],
    })
    assert cat == category
    assert expect in summary


def test_classify_windows_native_crash_and_memory_pressure():
    cat, summary = classify_incident('backend', {
        'logTail': [], 'windowsEvents': [{
            'eventId': 1000, 'exceptionCode': '0xc0000005',
            'faultingModule': 'python312.dll', 'message': 'Application Error'}],
    })
    assert cat == 'native_crash'
    assert '访问冲突' in summary and 'python312.dll' in summary

    cat2, summary2 = classify_incident('proxy', {
        'logTail': [], 'metricsBefore': [{'memAvailablePct': 3.2}],
    })
    assert cat2 == 'memory_pressure'
    assert '3.2%' in summary2

    cat3, summary3 = classify_incident('proxy', {
        'logTail': ['Fatal Python error: Segmentation fault'],
    })
    assert cat3 == 'native_crash' and '致命错误' in summary3


EVENT_XML = (
    "<Event xmlns='http://schemas.microsoft.com/win/2004/08/events/event'><System>"
    "<Provider Name='Application Error'/><EventID>1000</EventID>"
    "<TimeCreated SystemTime='2026-12-25T10:00:00.0000000Z'/></System>"
    "<EventData>"
    "<Data>python.exe</Data><Data>3.12.0</Data><Data>0x1</Data>"
    "<Data>python312.dll</Data><Data>3.12.0</Data><Data>0x1</Data>"
    "<Data>0xc0000005</Data><Data>0x1234</Data><Data>0x7b</Data>"
    "<Data>0x1</Data><Data>C:\\Python\\python.exe</Data><Data>C:\\Python\\python312.dll</Data>"
    "<Data>report-1</Data><Data/><Data/>"
    "</EventData></Event>"
)


def test_parse_windows_crash_events_xml_matches_pid_and_window():
    base_ts = datetime(2026, 12, 25, 10, 0, 0, tzinfo=timezone.utc).timestamp()
    events = parse_windows_crash_events_xml(
        EVENT_XML, pids=[123], since_ts=base_ts - 60, until_ts=base_ts + 60)
    assert len(events) == 1
    ev = events[0]
    assert ev['eventId'] == 1000
    assert ev['processId'] == 123 and ev['pidMatched'] is True
    assert ev['exceptionCode'] == '0xc0000005'
    assert ev['faultingModule'] == 'python312.dll'
    # 不同 PID 不匹配
    assert parse_windows_crash_events_xml(EVENT_XML, pids=[999],
                                          since_ts=base_ts - 60,
                                          until_ts=base_ts + 60) == []
    # 时间窗外不返回
    assert parse_windows_crash_events_xml(EVENT_XML, pids=[123],
                                          since_ts=base_ts + 120,
                                          until_ts=base_ts + 180) == []
    assert parse_windows_crash_events_xml('not xml', pids=[123]) == []


def test_transition_creates_incident_with_logs_metrics_and_persists(tmp_path):
    cfg = _cfg(tmp_path)
    server_dir = tmp_path / 'server'
    (server_dir / 'proxy-backend.log').write_text(
        'INFO start\nTraceback (most recent call last):\n'
        '  File "app.py", line 1, in <module>\nRuntimeError: boom crash\n',
        encoding='utf-8')
    store = MonitorStore(tmp_path / 'monitor.db')
    diag = CrashDiagnostics(cfg, store, now_fn=lambda: 1000.0,
                            event_log_query=lambda pids, since, until: [])
    running = _roles(backend={'status': 'running', 'pids': [111], 'cpu_pct': 5.0,
                              'rss_mb': 120.0, 'threads': 8, 'uptime_sec': 50})
    missing = _roles(backend={'status': 'missing', 'pids': []})
    assert diag.observe(_snap(running, mem=65.0), now=1000.0) == []
    diag.observe(_snap(running, mem=64.0), now=1003.0)
    incidents = diag.observe(_snap(missing, mem=63.0), now=1006.0)
    assert len(incidents) == 1
    inc = incidents[0]
    assert inc['role'] == 'backend'
    assert inc['category'] == 'python_exception'
    assert 'RuntimeError: boom crash' in inc['summary']
    ev = inc['evidence']
    assert ev['pid'] == 111 and ev['pids'] == [111]
    assert ev['logSource'] == 'proxy-backend'
    assert any('RuntimeError: boom crash' in line for line in ev['logTail'])
    assert ev['exception']['type'] == 'RuntimeError'
    assert len(ev['metricsBefore']) >= 2
    assert ev['metricsBefore'][-1]['memAvailablePct'] == 64.0
    assert ev['metricsBefore'][-1]['roleRssMb'] == 120.0
    assert 'monitor-transition' in ev['sources']
    persisted = MonitorStore(tmp_path / 'monitor.db').recent_crash_incidents(10)
    assert len(persisted) == 1 and persisted[0]['id'] == inc['id']
    assert persisted[0]['summary'] == inc['summary']
    # 持续缺失不重复记录
    assert diag.observe(_snap(missing), now=1009.0) == []
    assert len(store.recent_crash_incidents(10)) == 1


def test_crash_event_ingest_and_merge_with_transition(tmp_path):
    cfg = _cfg(tmp_path)
    events_path = tmp_path / 'server' / 'crash-events.jsonl'
    store = MonitorStore(tmp_path / 'monitor.db')
    diag = CrashDiagnostics(cfg, store, now_fn=lambda: 2000.0,
                            event_log_query=lambda pids, since, until: [])
    running = _roles(backend={'status': 'running', 'pids': [222]})
    missing = _roles(backend={'status': 'missing', 'pids': []})
    diag.observe(_snap(running), now=2000.0)
    event = {
        'ts': 2003.0, 'source': 'proxy-watchdog', 'role': 'backend',
        'pid': 222, 'exitCode': 1, 'uptimeSec': 12.5,
        'logTail': 'Traceback (most recent call last):\nIOError: disk read failed\n',
    }
    events_path.write_text(json.dumps(event, ensure_ascii=False) + '\n', encoding='utf-8')
    incidents = diag.observe(_snap(missing), now=2004.0)
    # 事件先创建 + 本次 transition 合并，只有一条
    assert len(incidents) == 1
    assert len(store.recent_crash_incidents(10)) == 1
    inc = store.recent_crash_incidents(10)[0]
    assert inc['role'] == 'backend'
    assert inc['summary'].startswith('Python 异常：IOError: disk read failed')
    ev = inc['evidence']
    assert ev['exitCode'] == 1 and ev['uptimeSec'] == 12.5
    assert 'proxy-watchdog' in ev['sources'] and 'monitor-transition' in ev['sources']
    assert any('disk read failed' in line for line in ev['logTail'])
    # 追加新事件后续也能读到
    assert diag.observe(_snap(missing), now=2007.0) == []


def test_windows_event_and_unknown_fallback(tmp_path):
    cfg = _cfg(tmp_path)
    store = MonitorStore(tmp_path / 'monitor.db')

    def fake_query(pids, since, until):
        if 333 in pids:
            return [{'eventId': 1000, 'time': '2026-12-25T10:00:00Z',
                     'source': 'Application Error', 'processId': 333,
                     'pidMatched': True, 'exceptionCode': '0xc0000005',
                     'faultingModule': 'python312.dll', 'application': 'python.exe',
                     'message': 'Application Error'}]
        return []

    diag = CrashDiagnostics(cfg, store, now_fn=lambda: 3000.0,
                            event_log_query=fake_query)
    running = _roles(backend={'status': 'running', 'pids': [333]},
                     proxy={'status': 'running', 'pids': [444]})
    missing = _roles(backend={'status': 'missing', 'pids': []},
                     proxy={'status': 'missing', 'pids': []})
    diag.observe(_snap(running), now=3000.0)
    incs = diag.observe(_snap(missing), now=3003.0)
    by_role = {inc['role']: inc for inc in incs}
    assert by_role['backend']['category'] == 'native_crash'
    assert '访问冲突' in by_role['backend']['summary']
    assert by_role['backend']['evidence']['windowsEvents'][0]['processId'] == 333
    assert by_role['proxy']['category'] == 'unknown'
    assert '外部终止' in by_role['proxy']['summary']


def test_log_lines_redact_configured_secrets(tmp_path):
    cfg = _cfg(tmp_path)
    server_dir = tmp_path / 'server'
    (server_dir / 'proxy.log').write_text(
        f'ERROR boom token={cfg.token} db={cfg.stack.db_password}\n',
        encoding='utf-8')
    store = MonitorStore(tmp_path / 'monitor.db')
    diag = CrashDiagnostics(cfg, store, now_fn=lambda: 4000.0,
                            event_log_query=lambda pids, since, until: [])
    running = _roles(proxy={'status': 'running', 'pids': [555]})
    missing = _roles(proxy={'status': 'missing', 'pids': []})
    diag.observe(_snap(running), now=4000.0)
    inc = diag.observe(_snap(missing), now=4003.0)[0]
    joined = '\n'.join(inc['evidence']['logTail'])
    assert cfg.token not in joined
    assert cfg.stack.db_password not in joined
    assert '[redacted]' in joined

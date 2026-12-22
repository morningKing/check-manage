from monitor.collectors.logs import LogCollector
from monitor.collectors.runtime import fetch_runtime


class _Resp:
    def __init__(self, status, payload=None):
        self.status_code = status
        self._payload = payload
    def json(self):
        return self._payload


def test_log_collector_counts_errors_and_handles_read(tmp_path):
    p = tmp_path / 'ai-chat.log'
    p.write_text('INFO ok\nERROR boom\nTraceback (most recent call last):\n', encoding='utf-8')
    col = LogCollector({'chat': str(p)})
    out = col.collect(now=1000.0)
    assert out['last_error'] is None
    assert out['summary'][0]['source'] == 'chat'
    assert out['summary'][0]['window_sec'] == 300
    assert out['summary'][0]['error_count'] >= 2
    assert any('Traceback' in e['line'] for e in out['recent_errors'])
    with p.open('a', encoding='utf-8') as f:
        f.write('ERROR again\n')
    out2 = col.collect(now=1001.0)
    assert out2['summary'][0]['error_count'] >= 3
    assert any('ERROR again' in e['line'] for e in out2['recent_errors'])
    assert any('Traceback' in e['line'] for e in out2['recent_errors'])


def test_fetch_runtime_success_and_failure():
    calls = []

    def ok(url, timeout=None, headers=None):
        calls.append(url)
        return _Resp(200, {'threads': {'total': 70, 'byPrefix': {'waitress': 64}},
                           'sse': {'active': 2, 'max': 48},
                           'opencodeHubs': 1, 'listeners': 1})

    out = fetch_runtime('http://127.0.0.1:13001', 2, http_get=ok)
    assert calls == ['http://127.0.0.1:13001/metrics/runtime']
    assert out['threads']['total'] == 70 and out['sse']['active'] == 2

    def down(url, timeout=None, headers=None):
        return _Resp(404, {})
    assert fetch_runtime('http://127.0.0.1:13001', 2, http_get=down) is None

    def boom(url, timeout=None, headers=None):
        raise TimeoutError('timeout')
    assert fetch_runtime('http://127.0.0.1:13001', 2, http_get=boom) is None


def test_log_collector_rolling_window(tmp_path):
    p = tmp_path / 'chat.log'
    p.write_text('ERROR one\n', encoding='utf-8')
    col = LogCollector({'chat': str(p)})
    out = col.collect(now=1000.0)
    assert out['summary'][0]['error_count'] == 1
    assert out['summary'][0]['window_sec'] == 300
    assert col.collect(now=1200.0)['summary'][0]['error_count'] == 1
    with p.open('a', encoding='utf-8') as f:
        f.write('ERROR two\n')
    out = col.collect(now=1301.0)
    assert out['summary'][0]['error_count'] == 1
    out = col.collect(now=1602.0)
    assert out['summary'][0]['error_count'] == 0


def test_log_collector_recent_errors_capped_across_calls(tmp_path):
    p = tmp_path / 'chat.log'
    p.write_text(''.join(f'ERROR {i}\n' for i in range(5)), encoding='utf-8')
    col = LogCollector({'chat': str(p)})
    out = col.collect(now=1000.0)
    assert len(out['recent_errors']) == 5
    with p.open('a', encoding='utf-8') as f:
        f.write(''.join(f'ERROR {i}\n' for i in range(5, 20)))
    out = col.collect(now=1001.0)
    assert len(out['recent_errors']) == 20
    assert 'ERROR 0' in out['recent_errors'][0]['line']
    with p.open('a', encoding='utf-8') as f:
        f.write(''.join(f'ERROR {i}\n' for i in range(20, 25)))
    out = col.collect(now=1002.0)
    assert out['summary'][0]['error_count'] == 25
    assert len(out['recent_errors']) == 20
    assert 'ERROR 5' in out['recent_errors'][0]['line']
    assert 'ERROR 24' in out['recent_errors'][-1]['line']


def test_log_collector_partial_line_deferred(tmp_path):
    p = tmp_path / 'chat.log'
    p.write_text('ERROR part', encoding='utf-8')
    col = LogCollector({'chat': str(p)})
    out = col.collect(now=1000.0)
    assert out['last_error'] is None
    assert out['summary'][0]['error_count'] == 0
    assert out['recent_errors'] == []
    with p.open('a', encoding='utf-8') as f:
        f.write('ial\nERROR after\n')
    out = col.collect(now=1001.0)
    assert out['summary'][0]['error_count'] == 2
    assert [e['line'] for e in out['recent_errors']] == ['ERROR partial', 'ERROR after']
    out = col.collect(now=1002.0)
    assert out['summary'][0]['error_count'] == 2


def test_log_collector_rotation_and_truncation(tmp_path):
    p = tmp_path / 'chat.log'
    p.write_text('ERROR one\n', encoding='utf-8')
    col = LogCollector({'chat': str(p)})
    assert col.collect(now=1000.0)['summary'][0]['error_count'] == 1

    # Rotate to a new inode whose size regrew past the old offset.
    rotated = tmp_path / 'chat.log.new'
    rotated.write_text('ERROR two is longer\n', encoding='utf-8')
    rotated.replace(p)
    out = col.collect(now=1001.0)
    assert out['summary'][0]['error_count'] == 2
    assert any('two is longer' in e['line'] for e in out['recent_errors'])

    # Truncate the same inode below the old offset.
    p.write_text('ERROR longlonglonglong\n', encoding='utf-8')
    col2 = LogCollector({'chat': str(p)})
    assert col2.collect(now=1000.0)['summary'][0]['error_count'] == 1
    p.write_text('ERROR x\n', encoding='utf-8')
    out2 = col2.collect(now=1001.0)
    assert out2['summary'][0]['error_count'] == 2
    assert any(e['line'] == 'ERROR x' for e in out2['recent_errors'])


def test_log_collector_missing_file_and_later_created(tmp_path):
    missing = tmp_path / 'missing.log'
    col = LogCollector({'chat': str(missing)})
    out = col.collect(now=1000.0)
    assert out['last_error'] is None
    assert out['summary'][0]['error_count'] == 0
    missing.write_text('ERROR later\n', encoding='utf-8')
    out = col.collect(now=1001.0)
    assert out['summary'][0]['error_count'] == 1
    assert any('ERROR later' in e['line'] for e in out['recent_errors'])


def test_log_collector_required_patterns(tmp_path):
    patterns = [
        'ERROR x',
        'CRITICAL x',
        'Traceback (most recent call last):',
        'Exception boom',
        'HTTP 502',
        'Backend unavailable',
        'Read timeout',
        'TimeoutError: x',
        'Possible EventTarget memory leak',
        'MaxListenersExceededWarning: x',
        'Sse capacity full',
    ]
    p = tmp_path / 'chat.log'
    p.write_text('\n'.join(patterns + ['INFO ok', '1502 items']) + '\n', encoding='utf-8')
    col = LogCollector({'chat': str(p)})
    out = col.collect(now=1000.0)
    assert out['summary'][0]['error_count'] == len(patterns)


def test_log_collector_overlong_line_advances(tmp_path):
    p = tmp_path / 'chat.log'
    p.write_bytes(b'A' * (256 * 1024 + 1024))
    col = LogCollector({'chat': str(p)})
    out = col.collect(now=1000.0)
    assert out['last_error'] is None
    assert out['summary'][0]['error_count'] == 0
    with p.open('ab') as f:
        f.write(b'\nERROR after\n')
    out = col.collect(now=1001.0)
    assert out['summary'][0]['error_count'] == 1
    assert any('ERROR after' in e['line'] for e in out['recent_errors'])


def test_log_collector_isolates_source_exceptions(tmp_path):
    good = tmp_path / 'good.log'
    good.write_text('ERROR ok\n', encoding='utf-8')
    col = LogCollector({'bad': str(tmp_path / 'bad.log'), 'chat': str(good)})
    orig = col._read_new

    def fake(source, path):
        if source == 'bad':
            raise RuntimeError('boom')
        return orig(source, path)

    col._read_new = fake
    out = col.collect(now=1000.0)
    assert out['last_error'] == 'RuntimeError: boom'
    by_source = {s['source']: s for s in out['summary']}
    assert by_source['bad']['error_count'] == 0
    assert by_source['chat']['error_count'] == 1

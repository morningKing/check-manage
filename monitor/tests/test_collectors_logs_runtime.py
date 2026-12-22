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
    assert out['summary'][0]['error_count'] >= 2
    assert any('Traceback' in e['line'] for e in out['recent_errors'])
    p.open('a', encoding='utf-8').write('ERROR again\n')
    out2 = col.collect(now=1001.0)
    assert out2['summary'][0]['error_count'] >= 3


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

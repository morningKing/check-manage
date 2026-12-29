import http.client
import json
import os
import sys
import threading

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


def test_proxy_thread_snapshot_endpoint():
    import proxy
    from http.server import ThreadingHTTPServer

    server = ThreadingHTTPServer(('127.0.0.1', 0), proxy.ProxyHandler)
    port = server.server_address[1]
    t = threading.Thread(target=server.serve_forever, daemon=True)
    t.start()
    try:
        conn = http.client.HTTPConnection('127.0.0.1', port, timeout=3)
        try:
            conn.request('GET', '/__monitor/threads')
            resp = conn.getresponse()
            body = resp.read()
        finally:
            conn.close()
        assert resp.status == 200
        data = json.loads(body.decode('utf-8'))
        assert data['process'] == 'proxy'
        assert data['pid'] == os.getpid()
        assert isinstance(data['threads'], list) and data['threadsTotal'] >= 1
        assert any(t['isCaptureThread'] for t in data['threads'])
    finally:
        server.shutdown()
        server.server_close()

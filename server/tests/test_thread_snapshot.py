import os
import sys
import threading
import time

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils.thread_snapshot import classify_wait, snapshot_threads, thread_prefix


def test_thread_prefix_groups():
    assert thread_prefix('waitress-7') == 'waitress'
    assert thread_prefix('ThreadPoolExecutor-0_1') == 'ThreadPoolExecutor'
    assert thread_prefix('oc-event-hub-s1') == 'oc-event-hub'
    assert thread_prefix('sse-bus-abc') == 'sse-bus'
    assert thread_prefix('lease-hb-1') == 'lease-hb'
    assert thread_prefix('batch-worker-2') == 'batch-worker'
    assert thread_prefix('') == 'other'
    assert thread_prefix('custom-name') == 'custom'


def test_classify_wait_identifies_idle_queue_lock_socket():
    assert classify_wait([
        {'file': 'waitress/task.py', 'line': 1, 'function': 'handler_thread'},
        {'file': 'threading.py', 'line': 1, 'function': 'wait'},
    ]) == 'idle'
    assert classify_wait([
        {'file': 'socketserver.py', 'line': 1, 'function': 'serve_forever'},
    ]) == 'idle'
    assert classify_wait([
        {'file': 'http/server.py', 'line': 1, 'function': 'handle_one_request'},
        {'file': 'socket.py', 'line': 1, 'function': 'readline'},
    ]) == 'http_idle'
    assert classify_wait([
        {'file': 'queue.py', 'line': 1, 'function': 'get'},
        {'file': 'threading.py', 'line': 1, 'function': 'wait'},
    ]) == 'queue_wait'
    assert classify_wait([
        {'file': 'queue.py', 'line': 1, 'function': 'get'},
        {'file': 'flask/helpers.py', 'line': 1, 'function': 'stream_with_context'},
    ]) == 'stream_wait'
    assert classify_wait([
        {'file': 'threading.py', 'line': 1, 'function': 'wait'},
    ]) == 'lock_wait'
    assert classify_wait([
        {'file': 'concurrent/futures/_base.py', 'line': 1, 'function': 'result'},
    ]) == 'lock_wait'
    assert classify_wait([
        {'file': 'socket.py', 'line': 1, 'function': 'recv'},
    ]) == 'socket_wait'
    assert classify_wait([
        {'file': 'server/routes/ai_chat.py', 'line': 1, 'function': 'sse_events'},
    ]) == 'other'
    assert classify_wait([]) == 'other'


def test_snapshot_threads_captures_waiting_thread_and_stable_hash():
    ev = threading.Event()
    started = threading.Event()

    def waiter():
        started.set()
        ev.wait(5)

    t = threading.Thread(target=waiter, name='wait-test', daemon=True)
    t.start()
    try:
        assert started.wait(2)
        time.sleep(0.05)
        snap = snapshot_threads('backend', max_frames=5)
        assert snap['process'] == 'backend'
        assert snap['pid'] == os.getpid()
        assert snap['threadsTotal'] >= 2
        assert isinstance(snap['byPrefix'], dict) and snap['byPrefix'].get('wait', 0) >= 1
        by_name = {x['name']: x for x in snap['threads']}
        w = by_name['wait-test']
        assert w['prefix'] == 'wait'
        assert w['waitKind'] == 'lock_wait'
        assert w['top'] and w['top']['function'] == 'wait'
        assert 0 < len(w['frames']) <= 5
        assert w['frameCount'] >= len(w['frames'])
        assert len(w['stackHash']) == 12
        # 栈未变时指纹稳定
        snap2 = snapshot_threads('backend', max_frames=5)
        w2 = {x['name']: x for x in snap2['threads']}['wait-test']
        assert w2['stackHash'] == w['stackHash']
        # 采集线程自身被标记并排除在等待分类之外
        cap = [x for x in snap['threads'] if x['isCaptureThread']]
        assert len(cap) == 1 and cap[0]['waitKind'] == 'capture'
    finally:
        ev.set()
        t.join(timeout=2)


def test_snapshot_threads_max_threads_truncates():
    snap = snapshot_threads('backend', max_threads=1)
    assert snap['truncated'] is (snap['threadsTotal'] > 1)
    assert len(snap['threads']) == 1


def test_route_loopback_role_and_validation():
    from flask import Flask
    from routes.thread_metrics import thread_metrics_bp

    app = Flask(__name__)
    app.config['THREAD_SNAPSHOT_ROLE'] = 'worker'
    app.register_blueprint(thread_metrics_bp)
    c = app.test_client()
    resp = c.get('/metrics/threads', environ_base={'REMOTE_ADDR': '127.0.0.1'})
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['process'] == 'worker'
    assert isinstance(body['threads'], list) and body['threadsTotal'] >= 1

    resp = c.get('/metrics/threads', environ_base={'REMOTE_ADDR': '10.0.0.8'})
    assert resp.status_code == 403
    resp = c.get('/metrics/threads?max_frames=abc',
                 environ_base={'REMOTE_ADDR': '127.0.0.1'})
    assert resp.status_code == 400
    # 上限钳制：超大 max_frames 不报错
    resp = c.get('/metrics/threads?max_frames=9999&max_threads=9999',
                 environ_base={'REMOTE_ADDR': '127.0.0.1'})
    assert resp.status_code == 200


def test_main_app_exposes_metrics_threads(client):
    resp = client.get('/metrics/threads')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['process'] == 'backend'
    assert isinstance(body['threads'], list)

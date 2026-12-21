"""OpenCode /event 共享订阅 Hub 与 SSE 上游释放回归。

覆盖生产 Possible EventTarget memory leak（11 listeners）的三个根因：
1. 聊天 SSE 300s 收流只退出 generator，不关闭上游 subscribe_events；
2. 多个页签/listener/kefu 对同一工作区各开一条 /event；
3. 客服公开 SSE 没有生命周期、心跳与上游取消。
"""
import os
import queue
import socket
import sys
import threading
import time
import types
from contextlib import ExitStack
from unittest.mock import patch

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))


class _FakeClient:
    """可控的 OpenCode client：支持 hub 的 stop_event/on_response 取消协议。"""

    def __init__(self, max_seconds: float | None = None):
        self.calls: list[dict] = []
        self._q: queue.Queue = queue.Queue()
        self.connected = threading.Event()
        self.closed = threading.Event()
        self.close_called = threading.Event()
        self.stop_event = None
        self.max_seconds = max_seconds

    def push(self, evt):
        self._q.put(evt)

    def close(self):
        self.close_called.set()

    def subscribe_events(self, directory='', read_timeout=None, stop_event=None,
                         on_response=None):
        self.calls.append({'directory': directory,
                           'read_timeout': read_timeout,
                           'has_stop': stop_event is not None})
        self.stop_event = stop_event
        if on_response is not None:
            on_response(self)
        self.connected.set()
        deadline = (time.monotonic() + self.max_seconds
                    if self.max_seconds is not None else None)
        try:
            while True:
                if stop_event is not None and stop_event.is_set():
                    return
                if deadline is not None and time.monotonic() >= deadline:
                    return
                try:
                    evt = self._q.get(timeout=0.02)
                except queue.Empty:
                    continue
                if evt is None:
                    return
                yield evt
        finally:
            self.closed.set()


@pytest.fixture(autouse=True)
def _reset_hub():
    from utils import opencode_event_hub as hub
    hub.reset_for_tests()
    yield
    hub.reset_for_tests()


def _wait(predicate, timeout=2.0):
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(0.01)
    return predicate()


def test_hub_shares_one_upstream_per_workspace_and_fans_out():
    from utils import opencode_event_hub as hub
    fake = _FakeClient()
    sub1 = hub.subscribe(fake, '/ws/a')
    assert _wait(lambda: fake.connected.is_set())
    sub2 = hub.subscribe(fake, '/ws/a')
    sub_other = hub.subscribe(fake, '/ws/b')
    assert _wait(lambda: len(fake.calls) == 2)
    # 同目录两个订阅者只开一条上游：共享一个 /event 订阅
    assert [c['directory'] for c in fake.calls].count('/ws/a') == 1
    assert fake.calls[0]['has_stop'] is True

    evt = {'event': 'message.updated',
           'data': {'type': 'message.updated',
                    'properties': {'info': {'id': 'm1'}}}}
    fake.push(evt)
    assert sub1.queue.get(timeout=2) == evt
    assert sub2.queue.get(timeout=2) == evt

    sub1.close()
    assert not fake.closed.is_set()      # 仍有订阅者，上游保持
    sub2.close()
    assert fake.closed.wait(1.0)         # 最后一个离开才关闭上游
    assert fake.close_called.wait(1.0)   # 真实 client 走 on_response 关闭阻塞的流
    sub_other.close()
    assert _wait(lambda: hub.active_hub_count() == 0)


def test_hub_last_unsubscribe_cancels_blocked_upstream():
    from utils import opencode_event_hub as hub
    fake = _FakeClient()
    sub = hub.subscribe(fake, '/ws/blocked')
    assert _wait(lambda: fake.connected.is_set())
    start = time.monotonic()
    sub.close()
    assert fake.closed.wait(1.0), '最后一个订阅者离开后上游应被取消'
    assert time.monotonic() - start < 1.0
    assert _wait(lambda: hub.active_hub_count() == 0)


def test_hub_last_unsubscribe_aborts_real_blocked_http_read():
    """模拟 requests.Response.iter_lines 阻塞：close() 会被 BufferedReader
    读锁卡住，必须直接关闭底层 socket 才能让上游线程立即退出。

    修复前（只异步 resp.close()）该用例会超时失败：
    OpenCode 目录级 /event 在 server.connected 后基本静默，旧上游读超时
    1800s，SSE 收流后每个 Hub 会残留线程/连接/OC listener 最长 30 分钟。
    """
    from utils import opencode_event_hub as hub

    class _BlockingResponse:
        def __init__(self, sock):
            self._buf = sock.makefile('rb')
            # 与 requests.Response.raw(urllib3) -> _fp(http.client) -> fp
            # (BufferedReader) 的结构一致，供 Hub 找到真实底层 socket。
            self.raw = types.SimpleNamespace(
                _fp=types.SimpleNamespace(fp=self._buf))
            self.close_called = threading.Event()

        def close(self):
            self.close_called.set()
            self._buf.close()   # 模拟 requests：阻塞等 BufferedReader 读锁

    class _BlockingUpstream:
        def __init__(self):
            self.sock, self.peer = socket.socketpair()
            self.resp = _BlockingResponse(self.sock)
            self.connected = threading.Event()
            self.closed = threading.Event()

        def subscribe_events(self, directory='', read_timeout=None,
                             stop_event=None, on_response=None):
            if stop_event is not None and stop_event.is_set():
                return
            if on_response is not None:
                on_response(self.resp)
            self.connected.set()
            try:
                for line in self.resp._buf:   # 真实阻塞在 socket readline
                    if stop_event is not None and stop_event.is_set():
                        return
                    if line.strip():
                        yield {'event': 'x', 'data': {'type': 'x',
                                                      'properties': {}}}
            finally:
                self.closed.set()

    fake = _BlockingUpstream()
    sub = hub.subscribe(fake, '/ws/blocked-http')
    assert fake.connected.wait(1.0)
    time.sleep(0.05)   # 让 Hub 线程进入阻塞读
    start = time.monotonic()
    sub.close()
    assert fake.closed.wait(1.0), (
        'Hub 未打断阻塞中的上游 HTTP 读：线程/连接/OpenCode listener 残留')
    assert time.monotonic() - start < 1.0
    assert fake.resp.close_called.wait(1.0)   # 兜底 close 线程也能退出
    assert _wait(lambda: hub.active_hub_count() == 0)
    try:
        fake.peer.close()
    except OSError:
        pass


def test_hub_upstream_end_notifies_all_subscribers():
    from utils import opencode_event_hub as hub
    fake = _FakeClient()
    sub1 = hub.subscribe(fake, '/ws/end')
    sub2 = hub.subscribe(fake, '/ws/end')
    assert _wait(lambda: fake.connected.is_set())
    fake.push(None)
    assert sub1.queue.get(timeout=2) is None
    assert sub2.queue.get(timeout=2) is None
    assert _wait(lambda: hub.active_hub_count() == 0)


def test_persist_listener_uses_hub_and_releases_its_subscription(monkeypatch):
    """后台持久化 listener 走共享 Hub，回合一结束即 close 自己的订阅。"""
    from utils import chat_persist as cp
    from utils import opencode_event_hub as hub
    fake = _FakeClient()
    monkeypatch.setattr('utils.runtime.registry.client_for_session',
                        lambda sid: fake)
    seen = []

    def fake_run_listener(sid, oc, source, **kwargs):
        for evt in source:
            seen.append(evt)
            break   # 模拟回合已 idle 收尾返回

    monkeypatch.setattr(cp, '_run_listener', fake_run_listener)
    t = threading.Thread(target=cp._listener_thread,
                         args=('sess_hub', 'oc_hub', '/ws/listener'),
                         daemon=True)
    t.start()
    assert _wait(lambda: fake.connected.is_set())
    evt = {'event': 'message.updated',
           'data': {'type': 'message.updated', 'properties': {}}}
    fake.push(evt)
    t.join(2.0)
    assert not t.is_alive()
    assert seen == [evt]
    assert fake.closed.wait(1.0)
    assert _wait(lambda: hub.active_hub_count() == 0)


def test_chat_sse_lifetime_releases_upstream_subscription(client, admin_headers, monkeypatch):
    """SSE 到达 300s 寿命上限收流时，必须关闭上游 /event，而不是留 pump 线程。"""
    import routes.ai_chat as m
    from utils import opencode_event_hub as hub
    fake = _FakeClient()
    monkeypatch.setattr(m, 'SSE_PING_SEC', 0.05)
    monkeypatch.setattr(m, 'SSE_MAX_LIFETIME_SEC', 0.25)
    monkeypatch.setattr(m, '_load_session_for_user',
                        lambda sid, uid: (sid, uid, f'oc-{sid}', 'active',
                                          '/tmp/hub-sse-ws', None, None))
    monkeypatch.setattr(m, '_oc_client', lambda sid: fake)
    resp = client.get('/ai/chat/sessions/s-hub/events', headers=admin_headers)
    assert resp.status_code == 200
    started = time.monotonic()
    body = b''.join(resp.response).decode('utf-8')
    assert time.monotonic() - started < 2.0
    assert 'event: session.hello' in body
    assert fake.closed.wait(1.0), 'SSE 收流后上游 subscribe_events 仍未关闭'
    assert fake.close_called.wait(1.0)
    assert _wait(lambda: hub.active_hub_count() == 0)
    resp.close()


def test_kefu_sse_has_ping_lifetime_and_releases_upstream(client):
    """客服公开 SSE 补心跳/寿命，并在结束时取消共享订阅上游。"""
    import routes.kefu_public as kp
    from utils import opencode_event_hub as hub
    fake = _FakeClient(max_seconds=5.0)
    sess = ('sess_k', 'kefu-bot', 'oc_k', 'active', '/ws/kefu', 'kf_1', False)
    result: dict = {}

    def run():
        with ExitStack() as stack:
            stack.enter_context(patch.object(kp.kefu_repo, 'load_kefu_session',
                                             return_value=sess))
            stack.enter_context(patch.object(kp, '_oc_client', return_value=fake))
            stack.enter_context(patch.object(kp, '_sse_acquire', return_value=True))
            stack.enter_context(patch.object(kp, '_sse_acquire_ip', return_value=True))
            stack.enter_context(patch.object(kp, '_sse_release'))
            stack.enter_context(patch.object(kp, '_sse_release_ip'))
            stack.enter_context(patch.object(kp, 'KEFU_SSE_PING_SEC', 0.05, create=True))
            stack.enter_context(
                patch.object(kp, 'KEFU_SSE_MAX_LIFETIME_SEC', 0.3, create=True))
            resp = client.get('/kefu/sessions/sess_k/events?visitor_id=v1')
            result['status'] = resp.status_code
            result['body'] = resp.get_data(as_text=True)

    t = threading.Thread(target=run, daemon=True)
    t.start()
    t.join(2.0)
    assert not t.is_alive(), '客服 SSE 未按寿命上限收流'
    assert result.get('status') == 200
    assert ': ping' in result.get('body', '') or 'ping' in result.get('body', '')
    assert fake.closed.wait(1.0)
    assert fake.close_called.wait(1.0)
    assert _wait(lambda: hub.active_hub_count() == 0)

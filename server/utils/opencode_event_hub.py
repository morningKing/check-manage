"""Shared OpenCode /event subscription hub（按 runtime client + 工作区共享）。

问题背景（生产 OpenCode 报 `Possible EventTarget memory leak detected 11
event listeners added to [M$]`）：
- OpenCode 每条 `/event` 连接都会在其内部 EventTarget 上挂一个监听器；
- 之前聊天 SSE、后台持久化 listener、客服 SSE 各自调用
  `client.subscribe_events()`，同一会话一个浏览器页签就会产生 2 条 /event，
  多页签/多用户迅速超过 Node 默认 10 个监听器上限；
- 聊天 SSE 300s 收流只结束 Flask generator，pump 线程/上游 HTTP 流没有
  关闭，旧订阅会在重连后持续累积。

本模块提供按 (client 实例范围, 规范化工作区目录) 去重的共享上游：
- 同一工作区只保持 1 条 OpenCode `/event` 订阅；
- 每个订阅者一个独立 queue，上游事件扇出到所有 queue；
- 上游真实挂掉/结束时向所有订阅者投递 None 哨兵（与旧 pump 语义一致）；
- 最后一个订阅者离开时立即 set stop_event 并通过 on_response 关闭阻塞中的
  HTTP response，释放上游连接与线程；之后的新订阅会创建全新 Hub。
"""
from __future__ import annotations

import inspect
import logging
import os
import queue
import threading

logger = logging.getLogger(__name__)

try:
    # 共享上游的读超时：必须兼容后台 listener 的 30 分钟静默工具调用窗口。
    # SSE 自身另有 300s 生命周期上限，并在收流时显式关闭上游，因此这里取
    # 较长值不会让客户端线程无限滞留。旧 env AI_SSE_UPSTREAM_READ_TIMEOUT
    # 仅作兼容回退（显式配置时仍生效）。
    UPSTREAM_READ_TIMEOUT = float(
        os.getenv('OPENCODE_EVENT_HUB_READ_TIMEOUT', '')
        or os.getenv('AI_SSE_UPSTREAM_READ_TIMEOUT', '')
        or 1800)
except ValueError:
    UPSTREAM_READ_TIMEOUT = 1800.0

_lock = threading.Lock()
_hubs: dict[tuple, '_Hub'] = {}


def _norm_dir(directory: str | None) -> str:
    d = (directory or '').strip()
    if not d:
        return ''
    try:
        return os.path.normcase(os.path.normpath(d))
    except Exception:  # noqa: BLE001
        return d


def _scope_key(client, directory: str) -> tuple:
    """生产栈按 (client 类型, base_url, 目录) 共享；测试替身按对象身份隔离。"""
    try:
        from utils.opencode_client import OpenCodeClient
        if isinstance(client, OpenCodeClient):
            return ('v1', (getattr(client, 'base_url', '') or '').rstrip('/'),
                    _norm_dir(directory))
    except Exception:  # noqa: BLE001
        pass
    try:
        from utils.opencode_client_v2 import OpenCodeClientV2
        if isinstance(client, OpenCodeClientV2):
            return ('v2', (getattr(client, 'base_url', '') or '').rstrip('/'),
                    _norm_dir(directory))
    except Exception:  # noqa: BLE001
        pass
    return ('object', id(client), _norm_dir(directory))


class HubSubscription:
    """单个消费者的订阅句柄；可迭代，也可直接读 queue。"""

    __slots__ = ('_hub', '_sub_id', 'queue', '_closed')

    def __init__(self, hub: '_Hub', sub_id: int, q: queue.Queue):
        self._hub = hub
        self._sub_id = sub_id
        self.queue = q
        self._closed = False

    def close(self) -> None:
        if self._closed:
            return
        self._closed = True
        self._hub._unsubscribe(self._sub_id)

    def __iter__(self):
        while True:
            evt = self.queue.get()
            if evt is None:
                err = getattr(self._hub, '_error', None)
                if err is not None:
                    raise err
                return
            yield evt

    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class _Hub:
    def __init__(self, key: tuple, client, directory: str):
        self.key = key
        self.client = client
        self.directory = directory
        self._lock = threading.Lock()
        self._response_lock = threading.Lock()
        self._subscribers: dict[int, queue.Queue] = {}
        self._next_id = 0
        self._stop = threading.Event()
        self._started = False
        self._closed = False
        self._ended = False
        self._response = None
        self._thread: threading.Thread | None = None
        # 上游异常退出时保留错误：迭代订阅（后台 listener）据此区分「正常
        # 结束」与「上游崩溃」并打日志；SSE 直读 queue 仍只看 None 哨兵。
        self._error: BaseException | None = None

    # ---- subscriber lifecycle ----
    def add_subscriber(self, out_queue: queue.Queue | None = None):
        with self._lock:
            if self._closed:
                return None
            sub_id = self._next_id
            self._next_id += 1
            q = out_queue if out_queue is not None else queue.Queue()
            self._subscribers[sub_id] = q
            return HubSubscription(self, sub_id, q)

    def start(self) -> None:
        with self._lock:
            if self._started or self._closed:
                return
            self._started = True
            name = f'oc-event-hub-{self.directory[-24:] or "root"}'
        self._thread = threading.Thread(target=self._run, daemon=True,
                                        name=name[:64])
        self._thread.start()

    def _unsubscribe(self, sub_id: int) -> None:
        last = False
        with self._lock:
            q = self._subscribers.pop(sub_id, None)
            if q is not None:
                q.put(None)  # 唤醒可能正在 queue.get 的消费者
            last = (q is not None and not self._subscribers
                    and not self._closed)
        if last:
            self._shutdown()

    # ---- upstream thread ----
    def _close_response_async(self, resp) -> None:
        """在 daemon 线程关闭阻塞中的 requests Response。

        某些 Python/OS 组合下，对正在另一线程 read 的 HTTPResponse 调
        close() 会等待读锁（实测 Windows 上可阻塞数秒）；绝不能在 SSE
        请求线程/最后订阅者 close() 里同步等它。stop_event 已先置位，
        心跳行到达时迭代循环会尽快自行退出；异步 close 仅兜底无心跳、
        永久阻塞在 socket read 的极端场景。
        """
        if resp is None:
            return
        def _close():
            try:
                resp.close()
            except Exception:  # noqa: BLE001
                pass
        threading.Thread(target=_close, daemon=True,
                         name='oc-event-hub-close').start()

    def _remember_response(self, resp) -> None:
        with self._response_lock:
            self._response = resp
            stop = self._stop.is_set()
        if stop:
            self._close_response_async(resp)

    def _open_source(self):
        fn = self.client.subscribe_events
        kwargs = {'directory': self.directory,
                  'read_timeout': UPSTREAM_READ_TIMEOUT}
        try:
            params = inspect.signature(fn).parameters
        except (TypeError, ValueError):
            params = {}
        if 'stop_event' in params:
            kwargs['stop_event'] = self._stop
        if 'on_response' in params:
            kwargs['on_response'] = self._remember_response
        return fn(**kwargs)

    def _broadcast(self, evt) -> None:
        with self._lock:
            queues = list(self._subscribers.values())
        for q in queues:
            try:
                q.put_nowait(evt)
            except Exception:  # noqa: BLE001
                pass

    def _run(self) -> None:
        source = None
        try:
            if self._stop.is_set():
                return
            logger.info('opencode event hub start dir=%s', self.directory)
            source = self._open_source()
            for evt in source:
                if self._stop.is_set():
                    break
                self._broadcast(evt)
            if not self._stop.is_set():
                logger.info('opencode event hub upstream ended dir=%s',
                            self.directory)
        except Exception as exc:  # noqa: BLE001
            if not self._stop.is_set():
                self._error = exc
                logger.warning('opencode event hub upstream failed dir=%s',
                               self.directory, exc_info=True)
        finally:
            try:
                close_src = getattr(source, 'close', None)
                if close_src is not None:
                    close_src()
            except Exception:  # noqa: BLE001
                pass
            with self._response_lock:
                resp, self._response = self._response, None
            if resp is not None:
                try:
                    resp.close()
                except Exception:  # noqa: BLE001
                    pass
            self._finish()

    def _finish(self) -> None:
        with self._lock:
            if self._ended:
                return
            self._ended = True
            self._closed = True
            queues = list(self._subscribers.values())
            self._subscribers.clear()
        for q in queues:
            try:
                q.put_nowait(None)
            except Exception:  # noqa: BLE001
                pass
        _unregister(self)
        logger.info('opencode event hub stop dir=%s', self.directory)

    def _shutdown(self) -> None:
        with self._lock:
            if self._closed:
                return
            self._closed = True
            self._stop.set()
        _unregister(self)
        with self._response_lock:
            resp = self._response
        self._close_response_async(resp)
        # 上游线程在 try/finally 里退出并完成队列清理。

    def force_close(self) -> None:
        with self._lock:
            self._closed = True
            self._stop.set()
            queues = list(self._subscribers.values())
            self._subscribers.clear()
        for q in queues:
            try:
                q.put_nowait(None)
            except Exception:  # noqa: BLE001
                pass
        with self._response_lock:
            resp = self._response
        self._close_response_async(resp)


def _unregister(hub: _Hub) -> None:
    with _lock:
        if _hubs.get(hub.key) is hub:
            _hubs.pop(hub.key, None)


def subscribe(client, directory: str = '', *,
              out_queue: queue.Queue | None = None) -> HubSubscription:
    """订阅某个工作区的共享 OpenCode /event 流。

    同一 (client 栈, 目录) 只存在一个上游订阅；返回订阅句柄，调用方必须
    在结束时 `close()`（或使用 with）。上游结束时所有 queue 会收到 None。
    """
    key = _scope_key(client, directory)
    start = False
    with _lock:
        hub = _hubs.get(key)
        if hub is None or hub._closed:
            hub = _Hub(key, client, directory)
            _hubs[key] = hub
            start = True
        sub = hub.add_subscriber(out_queue)
        if sub is None:
            hub = _Hub(key, client, directory)
            _hubs[key] = hub
            start = True
            sub = hub.add_subscriber(out_queue)
    if start:
        hub.start()
    return sub


def active_hub_count() -> int:
    with _lock:
        return len(_hubs)


def reset_for_tests() -> None:
    """测试隔离/排障用：关闭并清空所有 Hub（不影响生产正常路径）。"""
    with _lock:
        hubs = list(_hubs.values())
        _hubs.clear()
    for hub in hubs:
        try:
            hub.force_close()
        except Exception:  # noqa: BLE001
            pass

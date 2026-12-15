"""SSE 并发准入与连接存活辅助（生产大面积 30s 超时 = waitress 线程被 SSE 占满）。

waitress 是同步 WSGI：每条 SSE 长连接整段占用一个 worker 线程。此前只有总数
64 的线程池，AI 助手页签（聊天流 + 批事件流）在 keep-alive 路由缓存下离开页面
也不释放，累积几十分钟就把 64 个线程全部钉死 → 所有 REST 请求在队列里排到
前端 axios 30s 超时，页面大面积报 `timeout of 30000ms exceeded`。

本模块给 AI chat 的 SSE 路由提供两道保险：
1. **准入上限 + REST 预留**：并发 SSE 槽位最多 `BACKEND_THREADS - 预留`（默认
   `64 - 16 = 48`，env `AI_SSE_MAX_CONCURRENT` 可显式覆盖），超限立即返回
   503 + `Retry-After`，浏览器 EventSource 退避重连，**REST 永远保留可用线程**。
2. **快速探测死连接**：SSE ping 帧附带可配填充字节（`AI_SSE_PING_PAD_BYTES`，
   默认 16KB/15s）迅速填满死连接/proxy 缓冲区，配合 proxy 的 SSE 写超时让
   服务端秒~分钟级感知断连并释放线程（旧 10B/15s 需要 ~27h 才填满 64KB）。
"""
import logging
import os
import threading
import time

logger = logging.getLogger(__name__)

_DEFAULT_BACKEND_THREADS = 64
_DEFAULT_RESERVE_DIVISOR = 4
_DEFAULT_PING_PAD_BYTES = 16 * 1024
_REJECT_LOG_INTERVAL_SEC = 60.0

_lock = threading.Lock()
_active = 0
_last_reject_log = 0.0
_ping_frames: dict[int, str] = {}


def _env_positive_int(name: str, default: int) -> int:
    raw = (os.getenv(name) or '').strip()
    if not raw:
        return default
    try:
        value = int(raw)
    except ValueError:
        return default
    return value if value > 0 else default


def max_concurrent_sse() -> int:
    """SSE 并发上限。显式 env 优先；否则线程数 - 预留（默认 64 - 16 = 48）。"""
    override = (os.getenv('AI_SSE_MAX_CONCURRENT') or '').strip()
    if override:
        try:
            value = int(override)
        except ValueError:
            value = 0
        if value > 0:
            return value
    threads = _env_positive_int('BACKEND_THREADS', _DEFAULT_BACKEND_THREADS)
    reserve = max(1, threads // _DEFAULT_RESERVE_DIVISOR)
    return max(1, threads - reserve)


def active_sse_count() -> int:
    with _lock:
        return _active


class SseSlot:
    """幂等释放的准入槽位：generator finally 与 Response.close 都会调用。"""

    __slots__ = ('_released',)

    def __init__(self) -> None:
        self._released = False

    def release(self) -> None:
        if self._released:
            return
        self._released = True
        global _active
        with _lock:
            _active = max(0, _active - 1)


def acquire_sse_slot():
    """占用一个 SSE 槽位；满载返回 None（调用方回 503 + Retry-After）。"""
    global _active, _last_reject_log
    limit = max_concurrent_sse()
    with _lock:
        if _active < limit:
            _active += 1
            return SseSlot()
        active_now = _active
    now = time.monotonic()
    if now - _last_reject_log >= _REJECT_LOG_INTERVAL_SEC:
        _last_reject_log = now
        logger.warning(
            'sse capacity full: active=%d limit=%d (BACKEND_THREADS=%s) — '
            'rejecting new stream with 503 until a slot frees',
            active_now, limit, os.getenv('BACKEND_THREADS') or str(_DEFAULT_BACKEND_THREADS),
        )
    return None


def ping_pad_bytes() -> int:
    """ping 帧填充字节数；env 设为 0 可关闭（仅测试/排障用）。"""
    raw = (os.getenv('AI_SSE_PING_PAD_BYTES') or '').strip()
    if raw == '0':
        return 0
    if not raw:
        return _DEFAULT_PING_PAD_BYTES
    try:
        value = int(raw)
    except ValueError:
        return _DEFAULT_PING_PAD_BYTES
    return max(0, value)


def ping_frame() -> str:
    """SSE 注释心跳帧（EventSource 不可见），带填充字节加速死连接探测。"""
    pad = ping_pad_bytes()
    frame = _ping_frames.get(pad)
    if frame is None:
        # 单行注释：SSE 规范一行注释以 ':' 开头，直到换行都忽略；填充用空格
        frame = ': ping' + (' ' * pad) + '\n\n'
        _ping_frames[pad] = frame
    return frame


def reset_for_tests() -> None:
    """测试隔离：清空并发计数与 reject 日志节流。"""
    global _active, _last_reject_log
    with _lock:
        _active = 0
    _last_reject_log = 0.0

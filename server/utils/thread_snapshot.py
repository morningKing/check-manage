"""线程等待现场快照（只读诊断）。

供独立监控进程的 ``/metrics/threads`` 抓取：返回每个 Python 线程的等待分类、
顶部栈帧、受限深度栈帧与稳定指纹（stack_hash），用于分析线程卡死
（socket / DB / 锁 / 队列等待）的现场。

只取 Python 栈帧位置（文件/行/函数），不读局部变量、不执行目标线程代码。
"""
from __future__ import annotations

import hashlib
import json
import os
import sys
import threading
import time
from functools import lru_cache
from pathlib import Path

MAX_FRAMES_DEFAULT = 25
MAX_THREADS_DEFAULT = 256
MAX_FRAMES_LIMIT = 80
MAX_THREADS_LIMIT = 512
CAPTURE_MODULE_FILE = os.path.normcase(os.path.abspath(__file__))


def thread_prefix(name: str) -> str:
    """把线程名归一成便于聚合的短前缀（监控历史/摘要按前缀计数）。"""
    name = name or ''
    if name.startswith('ThreadPoolExecutor'):
        return 'ThreadPoolExecutor'
    if name.startswith('waitress'):
        return 'waitress'
    if name.startswith('oc-event-hub'):
        return 'oc-event-hub'
    if name.startswith('sse-bus'):
        return 'sse-bus'
    if name.startswith('lease-hb'):
        return 'lease-hb'
    if name.startswith('batch-worker'):
        return 'batch-worker'
    return name.split('-', 1)[0] or 'other'


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


@lru_cache(maxsize=1024)
def _display_file(filename: str) -> str:
    """仓库内文件显示相对仓库根路径，其余保留原路径（便于跨机排查）。

    同一 co_filename 每次采样反复出现，缓存结果避免每次 resolve 走文件系统。
    """
    if not filename:
        return ''
    try:
        p = Path(filename).resolve()
        root = _repo_root()
        try:
            return p.relative_to(root).as_posix()
        except ValueError:
            return p.as_posix()
    except (OSError, ValueError):
        return str(filename).replace('\\', '/')


def _extract_frames(frame, max_frames: int) -> tuple[list[dict], int]:
    """从最内层栈帧向外收集（跳过本模块自身），返回 (frames, total_depth)。"""
    frames: list[dict] = []
    depth = 0
    while frame is not None:
        code = frame.f_code
        filename = code.co_filename or ''
        if os.path.normcase(os.path.abspath(filename)) != CAPTURE_MODULE_FILE:
            depth += 1
            if len(frames) < max_frames:
                frames.append({
                    'file': _display_file(filename),
                    'line': int(frame.f_lineno or 0),
                    'function': code.co_name or '',
                })
        frame = frame.f_back
    return frames, depth


def _has_frame(frames: list[dict], *, file_suffixes=(), functions=()) -> bool:
    for fr in frames:
        path = str(fr.get('file') or '').replace('\\', '/').lower()
        fn = str(fr.get('function') or '')
        if file_suffixes and any(path.endswith(s) for s in file_suffixes):
            if not functions or fn in functions:
                return True
    return False


def classify_wait(frames: list[dict], name: str = '') -> str:
    """按可见 Python 栈帧粗分等待形态（启发式，非权威；未命中返回 'other'）。

    C 扩展阻塞调用（psycopg2/socket.recv/time.sleep 等）在栈上只留下调用方
    帧，无法区分，归入 other；前端仍可看到顶部栈帧判断。**不把正常空闲线程
    误判为卡死**：waitress 等待任务、HTTP keep-alive 等待下一请求归为 idle。
    """
    # 1) 正常空闲：waitress 工作线程在 handler_thread 的 Condition.wait 里等任务
    if _has_frame(frames, file_suffixes=('waitress/task.py',), functions=('handler_thread',)):
        return 'idle'
    # ThreadingHTTPServer / socketserver 的 accept / serve_forever 循环
    if _has_frame(frames, file_suffixes=('socketserver.py',),
                  functions=('_handle_request_noblock', 'serve_forever')):
        return 'idle'
    # HTTP 长连接 keep-alive 下等待下一请求（http/server.py handle_one_request）
    if _has_frame(frames, file_suffixes=('http/server.py',), functions=('handle_one_request',)):
        return 'http_idle'
    # SSE 流生成器：stream_with_context 挂在生成器调用链上（长连接正常等待）
    if _has_frame(frames, file_suffixes=('flask/helpers.py',),
                  functions=('stream_with_context',)):
        return 'stream_wait'
    # 2) queue.Queue.get/put（其内部也会出现 threading.py wait，先判 queue）
    if _has_frame(frames, file_suffixes=('queue.py',), functions=('get', 'put')):
        return 'queue_wait'
    # 3) 线程/条件/锁等待
    if _has_frame(frames, file_suffixes=('threading.py',),
                  functions=('wait', 'acquire', '_wait_for_tstate_lock')):
        return 'lock_wait'
    if _has_frame(frames, file_suffixes=('concurrent/futures/_base.py',),
                  functions=('wait', 'result')):
        return 'lock_wait'
    # 4) 网络/IO 等待（socket/ssl/select/urllib3/requests/http.client 等）
    if _has_frame(frames, file_suffixes=(
            'socket.py', 'ssl.py', 'selectors.py', 'select.py',
            'http/client.py', 'urllib3/', 'requests/',
            '/_socket.py', 'asyncio/base_events.py')):
        return 'socket_wait'
    return 'other'


def snapshot_threads(process: str = 'backend', *, max_frames: int = MAX_FRAMES_DEFAULT,
                     max_threads: int = MAX_THREADS_DEFAULT) -> dict:
    """采集当前进程全部线程的等待现场快照（JSON 可序列化）。"""
    t0 = time.perf_counter()
    max_frames = max(1, min(int(max_frames), MAX_FRAMES_LIMIT))
    max_threads = max(1, min(int(max_threads), MAX_THREADS_LIMIT))
    current_ident = threading.get_ident()
    frames_by_ident = sys._current_frames()
    try:
        thread_objs = list(threading.enumerate())
    except Exception:  # noqa: BLE001 —— 枚举与线程退出并发时不应让诊断接口 500
        thread_objs = []
    ordered = sorted(thread_objs, key=lambda t: (
        0 if getattr(t, 'ident', None) == current_ident else 1,
        str(getattr(t, 'name', '') or ''),
        int(getattr(t, 'ident', 0) or 0),
    ))
    by_prefix: dict[str, int] = {}
    wait_kinds: dict[str, int] = {}
    threads: list[dict] = []
    for t in ordered[:max_threads]:
        ident = getattr(t, 'ident', None)
        name = str(getattr(t, 'name', '') or f'Thread-{ident}')
        frame = frames_by_ident.get(ident) if ident is not None else None
        try:
            frames, depth = _extract_frames(frame, max_frames)
        except Exception:  # noqa: BLE001
            frames, depth = [], 0
        is_capture = (ident == current_ident)
        wait_kind = 'capture' if is_capture else classify_wait(frames, name)
        prefix = thread_prefix(name)
        by_prefix[prefix] = by_prefix.get(prefix, 0) + 1
        wait_kinds[wait_kind] = wait_kinds.get(wait_kind, 0) + 1
        hash_src = json.dumps([[f['file'], f['line'], f['function']] for f in frames],
                              ensure_ascii=False)
        threads.append({
            'ident': ident,
            'nativeId': getattr(t, 'native_id', None),
            'name': name,
            'daemon': bool(getattr(t, 'daemon', False)),
            'prefix': prefix,
            'isCaptureThread': is_capture,
            'waitKind': wait_kind,
            'top': frames[0] if frames else None,
            'frames': frames,
            'frameCount': depth,
            'stackHash': hashlib.sha256(hash_src.encode('utf-8')).hexdigest()[:12] if frames else '',
        })
    return {
        'ts': int(time.time() * 1000),
        'process': str(process or 'backend'),
        'pid': os.getpid(),
        'threadsTotal': len(thread_objs),
        'truncated': len(thread_objs) > max_threads,
        'byPrefix': by_prefix,
        'waitKinds': wait_kinds,
        'capturedMs': round((time.perf_counter() - t0) * 1000, 2),
        'threads': threads,
    }

"""对外查询接口的短响应缓存 + 条件请求（ETag / 304）（对外查询减压批 ③④，2026-12-16）。

外部系统高频轮询 `GET /v1/ai-batches` 与 `GET /v1/ai-batches/{id}` 时，内容往往
一次都没变，服务端却每次都把全部批次重新聚合一遍，并且与内部页面、SSE 长连接
抢同一批 waitress 线程和 DB 池连接。本模块在**视图层**给这两个接口加两层缓冲：

1. **响应短缓存**（`OPENAPI_CACHE_TTL_SECONDS`，默认 3s）：同一密钥、同一 URL 的
   重复请求在窗口内直接回上次算好的响应体，不碰数据库。
   - 缓存键含**密钥 id**：对外数据严格按密钥隔离（`list_batches(api_key_id=...)`），
     缓存不能成为跨密钥读到对方批次的旁路。
   - **写后即失效**：本密钥在本蓝图下发过的任何写请求（创建/取消/重试/追加/
     继续……不论成败）都会让它名下的缓存整体作废，「改完立刻查」读到的一定是新状态。
   - 缓存只在鉴权**之后**生效（装饰器放在 @api_key_required 之内），被停用的密钥
     拿不到任何缓存响应。

2. **终态批次续用**（`OPENAPI_CACHE_TERMINAL_TTL_SECONDS`，默认 30s）：过了短窗口
   之后，终态批次不必整段重算——用两条走索引的小查询取一份「指纹」（批行状态/
   计数/完成时间 + 子任务汇总），指纹没变就继续回缓存。终态批次是轮询的长尾
   （集成方常对已完成的批次继续轮询），这一层把它们的单次成本从「全量聚合」降到
   「两条小查询」。代价是**滞后上限**：终态批次经旁路（界面上的操作、门禁重算）
   发生但不改指纹列的变化，最多 30 秒后才在对外接口上可见；经本密钥 API 的变更
   与一切会改批行/子任务状态的变更仍然即时可见。设 0 关闭这一层。

3. **条件请求**：每个 200 响应带弱 ETag（响应体的 SHA-256）。调用方回传
   `If-None-Match` 且与将返回的响应体一致时回 304（无响应体）——省的是带宽和
   调用方的解析，不是服务端的查询。响应头 `Cache-Control: private, no-cache` +
   `Vary: X-API-Key`：允许调用方本地保存并每次回带 ETag 复核，但不允许共享缓存
   在不同密钥之间复用同一份响应。

响应头 `X-Cache: HIT|MISS` 标出本次是否来自缓存，便于现场判断缓存是否在起作用。

仅适用单进程部署（生产单 waitress 进程），与 utils/rate_limit.py 同一前提；
进程重启即清空，不落盘。ETag 取弱标记（`W/`）：app.py 的 gzip 钩子会在本模块
之后按 Accept-Encoding 改变内容编码，强标记要求字节级一致，在这里不成立。
"""
import hashlib
import os
import threading
import time
from collections import OrderedDict
from functools import wraps
from urllib.parse import urlencode

from flask import Response, g, request

_now = time.monotonic

DEFAULT_TTL_SECONDS = 3.0
DEFAULT_TERMINAL_TTL_SECONDS = 30.0
# 内存上限：只防被刷（大量不同密钥 × 不同查询串 × 大批次响应），正常流量远低于它。
_MAX_ENTRIES = 256
_MAX_BODY_BYTES = 4 * 1024 * 1024
_MAX_TOTAL_BYTES = 64 * 1024 * 1024

_lock = threading.Lock()
_entries: "OrderedDict[tuple, _Entry]" = OrderedDict()   # LRU：尾部最新
_epochs: dict[str, int] = {}                             # 密钥 id -> 失效纪元
_total_bytes = 0


class _Entry:
    __slots__ = ('body', 'etag', 'content_type', 'stored_at', 'terminal', 'stamp')

    def __init__(self, body, etag, content_type, stored_at, terminal, stamp):
        self.body = body
        self.etag = etag
        self.content_type = content_type
        self.stored_at = stored_at
        self.terminal = terminal
        self.stamp = stamp


def _env_num(name: str, default: float) -> float:
    raw = (os.getenv(name) or '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= 0 else default


def ttl_seconds() -> float:
    """响应短缓存窗口；0 = 整个特性关闭（不缓存、不发 ETag）。每次现读 env。"""
    return _env_num('OPENAPI_CACHE_TTL_SECONDS', DEFAULT_TTL_SECONDS)


def terminal_ttl_seconds() -> float:
    """终态批次的续用上限；0 = 关闭（过了短窗口一律重算）。"""
    return _env_num('OPENAPI_CACHE_TERMINAL_TTL_SECONDS', DEFAULT_TERMINAL_TTL_SECONDS)


def cached(*, revalidate=None):
    """缓存 GET 视图的 200 响应。**必须放在 @api_key_required 之内**（最靠近视图）。

    `revalidate(entry)`：终态续用时调用，入参为缓存条目，返回「当前指纹」；
    与 `entry.stamp`（视图在 g.openapi_cache_stamp 里留下的那份）相等才续用。
    视图另外用 `g.openapi_cache_terminal = True` 声明「这份响应属于终态批次」。
    """
    def decorator(view):
        @wraps(view)
        def wrapper(*args, **kwargs):
            if request.method not in ('GET', 'HEAD'):
                return view(*args, **kwargs)
            ttl = ttl_seconds()
            key_id = (getattr(g, 'api_key_info', None) or {}).get('id')
            if ttl <= 0 or not key_id:
                return view(*args, **kwargs)

            if_none_match = request.headers.get('If-None-Match')
            cache_key = (key_id, _epoch(key_id), request.path, _query_key())
            entry = _get(cache_key)
            if entry is not None:
                age = _now() - entry.stored_at
                if age <= ttl:
                    return _serve_entry(entry, if_none_match, 'HIT')
                if (entry.terminal and entry.stamp is not None
                        and age <= terminal_ttl_seconds()
                        and revalidate is not None
                        and _safe_revalidate(revalidate, entry) == entry.stamp):
                    return _serve_entry(entry, if_none_match, 'HIT')
                _drop(cache_key)

            rv = view(*args, **kwargs)
            response = _as_response(rv)
            if response is None or response.status_code != 200 or response.direct_passthrough:
                return rv
            body = response.get_data()
            etag = _etag_for(body)
            if _etag_matches(if_none_match, etag):
                return _not_modified(etag, 'MISS')
            response.headers['ETag'] = _format_etag(etag)
            response.headers['Cache-Control'] = 'private, no-cache'
            response.headers['Vary'] = 'X-API-Key'
            response.headers['X-Cache'] = 'MISS'
            if len(body) <= _MAX_BODY_BYTES:
                _put(cache_key, _Entry(
                    body=body, etag=etag,
                    content_type=response.headers.get('Content-Type'),
                    stored_at=_now(),
                    terminal=bool(getattr(g, 'openapi_cache_terminal', False)),
                    stamp=getattr(g, 'openapi_cache_stamp', None)))
            return rv
        return wrapper
    return decorator


def bust_on_mutation(response):
    """蓝图 after_request 钩子：本密钥发过的任何写请求（成功与否）都让它名下的
    缓存作废——调用方「改完立刻查」读到的一定是新状态。成败一律作废是有意为之：
    失败的写请求也可能已经改了一部分（如取消已生效、删除因等待收敛超时而 409）。"""
    if request.method in ('GET', 'HEAD', 'OPTIONS'):
        return response
    key_id = (getattr(g, 'api_key_info', None) or {}).get('id')
    if key_id:
        invalidate_key(key_id)
    return response


def invalidate_key(key_id: str) -> None:
    """让某把密钥名下的全部缓存响应作废（纪元 +1，并直接摘掉旧条目）。"""
    with _lock:
        _epochs[key_id] = _epochs.get(key_id, 0) + 1
        for cache_key in [k for k in _entries if k[0] == key_id]:
            _drop_locked(cache_key)


def reset_for_tests() -> None:
    """测试隔离：清空缓存与纪元（conftest 每个用例前后调用）。"""
    global _total_bytes
    with _lock:
        _entries.clear()
        _epochs.clear()
        _total_bytes = 0


# ---------- 内部 ----------

def _as_response(rv):
    """把视图返回值归一成 Response：只认 Response 本身或 (Response, status[, headers])
    元组；其余（字符串、dict 等）返回 None = 不缓存，原样交回 Flask 处理。"""
    if isinstance(rv, Response):
        return rv
    if (isinstance(rv, tuple) and rv and isinstance(rv[0], Response)):
        response = rv[0]
        if len(rv) > 1 and isinstance(rv[1], int):
            response.status = rv[1]
        if len(rv) > 2 and isinstance(rv[2], (dict, list)) and rv[2]:
            response.headers.extend(rv[2])
        return response
    return None


def _epoch(key_id: str) -> int:
    with _lock:
        return _epochs.get(key_id, 0)


def _query_key() -> str:
    """查询串规范化：参数顺序不同的同一请求应命中同一条缓存。"""
    return urlencode(sorted(request.args.items(multi=True)))


def _etag_for(body: bytes) -> str:
    return hashlib.sha256(body).hexdigest()[:32]


def _format_etag(etag: str) -> str:
    return f'W/"{etag}"'


def _etag_matches(if_none_match: str | None, etag: str) -> bool:
    """RFC 9110 §13.1.2：If-None-Match 用弱比较，`*` 匹配任意。"""
    if not if_none_match:
        return False
    if if_none_match.strip() == '*':
        return True
    for candidate in if_none_match.split(','):
        candidate = candidate.strip()
        if candidate.startswith('W/'):
            candidate = candidate[2:]
        if candidate.strip('"') == etag:
            return True
    return False


def _cache_headers(response: Response, etag: str, state: str) -> Response:
    response.headers['ETag'] = _format_etag(etag)
    response.headers['Cache-Control'] = 'private, no-cache'
    response.headers['Vary'] = 'X-API-Key'
    response.headers['X-Cache'] = state
    return response


def _not_modified(etag: str, state: str) -> Response:
    return _cache_headers(Response(status=304), etag, state)


def _serve_entry(entry: _Entry, if_none_match: str | None, state: str) -> Response:
    if _etag_matches(if_none_match, entry.etag):
        return _not_modified(entry.etag, state)
    response = Response(entry.body, status=200, content_type=entry.content_type)
    return _cache_headers(response, entry.etag, state)


def _safe_revalidate(revalidate, entry: _Entry):
    """指纹查询失败不能连累接口：按「无法确认未变」处理（返回一个必然不等的值）。"""
    try:
        return revalidate(entry)
    except Exception:
        return object()


def _get(cache_key):
    with _lock:
        entry = _entries.get(cache_key)
        if entry is not None:
            _entries.move_to_end(cache_key)
        return entry


def _put(cache_key, entry: _Entry) -> None:
    global _total_bytes
    with _lock:
        if cache_key in _entries:
            _drop_locked(cache_key)
        _entries[cache_key] = entry
        _total_bytes += len(entry.body)
        while len(_entries) > _MAX_ENTRIES or _total_bytes > _MAX_TOTAL_BYTES:
            _drop_locked(next(iter(_entries)))


def _drop(cache_key) -> None:
    with _lock:
        _drop_locked(cache_key)


def _drop_locked(cache_key) -> None:
    """调用方必须已持有 _lock。"""
    global _total_bytes
    entry = _entries.pop(cache_key, None)
    if entry is not None:
        _total_bytes -= len(entry.body)

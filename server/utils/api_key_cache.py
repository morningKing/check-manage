"""API 密钥鉴权的查询短缓存 + last_used_at 节流写（对外查询减压批 ①，2026-12-16）。

外部系统高频轮询 Open API 时，`auth.api_key_required` 原先**每个请求**都要借一条
DB 池连接做两件事：

1. `SELECT api_keys ... WHERE key_hash = %s`——`key_hash` 上没有索引（表上只有主键），
   每次都是顺扫；
2. `UPDATE api_keys SET last_used_at = NOW()`——**热行写**：同一把密钥的并发请求在
   同一行上串行等待，等待期间各自占着一条池连接。轮询越密，池越紧，最后与 SSE、
   内部页面一起排队。

本模块对应地做两件事：

- **查询结果短缓存**（`API_KEY_CACHE_TTL_SECONDS`，默认 3s）：只缓存**有效**密钥，
  停用的不缓存（重新启用即时生效）。停用/删除由管理端点显式失效
  （`routes/api_keys.py` 调 `invalidate`），不靠等 TTL；TTL 只是兜底，覆盖
  「属主角色被改」这类不走密钥管理页的变更。
- **last_used_at 节流写**（`API_KEY_LAST_USED_WRITE_SECONDS`，默认 300s）：改成
  SQL 里的条件更新（`WHERE last_used_at IS NULL OR last_used_at < NOW() - 间隔`），
  窗口内的重复请求不产生行锁与 WAL。条件写在 SQL 里而不是进程内计数，是为了在
  多进程部署（dev 的 Werkzeug reloader）下同样成立。展示语义随之变为
  「最近一次使用，最多滞后一个写入窗口」。

仅适用单进程部署（生产单 waitress 进程），与 `utils/rate_limit.py` 同一前提。
"""
import os
import threading
import time

_now = time.monotonic

DEFAULT_TTL_SECONDS = 3.0
DEFAULT_LAST_USED_WRITE_SECONDS = 300
# 上限只防内存（被刷大量不同密钥时）；正常部署的密钥数远小于它。
_MAX_ENTRIES = 1024

_lock = threading.Lock()
_entries: dict[str, tuple[float, tuple]] = {}    # key_hash -> (到期时刻, 密钥行)


def _env_num(name: str, default: float, *, minimum: float = 0.0) -> float:
    raw = (os.getenv(name) or '').strip()
    if not raw:
        return default
    try:
        value = float(raw)
    except ValueError:
        return default
    return value if value >= minimum else default


def ttl_seconds() -> float:
    """密钥查询缓存窗口；0 = 关闭（每个请求都回库）。每次调用现读 env，便于排障热改。"""
    return _env_num('API_KEY_CACHE_TTL_SECONDS', DEFAULT_TTL_SECONDS)


def last_used_write_seconds() -> int:
    """last_used_at 的真写间隔；最小 1s（0 会让节流失效退回每请求一写）。"""
    return int(_env_num('API_KEY_LAST_USED_WRITE_SECONDS',
                        DEFAULT_LAST_USED_WRITE_SECONDS, minimum=1))


def get(key_hash: str, loader, *, cacheable=None):
    """取密钥行：窗口内直接回缓存，否则调 `loader()` 回库。

    `loader` 返回密钥行元组（无效密钥返回 None）并抛出任何 DB 错误——错误不缓存，
    照旧向上冒泡成 500，不被这里吞掉。只有 `loader` 返回非 None 且 `cacheable(row)`
    为真（缺省恒真）的行才进缓存。
    """
    ttl = ttl_seconds()
    if ttl <= 0:
        return loader()
    now = _now()
    with _lock:
        hit = _entries.get(key_hash)
        if hit is not None and hit[0] > now:
            return hit[1]
    row = loader()
    if row is None or (cacheable is not None and not cacheable(row)):
        return row
    now = _now()
    with _lock:
        if len(_entries) >= _MAX_ENTRIES:
            _purge_locked(now)
            while len(_entries) >= _MAX_ENTRIES:
                _entries.pop(next(iter(_entries)))
        _entries[key_hash] = (now + ttl, row)
    return row


def invalidate(key_id: str | None = None) -> None:
    """让某把密钥（按 id）的缓存失效；`key_id` 为 None 时清空全部。

    密钥管理页的停用/启用/删除在落库成功后调用——行形状见 auth._load_api_key_row
    （下标 0 是 id）。
    """
    with _lock:
        if key_id is None:
            _entries.clear()
            return
        for key_hash, (_, row) in list(_entries.items()):
            if row and row[0] == key_id:
                del _entries[key_hash]


def reset_for_tests() -> None:
    """测试隔离：清空缓存（conftest 每个用例前调用）。"""
    with _lock:
        _entries.clear()


def _purge_locked(now: float) -> None:
    """调用方必须已持有 _lock。"""
    for key_hash, expires_at in list(_entries.items()):
        if expires_at[0] <= now:
            del _entries[key_hash]

"""PG 连接预算自检——对外 API 独立进程启动时调用一次。

单机单实例的 max_connections 是所有进程连接池「上限之和」的天花板。第二个
后端进程的池是叠加在现有各池之上的：算不清就会在高峰撞上
`FATAL: sorry, too many clients already`（psycopg2 侧是 OperationalError，
两个进程一起 500）。所以宁可启动时算明白、超了就退出，由 proxy 回退主后端。
"""
import logging

import psycopg2

logger = logging.getLogger(__name__)

# 各占用方的上限（最坏口径）。改数字前先核对对应代码：
MAIN_POOL_MAXCONN = 72     # server/db.py POOL_MAXCONN 默认值（tests/test_perf_config_defaults.py 锁定）
MCP_POOL_MAXCONN = 5       # mcp-server/db.py SimpleConnectionPool(1, 5)
BATCH_LISTEN_DIRECT = 1    # utils/batch_engine.py _listen_connect 的专用直连
TRANSIENT_DIRECT = 5       # 导入池(IMPORT_CONCURRENCY+1=3) + 字段索引调度器直连 + 1 条余量


class ConnectionBudgetExceeded(RuntimeError):
    """本进程的连接池放不进 PG 剩余连接预算。"""


def budget(max_connections: int, superuser_reserved: int, *,
           main_pool: int = MAIN_POOL_MAXCONN, mcp_pool: int = MCP_POOL_MAXCONN,
           transient: int = TRANSIENT_DIRECT, listen: int = BATCH_LISTEN_DIRECT) -> dict:
    """纯函数：返回 {'available': int, 'others': {...}}。available 可为负。"""
    others = {'main_pool': main_pool, 'mcp_pool': mcp_pool,
              'batch_listen': listen, 'transient': transient}
    return {'available': max_connections - superuser_reserved - sum(others.values()),
            'others': others}


def exceeds(own_pool: int, available: int) -> bool:
    return own_pool > available


def _message(own_pool: int, rep: dict, max_connections: int, reserved: int) -> str:
    o = rep['others']
    return (
        f'连接预算超限：本进程 DB 池上限 {own_pool} > 可用 {rep["available"]}\n'
        f'  算式：max_connections={max_connections} − 预留 {reserved} − 其他占用方 '
        f'{sum(o.values())} = {rep["available"]}\n'
        f'  其他占用方（最坏口径）：主后端池 {o["main_pool"]} / MCP 池 {o["mcp_pool"]} / '
        f'批 worker LISTEN 直连 {o["batch_listen"]} / 瞬态直连预留 {o["transient"]}\n'
        '处理（三选一）：① 上调 PG max_connections（需重启 PG）；'
        '② 下调 OPENAPI_DB_POOL_MAXCONN（同时下调 OPENAPI_THREADS，保持 线程数 < 池上限）；'
        '③ 关闭拆分：OPENAPI_SPLIT=0。'
    )


def check_own_pool(own_pool: int, *, main_pool: int | None = None,
                   db_config: dict | None = None) -> dict:
    """连库读 max_connections / superuser_reserved_connections，校验 own_pool。

    通过返回 budget() 的 dict；超预算抛 ConnectionBudgetExceeded（消息含算式）。
    """
    from config import DB_CONFIG
    conn = psycopg2.connect(connect_timeout=5, **(db_config or DB_CONFIG))
    try:
        with conn.cursor() as cur:
            cur.execute("SELECT current_setting('max_connections')::int, "
                        "current_setting('superuser_reserved_connections')::int")
            max_connections, reserved = cur.fetchone()
    finally:
        conn.close()
    rep = budget(max_connections, reserved,
                 main_pool=MAIN_POOL_MAXCONN if main_pool is None else main_pool)
    if exceeds(own_pool, rep['available']):
        raise ConnectionBudgetExceeded(_message(own_pool, rep, max_connections, reserved))
    logger.info('connection budget ok: own_pool=%d available=%d (max_connections=%d others=%s)',
                own_pool, rep['available'], max_connections, rep['others'])
    return rep

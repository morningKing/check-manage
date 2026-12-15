"""探针专用后端启动器（对外查询减压探针的「服务端」）。

在一个独立进程里、用**指定的代码目录**起一个 waitress 后端，并在本进程内给
DB 池装上计数器：统计 SQL 执行次数、连接借出次数、按语句归类的明细，经
GET /__probe_stats 暴露给探针客户端（probe.py）。

两个刻意的前提，与单测完全一致：
- 进程伪装成「pytest 在驱动」（往 sys.modules 塞一个空 pytest 模块）：app.py
  据此不启动任何后台 worker / 调度器——否则批 worker 会来认领测试库里探针
  种下的会话，把测量现场改掉。
- 数据库强制指向 casemanage_test，绝不连开发库。

用法（由 probe.py 调用，一般不手工跑）：
    python serve_probe.py --server-dir <某检出的 server 目录> --port 3781 \
        --env-file <本机 server/.env 的路径>
"""
import argparse
import json
import os
import re
import sys
import threading
import types
from collections import Counter

_stats = {'execute': 0, 'getconn': 0}
_by_statement = Counter()
_lock = threading.Lock()


def _classify(operation):
    """语句归一：首个动词 + 涉及的表名，让明细一眼能看懂。"""
    text = re.sub(r'\s+', ' ', str(operation)).strip()
    verb = text.split(' ', 1)[0].upper()
    hit = re.search(r'\b(?:FROM|INTO|UPDATE|JOIN)\s+([a-z_]+)', text, re.I)
    return f'{verb} {hit.group(1)}' if hit else verb


def snapshot(reset=False):
    with _lock:
        out = {'execute': _stats['execute'], 'getconn': _stats['getconn'],
               'by_statement': dict(_by_statement)}
        if reset:
            _stats['execute'] = 0
            _stats['getconn'] = 0
            _by_statement.clear()
        return out


def _counting_cursor(factory):
    """给一种 cursor_factory 造一个会计数的子类。"""
    counting = type('Counting' + factory.__name__, (factory,), {})

    def _counted(self, operation, *args, **kwargs):
        with _lock:
            _stats['execute'] += 1
            _by_statement[_classify(operation)] += 1
        return factory.execute(self, operation, *args, **kwargs)

    counting.execute = _counted
    return counting


class TracedConnection:
    """包一层连接：只接管 cursor()（换成计数游标），其余属性原样透传。

    默认游标（不传 cursor_factory）也要计数——批任务查询路径里绝大多数语句
    走的是默认游标，只数 RealDict 游标会把「SQL/请求」低估一个数量级。
    """

    def __init__(self, conn):
        import psycopg2.extensions
        self._conn = conn
        self._default = psycopg2.extensions.cursor
        self._factories = {}

    def cursor(self, cursor_factory=None, *args, **kwargs):
        base = cursor_factory or self._default
        counting = self._factories.get(base)
        if counting is None:
            counting = self._factories[base] = _counting_cursor(base)
        kwargs['cursor_factory'] = counting
        return self._conn.cursor(*args, **kwargs)

    def __getattr__(self, name):
        return getattr(self._conn, name)


def install_tracer():
    import psycopg2.pool

    getconn = psycopg2.pool.ThreadedConnectionPool.getconn
    putconn = psycopg2.pool.ThreadedConnectionPool.putconn

    def traced_getconn(self, key=None):
        with _lock:
            _stats['getconn'] += 1
        conn = getconn(self, key)
        return conn if isinstance(conn, TracedConnection) else TracedConnection(conn)

    def traced_putconn(self, conn, key=None, close=False):
        return putconn(self, conn._conn if isinstance(conn, TracedConnection) else conn,
                       key, close)

    psycopg2.pool.ThreadedConnectionPool.getconn = traced_getconn
    psycopg2.pool.ThreadedConnectionPool.putconn = traced_putconn


class StatsEndpoint:
    """WSGI 包一层：/__probe_stats 返回计数（?reset=1 读后清零），其余原样交回。"""

    def __init__(self, next_app):
        self._next = next_app

    def __call__(self, environ, start_response):
        if environ.get('PATH_INFO') == '/__probe_stats':
            body = json.dumps(snapshot(
                reset='reset=1' in (environ.get('QUERY_STRING') or ''))).encode()
            start_response('200 OK', [('Content-Type', 'application/json'),
                                      ('Content-Length', str(len(body)))])
            return [body]
        return self._next(environ, start_response)


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument('--server-dir', required=True)
    parser.add_argument('--port', type=int, required=True)
    parser.add_argument('--env-file', required=True)
    parser.add_argument('--no-tracer', action='store_true',
                        help='不装计数器（__probe_stats 恒回 0）。用于确认计数器本身'
                             '没有影响延迟测量，尤其是并发场景')
    args = parser.parse_args()

    server_dir = os.path.abspath(args.server_dir)
    sys.path.insert(0, server_dir)
    os.chdir(server_dir)
    from dotenv import load_dotenv
    load_dotenv(os.path.abspath(args.env_file), override=False)   # 只读本机连接配置
    os.environ['DB_NAME'] = 'casemanage_test'
    os.environ.setdefault('BACKEND_THREADS', '64')
    sys.modules.setdefault('pytest', types.ModuleType('pytest'))  # 关掉全部后台 worker

    if not args.no_tracer:
        install_tracer()
    from app import app as flask_app
    from waitress import serve
    print(f'[serve_probe] serving {server_dir} on 127.0.0.1:{args.port} '
          f'(db={os.environ["DB_NAME"]})', flush=True)
    serve(StatsEndpoint(flask_app), host='127.0.0.1', port=args.port, threads=64,
          _quiet=True)


if __name__ == '__main__':
    main()

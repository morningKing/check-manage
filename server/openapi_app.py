"""对外 AI 接口独立进程入口（proxy.py 在 OPENAPI_SPLIT=1 时拉起的第二个后端）。

与 app.py 的关系：**只复用蓝图，不 import app.py**。因此启动迁移、保留期清理、
插件落盘、12 个后台 worker/调度器、ai-chat.log 的滚动文件 handler 一概不执行
——「不跑后台任务」是构造保证的，不靠在 app.py 里逐处加开关。后台执行（批任务
认领、子会话推进、编排调度）仍全部在主后端；本进程只做 DB 读写，
get_worker().notify() 经 pg_notify 唤醒主后端的 dispatcher。

serve 方式（proxy.py::start_openapi_backend）：
    python -c "import openapi_app; from waitress import serve; \
               serve(openapi_app.app, host='127.0.0.1', port=3004, threads=12)"
只绑回环：唯一合法调用方是本机 proxy。
"""
import os
import sys
import threading

from flask import Flask, jsonify
from flask_cors import CORS

import db
from config import CORS_ALLOWED_ORIGINS
from routes.open_api_ai_sessions import open_api_ai_sessions_bp
from routes.open_api_batches import open_api_batches_bp
from routes.open_api_orchestrations import open_api_orchestrations_bp
from routes.open_api_prompt_templates import open_api_prompt_templates_bp
from routes.thread_metrics import thread_metrics_bp
from utils import batch_engine, conn_budget
from utils.logging_setup import setup_logging
from utils.openapi_hooks import register_openapi_hooks
from utils.openapi_split import API_PREFIXES

ROLE = 'openapi'
ROLE_HEADER = 'X-Backend-Role'

# 日志只走 stderr（proxy 把子进程 stdout/stderr 落到 proxy-openapi.log）。
# 不能挂 ai-chat.log：那是主后端的滚动文件，Windows 下两个进程滚同一个文件
# 会让轮转失败、文件无限增长。
setup_logging(to_file=False)


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, '') or default)
    except (TypeError, ValueError):
        return default


# 线程数 / 池上限由 proxy 经 env 传入；这里的默认值只在不经 proxy 手工拉起时生效。
THREADS = max(1, _env_int('BACKEND_THREADS', 12))


def _check_connection_budget() -> None:
    # 主后端池的上限另起一个名字传进来：本进程的 DB_POOL_MAXCONN 已被覆写成自己的值。
    main_pool = _env_int('DB_POOL_MAIN_MAXCONN', conn_budget.MAIN_POOL_MAXCONN)
    conn_budget.check_own_pool(db.POOL_MAXCONN, main_pool=main_pool)


if 'pytest' not in sys.modules:       # 与 app.py 同一约定：测试进程导入不带副作用
    _check_connection_budget()

batch_engine.use_pg_notifier()

# static_folder=None：本进程只服务 Open API，不服务静态文件（也免得 Flask 默认
# 挂上 /static 路由，破坏「只注册拆分前缀」的约束）。
app = Flask('openapi_app', static_folder=None)
if CORS_ALLOWED_ORIGINS:
    CORS(app, origins=CORS_ALLOWED_ORIGINS)

app.config['THREAD_SNAPSHOT_ROLE'] = ROLE
for _bp in (open_api_batches_bp, open_api_ai_sessions_bp,
            open_api_orchestrations_bp, open_api_prompt_templates_bp,
            thread_metrics_bp):
    app.register_blueprint(_bp)
register_openapi_hooks(app)


def background_threads() -> list[str]:
    """不是 waitress 工作线程的后台线程名（排序）。waitress 3 的工作线程命名
    `waitress-N`（3.0.2 实测，线程目标是 handler_thread）；两类特征都认。"""
    out = []
    for t in threading.enumerate():
        target = getattr(t, '_target', None)
        if t.name == 'MainThread' or t.name.startswith('waitress') \
                or getattr(target, '__name__', '') == 'handler_thread':
            continue
        out.append(t.name)
    return sorted(out)


@app.after_request
def _mark_role(response):
    """响应头标出承载进程：排障时 curl -i 一眼看出隔离是否生效（主后端没有此头）。"""
    response.headers[ROLE_HEADER] = ROLE
    return response


@app.get('/healthz')
def healthz():
    """proxy 启动探测 + 运维自证：角色、线程/池配置、不该存在的后台线程。"""
    return jsonify({'role': ROLE, 'pid': os.getpid(), 'threads': THREADS,
                    'dbPoolMaxconn': db.POOL_MAXCONN, 'prefixes': list(API_PREFIXES),
                    'backgroundThreads': background_threads()})


if __name__ == '__main__':
    from waitress import serve
    serve(app, host='127.0.0.1', port=_env_int('OPENAPI_PORT', 3004), threads=THREADS)

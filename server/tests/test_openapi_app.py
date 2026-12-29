"""openapi_app.py：对外 AI 接口独立进程入口。

核心断言是「构造保证」：导入它不启动任何线程、不导入 app.py、不碰 ai-chat.log；
路由与主应用的对应前缀逐一相同；只注册被拆分的前缀。"""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

# 模块级导入 app：路由对账用例要用主应用；在收集阶段导入与全量运行一致
# （避免 app.py 在 app 夹具的 patch 窗口内才首次导入——conftest 既有脆弱点）。
from app import app  # noqa: F401,E402

_SERVER_DIR = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


@pytest.fixture(autouse=True)
def _restore_pg_notifier():
    """openapi_app 导入时会注入 _PgNotifier；本文件之外的测试不该继承它。"""
    from utils import batch_engine
    saved = batch_engine._PG_NOTIFIER
    yield
    batch_engine._PG_NOTIFIER = saved


@pytest.fixture
def oapp():
    import openapi_app
    openapi_app.app.config['TESTING'] = True
    return openapi_app.app


def _run_snippet(code: str, env_extra: dict) -> subprocess.CompletedProcess:
    """在独立解释器里执行 code（不经 pytest → 导入副作用与生产一致，连 casemanage_test）。"""
    env = {**os.environ, 'DB_NAME': 'casemanage_test', 'FLASK_DEBUG': '0',
           'BACKEND_THREADS': '12', 'DB_POOL_MAXCONN': '14', 'PYTHONIOENCODING': 'utf-8',
           **env_extra}
    return subprocess.run([sys.executable, '-c', code], cwd=_SERVER_DIR, env=env,
                          capture_output=True, text=True, encoding='utf-8',
                          errors='replace', timeout=120)


def test_only_split_prefixes_plus_healthz_are_registered(oapp):
    from utils.openapi_split import API_PREFIXES
    rules = {r.rule for r in oapp.url_map.iter_rules()}
    assert '/healthz' in rules
    # 线程快照仅本机回环（monitor 诊断用），不属于对外 API 拆分前缀
    assert '/metrics/threads' in rules
    stray = sorted(r for r in rules - {'/healthz', '/metrics/threads'}
                   if not any(r == p or r.startswith(p + '/') for p in API_PREFIXES))
    assert stray == [], f'注册了拆分范围外的路由：{stray}'


def test_route_parity_with_main_app(oapp, app):
    from utils.openapi_split import API_PREFIXES

    def rules(flask_app):
        return {(r.rule, frozenset(m for m in r.methods if m not in ('HEAD', 'OPTIONS')))
                for r in flask_app.url_map.iter_rules()
                if any(r.rule == p or r.rule.startswith(p + '/') for p in API_PREFIXES)}

    assert rules(oapp) == rules(app)


def test_responses_carry_the_role_header(oapp):
    resp = oapp.test_client().get('/v1/ai-batches')          # 不带 X-API-Key
    assert resp.status_code == 401
    assert resp.headers['X-Backend-Role'] == 'openapi'


def test_internal_and_main_only_routes_do_not_exist_here(oapp):
    c = oapp.test_client()
    assert c.get('/ai/chat/sessions').status_code == 404
    assert c.get('/v1/memories').status_code == 404            # mem0 单写者：刻意不注册
    assert c.get('/v1/ai-approvals').status_code == 404         # 内部 JWT 接口


def test_healthz_reports_role_and_config(oapp):
    import openapi_app
    body = oapp.test_client().get('/healthz').get_json()
    assert body['role'] == 'openapi'
    assert body['dbPoolMaxconn'] == openapi_app.db.POOL_MAXCONN
    assert body['prefixes'] == list(openapi_app.API_PREFIXES)
    # backgroundThreads「为空」不在 pytest 进程里断言（别的测试可能留下守护线程）：
    # 由 test_import_starts_no_threads_and_never_imports_app 与真链路探针 A 段负责
    assert isinstance(body['backgroundThreads'], list)


def test_shared_hooks_and_pg_notifier_are_wired():
    # 注入与钩子注册都发生在导入期；模块可能已被更早的用例导入且夹具已复位注入，
    # 这里重载以重新执行导入期接线。
    import importlib
    import openapi_app
    importlib.reload(openapi_app)
    from utils import batch_engine, openapi_hooks
    assert openapi_hooks._ai_open_api_body_limit in openapi_app.app.before_request_funcs[None]
    assert openapi_hooks._gzip_json_response in openapi_app.app.after_request_funcs[None]
    assert isinstance(batch_engine.get_worker(), batch_engine._PgNotifier)


def test_import_starts_no_threads_and_never_imports_app():
    code = ('import json, sys, threading; import openapi_app; '
            'print(json.dumps({"threads": [t.name for t in threading.enumerate()], '
            '"app_imported": "app" in sys.modules}))')
    r = _run_snippet(code, {})
    assert r.returncode == 0, r.stderr[-2000:]
    out = json.loads(r.stdout.strip().splitlines()[-1])
    assert out['threads'] == ['MainThread'], out
    assert out['app_imported'] is False


def test_logging_never_touches_ai_chat_log():
    code = ('import json, logging; import openapi_app; '
            'print(json.dumps([getattr(h, "baseFilename", "") '
            'for h in logging.getLogger().handlers]))')
    r = _run_snippet(code, {})
    assert r.returncode == 0, r.stderr[-2000:]
    paths = json.loads(r.stdout.strip().splitlines()[-1])
    assert not any(p.endswith('ai-chat.log') for p in paths), paths


def test_budget_exceeded_refuses_to_start():
    r = _run_snippet('import openapi_app', {'DB_POOL_MAXCONN': '400'})
    assert r.returncode != 0
    assert 'ConnectionBudgetExceeded' in r.stderr and '连接预算超限' in r.stderr


def test_thread_snapshot_endpoint_reports_openapi_role(oapp):
    resp = oapp.test_client().get('/metrics/threads')
    assert resp.status_code == 200
    body = resp.get_json()
    assert body['process'] == 'openapi'
    assert isinstance(body['threads'], list) and body['threadsTotal'] >= 1

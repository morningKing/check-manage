# 对外 AI 接口独立进程拆分实施计划

> **For agentic workers:** REQUIRED SUB-SKILL: Use superpowers:subagent-driven-development (recommended) or superpowers:executing-plans to implement this plan task-by-task. Steps use checkbox (`- [ ]`) syntax for tracking.

**Goal:** 生产入口 `proxy.py` 在 `OPENAPI_SPLIT=1` 时把对外 AI 任务类接口（`/api/v1/{ai-batches,ai-sessions,ai-orchestrations,prompt-templates}`）路由到一个独立的后端进程，独享 waitress 线程池与 DB 连接池；并补一个可在生产库复核索引覆盖的诊断段。

**Architecture:** 新入口模块 `server/openapi_app.py` 只注册被拆分的 4 个蓝图，不导入 `app.py`，因此启动迁移、调度器、12 个后台启动器一概不执行（构造保证，不靠开关）。后台执行仍在主后端；独立进程里的 `get_worker().notify()` 改为 `pg_notify` 唤醒主后端 dispatcher 已有的 LISTEN 连接。`proxy.py` 新增唯一的"按路径选上游"决策点，独立进程拒连时回退主后端。路由分类、共用钩子、连接预算各自收敛为一个共用模块。

**Tech Stack:** Python 3.12 / Flask 3 / waitress 3.0.2 / psycopg2 / PostgreSQL 18；pytest（`casemanage_test`）；Vue 3 + TypeScript（仅日志查看器选项一处）。

**Spec:** `docs/superpowers/specs/2026-12-16-openapi-process-split-design.md`（计划与 spec 一起读；决策以 spec 为准）

**拍板前提：** 本计划按 spec §8 的推荐项编写（D1 默认关 / D2 不动 PG、12 线程池 14 / D3 只拆 4 个 AI 前缀 / D4 拒连回退）。若裁定不同，对应改动点是：D2 → Task 4 测试数字与 Task 6 默认值；D3 → Task 2 的 `API_PREFIXES` 与 Task 5 的蓝图列表；D4 → Task 6 Step 5b 的 `bases` 回退逻辑。

## Global Constraints

- 分支 `feat/openapi-process-split`，从 `main` 开；功能开发走特性分支，验证后再合 main。
- TDD：每个任务先写失败测试、跑红、再实现、跑绿、独立 commit。
- **Mimosa 钩子**（Edit/Write）：`open(变量, 'w')` 必拦——写文件用 `pathlib.Path(...).open('w', ...)`；`cursor.execute` 的首参必须是字面量内联，不能是变量或拼接结果。
- `proxy.py` 的 `[N/5]` 步骤标记**不可改编号、不可新增编号**（`tests/test_suggest_editor_rule_ai.py:95`、`e2e/suggest-editor-rules.spec.ts:474,502`、`utils/suggest_editor_rule_ai.py:161,164` 依赖）。
- `proxy.py::start_backend` 的源码**不动**：`tests/test_proxy.py:152-155` 与 `tests/test_perf_config_defaults.py:33-39` 按源码字面断言它内部的内容。新启动器是独立函数。
- 本计划**不新增迁移**（无 schema 变更）。
- server 单测跑 `casemanage_test`（conftest 引导）。单文件命令统一：
  `cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/<文件> -q`
- 全量 pytest 必须串行且先停 dev 栈；`tests/test_routes_ai_chat.py` 单独执行会挂起。
- 命名固定：env `OPENAPI_SPLIT` / `OPENAPI_PORT` / `OPENAPI_THREADS` / `OPENAPI_DB_POOL_MAXCONN`；模块 `openapi_app` / `utils.openapi_split` / `utils.openapi_hooks` / `utils.conn_budget`；响应头 `X-Backend-Role`；进程类型标签 `对外API后端`。
- 默认值固定：`OPENAPI_SPLIT` 默认关；`OPENAPI_PORT=3004`；`OPENAPI_THREADS=12`；`OPENAPI_DB_POOL_MAXCONN=14`；主后端池默认 72（`db.py`、`conn_budget.py`、`proxy.py` 三处必须一致）。
- 前端依赖安装用 `npm install --legacy-peer-deps`。
- **与第 1 档分支 `feat/openapi-query-cache` 的协同**：那边没动 `app.py` / `proxy.py`，但改了 `server/auth.py`、`server/utils/batch_repo.py`、`server/routes/open_api_batches.py` 与 `server/tests/conftest.py`，并给 `open_api_batches_bp` 挂了蓝图级 `after_request(openapi_cache.bust_on_mutation)`。该钩子随蓝图进入独立进程，不需要额外接线；它自述只适用单进程部署，拆分后的陈旧上界仍是缓存 TTL（见 spec §9）。两个分支先后合并后，要在独立进程上重跑那边的探针 `e2e/manual/openapi-query-probe/`。

---

### Task 1: 共用钩子抽取（纯重构）

**Files:**
- Create: `server/utils/openapi_hooks.py`
- Modify: `server/app.py:156-222`
- Test: `server/tests/test_openapi_hooks.py`

**Interfaces:**
- Produces: `utils.openapi_hooks.register_openapi_hooks(app) -> None`；钩子函数 `_ai_open_api_body_limit`、`_gzip_json_response`；常量 `GZIP_MIN_SIZE`、`GZIP_COMPRESS_LEVEL`。Task 5 依赖。

- [ ] **Step 1: 写失败测试** — 新建 `server/tests/test_openapi_hooks.py`：

```python
"""utils/openapi_hooks.py：对外 Open API 的应用级钩子（请求体门 + JSON gzip）。

钩子从 app.py 原样搬出，行为必须一致——主后端（回退时仍承载 /v1）与
openapi_app.py 共用这一份实现。"""
import gzip
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import openapi_hooks


def test_main_app_registers_the_shared_hooks(app):
    assert openapi_hooks._ai_open_api_body_limit in app.before_request_funcs[None]
    assert openapi_hooks._gzip_json_response in app.after_request_funcs[None]


def test_body_limit_hook_rejects_oversized_json_before_auth(client, monkeypatch):
    # 不带 X-API-Key：门没生效会是 401，生效则先于鉴权回 413
    monkeypatch.setattr('utils.upload_limits.body_limit_for_path', lambda path: 16)
    resp = client.post('/v1/ai-batches', json={'name': 'x' * 40})
    assert resp.status_code == 413
    assert resp.get_json()['code'] == 'PAYLOAD_TOO_LARGE'


def test_body_limit_hook_ignores_paths_without_limit(client, monkeypatch):
    monkeypatch.setattr('utils.upload_limits.body_limit_for_path',
                        lambda path: 16 if path.startswith('/v1/') else None)
    assert client.post('/auth/login', json={'n': 'x' * 40}).status_code != 413


def test_register_on_fresh_app_gzips_large_json_only_when_accepted():
    from flask import Flask, jsonify

    app = Flask('_openapi_hooks_test')
    openapi_hooks.register_openapi_hooks(app)

    @app.get('/big')
    def big():
        return jsonify({'pad': 'x' * 4096})

    @app.get('/small')
    def small():
        return jsonify({'ok': True})

    c = app.test_client()
    zipped = c.get('/big', headers={'Accept-Encoding': 'gzip'})
    assert zipped.headers['Content-Encoding'] == 'gzip'
    assert b'"pad"' in gzip.decompress(zipped.data)
    assert 'Content-Encoding' not in c.get('/big').headers             # 没声明 gzip 不压
    assert 'Content-Encoding' not in c.get(
        '/small', headers={'Accept-Encoding': 'gzip'}).headers         # 小于门槛不压
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_openapi_hooks.py -q` → FAIL（`ModuleNotFoundError: utils.openapi_hooks`）。

- [ ] **Step 3: 新建 `server/utils/openapi_hooks.py`**。先 Read `server/app.py:156-222`，把其中**两个函数与两行常量及其注释**剪切进下面的框架：去掉两行 `@app.before_request` / `@app.after_request` 装饰器，函数体、docstring、行内注释逐字保留。

```python
"""对外 Open API 的应用级钩子——app.py 与 openapi_app.py 共用同一份实现。

两个钩子原本直接写在 app.py 里。对外 AI 接口拆出独立进程后，主后端（回退时
仍承载 /v1）和独立进程都必须挂着同样的钩子，各抄一份必然漂移，所以收敛到这里、
两边各调一次 register_openapi_hooks()（Flask 不对钩子去重，一个 app 只调一次）。
"""
import gzip

from flask import jsonify, request

# ——粘贴 app.py 原 GZIP_MIN_SIZE / GZIP_COMPRESS_LEVEL 两行常量及注释——


# ——粘贴原 _ai_open_api_body_limit 函数（不含装饰器）——


# ——粘贴原 _gzip_json_response 函数（不含装饰器）——


def register_openapi_hooks(app) -> None:
    """把两个应用级钩子挂到 app 上。"""
    app.before_request(_ai_open_api_body_limit)
    app.after_request(_gzip_json_response)
```

- [ ] **Step 4: 改 `server/app.py`** — 用下面三行替换原 156–222 行（两个带装饰器的函数与两行常量整段删除）：

```python
# AI 对外 JSON 请求体门 + JSON 响应 gzip：实现收敛到 utils/openapi_hooks.py
# （对外 API 独立进程 openapi_app.py 与本应用共用同一份，见该模块注释）。
from utils.openapi_hooks import register_openapi_hooks  # noqa: E402
register_openapi_hooks(app)
```

若 `gzip` 在 `app.py` 再无其他引用，删除顶部的 `import gzip`。

- [ ] **Step 5: 跑绿**：
  `cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_openapi_hooks.py tests/test_gzip.py tests/test_upload_limits_extended.py tests/test_proxy_upload_limits.py -q` → 全 PASS。
  顺手把 `tests/test_gzip.py:1` docstring 里的 `app.py::_gzip_json_response` 改为 `utils/openapi_hooks.py::_gzip_json_response`。

- [ ] **Step 6: Commit**：`git add server/utils/openapi_hooks.py server/app.py server/tests/test_openapi_hooks.py server/tests/test_gzip.py && git commit -m "refactor(openapi): AI 对外钩子（请求体门 + gzip）收敛到 utils/openapi_hooks.py"`

---

### Task 2: 路由分类单一事实源

**Files:**
- Create: `server/utils/openapi_split.py`
- Test: `server/tests/test_openapi_split.py`

**Interfaces:**
- Produces: `API_PREFIXES`（应用内路径，不带 `/api`）、`PROXY_PATH_PREFIXES`（带 `/api`，proxy 用）、`MAIN_ONLY_V1_PREFIXES`、常量 `OPENAPI` / `MAIN` / `UNCLASSIFIED`、`classify(path) -> str`。Task 5、6、7、11 依赖。

- [ ] **Step 1: 写失败测试** — 新建 `server/tests/test_openapi_split.py`：

```python
"""utils/openapi_split.py：对外 Open API 进程拆分的路由分类。"""
import os
import sys

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import openapi_split as osplit


def test_classify_matrix():
    assert osplit.classify('/v1/ai-batches') == osplit.OPENAPI
    assert osplit.classify('/v1/ai-batches/abc/events?afterSeq=3') == osplit.OPENAPI
    assert osplit.classify('/v1/ai-sessions/s1/cancel') == osplit.OPENAPI
    assert osplit.classify('/v1/ai-orchestrations/runs/r1/events') == osplit.OPENAPI
    assert osplit.classify('/v1/prompt-templates/t1') == osplit.OPENAPI
    assert osplit.classify('/v1/memories') == osplit.MAIN
    assert osplit.classify('/v1/ai-scan-tasks/t1/run-now') == osplit.MAIN
    assert osplit.classify('/v1/collections/devices/123') == osplit.MAIN
    assert osplit.classify('/v1/files/f1/download') == osplit.MAIN
    assert osplit.classify('/v1/ai-approvals') == osplit.MAIN
    assert osplit.classify('/v1/artifacts/a1') == osplit.MAIN
    assert osplit.classify('/ai/chat/sessions') == osplit.MAIN
    assert osplit.classify('/v1/brand-new-family') == osplit.UNCLASSIFIED


def test_prefix_match_is_on_path_segment_boundary():
    assert osplit.classify('/v1/ai-sessions-extra') == osplit.UNCLASSIFIED
    assert osplit.classify('/v1/collectionsx') == osplit.UNCLASSIFIED


def test_proxy_prefixes_carry_the_api_prefix():
    assert osplit.PROXY_PATH_PREFIXES == (
        '/api/v1/ai-batches', '/api/v1/ai-sessions',
        '/api/v1/ai-orchestrations', '/api/v1/prompt-templates')


def test_every_v1_rule_in_main_app_is_classified(app):
    """对账：主应用里 /v1 下的每条路由都必须已归类。新增 /v1 蓝图时这里会红。"""
    rules = sorted({r.rule for r in app.url_map.iter_rules()
                    if r.rule == '/v1' or r.rule.startswith('/v1/')})
    assert rules, '主应用应注册 /v1 蓝图'
    unclassified = [r for r in rules if osplit.classify(r) == osplit.UNCLASSIFIED]
    assert unclassified == [], (
        f'/v1 下出现未归类前缀 {unclassified}：请在 utils/openapi_split.py 明确它归独立'
        '进程（API_PREFIXES）还是主后端（MAIN_ONLY_V1_PREFIXES）')
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_openapi_split.py -q` → FAIL（模块不存在）。

- [ ] **Step 3: 新建 `server/utils/openapi_split.py`**：

```python
"""对外 Open API 进程拆分的路由分类——单一事实源。

proxy.py（按路径选上游）、openapi_app.py（注册哪些蓝图）、对账测试三处共用。
新增 /v1 蓝图时必须在这里归类，否则 tests/test_openapi_split.py 的「未归类前缀」
用例会红。

v1 归入独立进程的只有 AI 任务类接口（轮询型、纯 DB 读写）。刻意留在主后端的：
- /v1/memories        mem0/Chroma 是单写者，主进程已持有实例（utils/memory.py）
- /v1/ai-scan-tasks   run-now 在请求线程同步跑整轮扫描，完成回写依赖主进程 worker
- /v1/collections|branches|files（含行操作）
                      数据 API：写保护 import_lock 读的是主进程的进程内状态，
                      且有上传/导出类长请求
- /v1/ai-approvals|/v1/artifacts   内部界面用的 JWT 接口，不是对外接口
"""

API_PREFIXES = ('/v1/ai-batches', '/v1/ai-sessions',
                '/v1/ai-orchestrations', '/v1/prompt-templates')
PROXY_PATH_PREFIXES = tuple('/api' + p for p in API_PREFIXES)
MAIN_ONLY_V1_PREFIXES = ('/v1/memories', '/v1/ai-scan-tasks', '/v1/collections',
                         '/v1/branches', '/v1/files', '/v1/ai-approvals',
                         '/v1/artifacts')

OPENAPI = 'openapi'
MAIN = 'main'
UNCLASSIFIED = 'unclassified'


def _matches(path: str, prefix: str) -> bool:
    """前缀命中以路径段为界：/v1/ai-sessions 不命中 /v1/ai-sessions-extra。"""
    return path == prefix or path.startswith(prefix + '/')


def classify(path: str) -> str:
    """path 为应用内路径（不带 /api 前缀，可带 query）。"""
    p = path.split('?', 1)[0]
    if not _matches(p, '/v1') and not p.startswith('/v1/'):
        return MAIN
    if any(_matches(p, pre) for pre in API_PREFIXES):
        return OPENAPI
    if any(_matches(p, pre) for pre in MAIN_ONLY_V1_PREFIXES):
        return MAIN
    return UNCLASSIFIED
```

- [ ] **Step 4: 跑绿**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_openapi_split.py -q` → PASS。

- [ ] **Step 5: Commit**：`git add server/utils/openapi_split.py server/tests/test_openapi_split.py && git commit -m "feat(openapi): 进程拆分的路由分类单一事实源 + /v1 前缀对账测试"`

---

### Task 3: 跨进程 worker 唤醒（pg_notify）

**Files:**
- Modify: `server/utils/batch_engine.py:350-357`
- Test: `server/tests/test_pg_notifier.py`

**Interfaces:**
- Consumes: `db.get_db`（`batch_engine.py:43` 已导入）、`logger`（`:58`）。
- Produces: `batch_engine.use_pg_notifier() -> None`、`batch_engine.reset_notifier() -> None`、类 `batch_engine._PgNotifier`（只有 `notify()`）。Task 5 依赖。

- [ ] **Step 1: 写失败测试** — 新建 `server/tests/test_pg_notifier.py`：

```python
"""batch_engine._PgNotifier：对外 API 独立进程里的跨进程 worker 唤醒。

独立进程不运行 BatchWorker，但对外接口沿用的 get_worker().notify() 语义是
「让 worker 立刻看一眼库」。进程内 Event 跨不过进程，改为 pg_notify 走主后端
dispatcher 已有的 LISTEN 连接（频道 batch_claim_ready）。"""
import os
import select
import sys
from contextlib import contextmanager

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import batch_engine


@pytest.fixture(autouse=True)
def _isolate_worker_globals():
    saved_worker = batch_engine._WORKER
    batch_engine._WORKER = None
    batch_engine.reset_notifier()
    yield
    batch_engine._WORKER = saved_worker
    batch_engine.reset_notifier()


def test_without_injection_get_worker_still_builds_a_batch_worker():
    w = batch_engine.get_worker()
    assert w is batch_engine._WORKER
    assert type(w).__name__ == 'BatchWorker'


def test_injection_returns_a_notifier_and_never_builds_a_worker():
    batch_engine.use_pg_notifier()
    w = batch_engine.get_worker()
    assert isinstance(w, batch_engine._PgNotifier)
    assert batch_engine._WORKER is None, '注入后不得构建 BatchWorker'
    with pytest.raises(AttributeError):
        w.start()          # 只有 notify()：用到别的方法立刻暴露


def test_notify_issues_pg_notify_on_the_pooled_connection():
    seen = []

    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            seen.append(sql)

    class _Conn:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def cursor(self):
            return _Cur()

    @contextmanager
    def fake_get_db():
        yield _Conn()

    batch_engine.use_pg_notifier()
    orig = batch_engine.get_db
    batch_engine.get_db = fake_get_db
    try:
        batch_engine.get_worker().notify()
    finally:
        batch_engine.get_db = orig
    assert seen == ["SELECT pg_notify('batch_claim_ready', '')"]


def test_notify_failure_is_swallowed(monkeypatch):
    @contextmanager
    def boom():
        raise RuntimeError('db down')
        yield  # pragma: no cover

    monkeypatch.setattr(batch_engine, 'get_db', boom)
    batch_engine.use_pg_notifier()
    batch_engine.get_worker().notify()      # 唤醒是尽力而为，不抛


def test_real_pg_notify_reaches_a_listener(db_conn):
    """真链路：notify() 经真实池连接发出的 pg_notify，能唤醒 LISTEN 同一频道的连接。"""
    db_conn.autocommit = True
    cur = db_conn.cursor()
    cur.execute('LISTEN batch_claim_ready')
    try:
        batch_engine.use_pg_notifier()
        batch_engine.get_worker().notify()
        readable, _, _ = select.select([db_conn], [], [], 3.0)
        assert readable, '3s 内未收到通知'
        db_conn.poll()
        assert [n.channel for n in db_conn.notifies] == ['batch_claim_ready']
    finally:
        cur.execute('UNLISTEN batch_claim_ready')
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_pg_notifier.py -q` → FAIL（`AttributeError: module 'utils.batch_engine' has no attribute 'reset_notifier'`）。

- [ ] **Step 3: 改 `server/utils/batch_engine.py`** — 把 350–357 行（`_WORKER = None` 到 `get_worker` 结束）替换为：

```python
_WORKER = None
_PG_NOTIFIER = None    # 对外 API 独立进程注入，见 use_pg_notifier


class _PgNotifier:
    """openapi_app 进程里 get_worker() 的返回值。

    该进程不运行 BatchWorker（认领/推进都在主后端），但对外接口沿用的
    get_worker().notify() 语义是「让 worker 立刻看一眼库」。进程内 Event
    跨不过进程，改为 pg_notify 走主后端 dispatcher 的 LISTEN 连接——与
    status→pending 触发器同一频道（batch_claim_ready），dispatcher 收到即 tick。

    为什么必须有它：cancel / pause / delete?stop 这类命令只翻标志位、不改
    status，没有 DB 触发器；不补这一下，它们要等 dispatcher 的 10s 空转 tick。
    入队类操作（create/append/retry/continue/resume）本来就有触发器，多一次
    通知只是多一个空 tick，无害。

    只实现 notify()：对外接口若用到 worker 的别的方法会立刻 AttributeError，
    而不是静默地在一个没有 worker 的进程里操作内存状态。
    """

    __slots__ = ()

    def notify(self) -> None:
        try:
            with get_db() as conn:
                with conn.cursor() as cur:
                    cur.execute("SELECT pg_notify('batch_claim_ready', '')")
        except Exception as e:  # noqa: BLE001 —— 唤醒是尽力而为：失败只是退回 10s tick
            logger.warning('pg_notify batch_claim_ready failed: %s', e)


def use_pg_notifier() -> None:
    """仅由 openapi_app（对外 API 独立进程）在导入时调用一次。"""
    global _PG_NOTIFIER
    _PG_NOTIFIER = _PgNotifier()


def reset_notifier() -> None:
    """测试隔离用。"""
    global _PG_NOTIFIER
    _PG_NOTIFIER = None


def get_worker() -> 'BatchWorker | _PgNotifier':
    if _PG_NOTIFIER is not None:
        return _PG_NOTIFIER
    global _WORKER
    if _WORKER is None:
        _WORKER = BatchWorker()
    return _WORKER
```

- [ ] **Step 4: 跑绿**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_pg_notifier.py -q` → 5 PASS（最后一条走真实 `casemanage_test`）。

- [ ] **Step 5: 回归**：`ls tests | grep -i -E "batch_engine|batch_worker|batch_stall"` 列出的测试文件全部跑一遍 → 与改动前同样结果（未注入时行为不变）。

- [ ] **Step 6: Commit**：`git add server/utils/batch_engine.py server/tests/test_pg_notifier.py && git commit -m "feat(batch): 对外 API 独立进程的 worker 唤醒改为 pg_notify（只置标志位的命令不再等 10s tick）"`

---

### Task 4: PG 连接预算自检

**Files:**
- Create: `server/utils/conn_budget.py`
- Test: `server/tests/test_conn_budget.py`

**Interfaces:**
- Produces: 常量 `MAIN_POOL_MAXCONN=72` / `MCP_POOL_MAXCONN=5` / `BATCH_LISTEN_DIRECT=1` / `TRANSIENT_DIRECT=5`；`budget(max_connections, superuser_reserved, *, main_pool, mcp_pool, transient, listen) -> dict`；`exceeds(own_pool, available) -> bool`；`check_own_pool(own_pool, *, main_pool=None, db_config=None) -> dict`；异常 `ConnectionBudgetExceeded(RuntimeError)`。Task 5、6 依赖。

- [ ] **Step 1: 写失败测试** — 新建 `server/tests/test_conn_budget.py`：

```python
"""utils/conn_budget.py：对外 API 独立进程的 PG 连接预算自检。"""
import os
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

from utils import conn_budget


def _fake_connect(max_connections, reserved):
    class _Cur:
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

        def execute(self, sql, params=None):
            self._row = (max_connections, reserved)

        def fetchone(self):
            return self._row

    class _Conn:
        def cursor(self):
            return _Cur()

        def close(self):
            pass

    return lambda *a, **kw: _Conn()


def test_default_budget_under_default_pg():
    rep = conn_budget.budget(100, 3)
    assert rep['available'] == 14
    assert rep['others'] == {'main_pool': 72, 'mcp_pool': 5,
                             'batch_listen': 1, 'transient': 5}


def test_exceeds_is_strictly_greater():
    assert not conn_budget.exceeds(14, 14)
    assert conn_budget.exceeds(15, 14)


def test_available_goes_negative_when_main_pool_grows():
    assert conn_budget.budget(100, 3, main_pool=90)['available'] == -4


def test_check_own_pool_passes_at_default(monkeypatch):
    monkeypatch.setattr(conn_budget.psycopg2, 'connect', _fake_connect(100, 3))
    assert conn_budget.check_own_pool(14)['available'] == 14


def test_check_own_pool_raises_with_the_arithmetic(monkeypatch):
    monkeypatch.setattr(conn_budget.psycopg2, 'connect', _fake_connect(80, 3))
    with pytest.raises(conn_budget.ConnectionBudgetExceeded) as ei:
        conn_budget.check_own_pool(14)
    msg = str(ei.value)
    for needle in ('14 > -6', 'max_connections=80', 'OPENAPI_DB_POOL_MAXCONN',
                   'OPENAPI_SPLIT=0'):
        assert needle in msg, msg


def test_main_pool_override_comes_from_the_caller(monkeypatch):
    monkeypatch.setattr(conn_budget.psycopg2, 'connect', _fake_connect(100, 3))
    with pytest.raises(conn_budget.ConnectionBudgetExceeded):
        conn_budget.check_own_pool(14, main_pool=80)     # 100−3−(80+5+1+5)=6 < 14
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_conn_budget.py -q` → FAIL（模块不存在）。

- [ ] **Step 3: 新建 `server/utils/conn_budget.py`**：

```python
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
```

- [ ] **Step 4: 跑绿**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_conn_budget.py -q` → 6 PASS。

- [ ] **Step 5: Commit**：`git add server/utils/conn_budget.py server/tests/test_conn_budget.py && git commit -m "feat(openapi): PG 连接预算自检（独立进程池上限放不进剩余预算即退出）"`

---

### Task 5: 独立进程入口 openapi_app.py

**Files:**
- Create: `server/openapi_app.py`
- Test: `server/tests/test_openapi_app.py`

**Interfaces:**
- Consumes: Task 1 `register_openapi_hooks`；Task 2 `API_PREFIXES`；Task 3 `batch_engine.use_pg_notifier`；Task 4 `conn_budget.check_own_pool / MAIN_POOL_MAXCONN`。
- Produces: 模块级 `app`（Flask）、`ROLE = 'openapi'`、`ROLE_HEADER = 'X-Backend-Role'`、`THREADS`、`background_threads() -> list[str]`、路由 `GET /healthz`。Task 6、7、11 依赖。

- [ ] **Step 1: 写失败测试** — 新建 `server/tests/test_openapi_app.py`：

```python
"""openapi_app.py：对外 AI 接口独立进程入口。

核心断言是「构造保证」：导入它不启动任何线程、不导入 app.py、不碰 ai-chat.log；
路由与主应用的对应前缀逐一相同；只注册被拆分的前缀。"""
import json
import os
import subprocess
import sys

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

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
    stray = sorted(r for r in rules - {'/healthz'}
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
    import openapi_app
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
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_openapi_app.py -q` → FAIL（`ModuleNotFoundError: openapi_app`）。

- [ ] **Step 3: 新建 `server/openapi_app.py`**：

```python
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

app = Flask('openapi_app')
if CORS_ALLOWED_ORIGINS:
    CORS(app, origins=CORS_ALLOWED_ORIGINS)

for _bp in (open_api_batches_bp, open_api_ai_sessions_bp,
            open_api_orchestrations_bp, open_api_prompt_templates_bp):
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
```

- [ ] **Step 4: 跑绿**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_openapi_app.py -q` → 9 PASS。
  若 `test_import_starts_no_threads_and_never_imports_app` 报出多余线程：说明某个被导入的模块在导入时起了线程。**不要放宽断言**——查明是哪个模块、是否会被对外接口用到，回报后再处理。

- [ ] **Step 5: Commit**：`git add server/openapi_app.py server/tests/test_openapi_app.py && git commit -m "feat(openapi): 对外 AI 接口独立进程入口 openapi_app.py（不导入 app.py，后台任务由构造保证不跑）"`

---

### Task 6: 代理——路由、启动器、拒连回退

**Files:**
- Modify: `server/proxy.py:34`（导入）、`:71` 之后（配置）、`:188` 之前（辅助函数）、`:211-269`（`_proxy_to_backend`）、`:314-316`（响应头白名单）、`:615` 之后（`start_openapi_backend`）、`:650-660`（`wait_for_backend`）
- Test: `server/tests/test_proxy_openapi_split.py`

**Interfaces:**
- Consumes: Task 2 `PROXY_PATH_PREFIXES`；Task 5 的启动命令形态。
- Produces: `OPENAPI_PORT_DEFAULT` / `OPENAPI_THREADS_DEFAULT` / `OPENAPI_DB_POOL_MAXCONN_DEFAULT` / `OPENAPI_LOG`；`_openapi_split_enabled() -> bool`；`_env_int(name, default) -> int`；`_openapi_port() -> int`；`_openapi_url() -> str`；`_openapi_port_conflict() -> str | None`；`_is_openapi_path(path) -> bool`；`_upstream_base(path) -> str`；`_mark_openapi_down() -> None`；`_openapi_state`；`start_openapi_backend() -> subprocess.Popen`；`wait_for_backend(url, timeout=15, probe_path='/auth/login')`。Task 7 依赖。

- [ ] **Step 1: 写失败测试** — 新建 `server/tests/test_proxy_openapi_split.py`：

```python
"""proxy.py：对外 AI 接口独立进程的路由、启动器与拒连回退。"""
import inspect
import io
import os
import socket
import sys
import urllib.error

import pytest

sys.path.insert(0, os.path.join(os.path.dirname(__file__), '..'))

import proxy


@pytest.fixture(autouse=True)
def _reset_state(monkeypatch):
    monkeypatch.delenv('OPENAPI_SPLIT', raising=False)
    monkeypatch.setenv('OPENAPI_PORT', '3004')
    proxy._openapi_state.update(up=False, down_logged_at=0.0)
    yield
    proxy._openapi_state.update(up=False, down_logged_at=0.0)


# --- 开关与端口 -----------------------------------------------------------------

def test_split_is_off_by_default_and_env_turns_it_on(monkeypatch):
    assert proxy._openapi_split_enabled() is False
    monkeypatch.setenv('OPENAPI_SPLIT', '1')
    assert proxy._openapi_split_enabled() is True


def test_openapi_url_follows_env_port(monkeypatch):
    monkeypatch.setenv('OPENAPI_PORT', '3011')
    assert proxy._openapi_url() == 'http://127.0.0.1:3011'


def test_port_conflict_is_detected(monkeypatch):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')
    monkeypatch.setenv('OPENAPI_PORT', '3001')
    assert proxy._openapi_port_conflict() == 'BACKEND_URL'
    monkeypatch.setenv('OPENAPI_PORT', '3004')
    assert proxy._openapi_port_conflict() is None


# --- 路由 -----------------------------------------------------------------------

def test_is_openapi_path_only_matches_split_prefixes():
    for p in ('/api/v1/ai-batches', '/api/v1/ai-batches/abc/events?afterSeq=0',
              '/api/v1/ai-sessions/s1/cancel', '/api/v1/prompt-templates'):
        assert proxy._is_openapi_path(p), p
    for p in ('/api/v1/memories', '/api/v1/collections/devices', '/api/v1/ai-approvals',
              '/api/ai/chat/sessions', '/api/v1/ai-batches-extra'):
        assert not proxy._is_openapi_path(p), p


def test_upstream_base_routes_split_prefixes_only_while_up(monkeypatch):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')
    assert proxy._upstream_base('/api/v1/ai-batches') == 'http://127.0.0.1:3001'
    proxy._openapi_state['up'] = True
    assert proxy._upstream_base('/api/v1/ai-batches/x?pageSize=20') == 'http://127.0.0.1:3004'
    assert proxy._upstream_base('/api/v1/memories') == 'http://127.0.0.1:3001'
    assert proxy._upstream_base('/api/ai/chat/sessions') == 'http://127.0.0.1:3001'


# --- 启动器 ---------------------------------------------------------------------

def test_start_openapi_backend_passes_env_and_binds_loopback(monkeypatch, tmp_path):
    captured = {}

    class _Popen:
        def __init__(self, argv, **kw):
            captured['argv'] = argv
            captured['kw'] = kw

    monkeypatch.setattr(proxy.subprocess, 'Popen', _Popen)
    monkeypatch.setattr(proxy.opencode_launch, 'child_env', lambda: {'PATH': 'x'})
    monkeypatch.setattr(proxy, 'OPENAPI_LOG', str(tmp_path / 'proxy-openapi.log'))
    monkeypatch.setenv('OPENAPI_PORT', '3011')
    monkeypatch.setenv('OPENAPI_THREADS', '9')
    monkeypatch.delenv('DB_POOL_MAXCONN', raising=False)

    proxy.start_openapi_backend()

    cmd = ' '.join(captured['argv'])
    assert 'import openapi_app' in cmd and 'port=3011' in cmd
    assert 'threads=9' in cmd and 'host="127.0.0.1"' in cmd
    env = captured['kw']['env']
    assert env['DB_POOL_MAXCONN'] == '14'
    assert env['DB_POOL_MAIN_MAXCONN'] == '72'
    assert env['BACKEND_THREADS'] == '9'
    assert env['FLASK_DEBUG'] == '0'


def test_wait_for_backend_probe_path_is_parameterised(monkeypatch):
    seen = []

    def fake_urlopen(url, timeout=None):
        seen.append(url)
        raise urllib.error.HTTPError(url, 404, 'NF', {}, io.BytesIO(b''))

    monkeypatch.setattr(proxy.urllib.request, 'urlopen', fake_urlopen)
    assert proxy.wait_for_backend('http://127.0.0.1:3004', probe_path='/healthz') is True
    assert seen == ['http://127.0.0.1:3004/healthz']


# --- 拒连回退（真实 ProxyHandler 方法 + 假上游）-----------------------------------

def _handler(path):
    h = proxy.ProxyHandler.__new__(proxy.ProxyHandler)
    h.path, h.command, h.headers = path, 'GET', {}
    h.rfile, h.wfile = io.BytesIO(b''), io.BytesIO()
    h.sent = []
    h.send_response = lambda status, message=None: h.sent.append(status)
    h.send_header = lambda k, v: h.sent.append((k, v))
    h.end_headers = lambda: None
    return h


class _Resp:
    status = 200

    def __init__(self, body):
        self._b = body

    def read(self, n=-1):
        return self._b

    def getheaders(self):
        return [('Content-Type', 'application/json')]

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


def test_connect_refused_falls_back_to_main_and_flips_state(monkeypatch, capsys):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')
    proxy._openapi_state['up'] = True
    h = _handler('/api/v1/ai-batches/abc')
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        if ':3004' in req.full_url:
            raise urllib.error.URLError(ConnectionRefusedError(10061, 'refused'))
        return _Resp(b'{"role":"main"}')

    monkeypatch.setattr(proxy.urllib.request, 'urlopen', fake_urlopen)
    h._proxy_to_backend()
    assert seen == ['http://127.0.0.1:3004/v1/ai-batches/abc',
                    'http://127.0.0.1:3001/v1/ai-batches/abc']
    assert 200 in h.sent
    assert proxy._openapi_state['up'] is False
    assert '[ERROR]' in capsys.readouterr().out


def test_upstream_timeout_does_not_fall_back(monkeypatch):
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3001')
    proxy._openapi_state['up'] = True
    h = _handler('/api/v1/ai-batches/abc')
    seen = []

    def fake_urlopen(req, timeout=None):
        seen.append(req.full_url)
        raise urllib.error.URLError(socket.timeout('timed out'))

    monkeypatch.setattr(proxy.urllib.request, 'urlopen', fake_urlopen)
    h._proxy_to_backend()
    assert seen == ['http://127.0.0.1:3004/v1/ai-batches/abc']   # 只试一次
    assert 502 in h.sent
    assert proxy._openapi_state['up'] is True                     # 路由态不变


def test_role_header_passes_through_on_http_errors(monkeypatch):
    proxy._openapi_state['up'] = True
    h = _handler('/api/v1/ai-batches')
    body = io.BytesIO(b'{"error":"Missing API key"}')

    def fake_urlopen(req, timeout=None):
        raise urllib.error.HTTPError(
            req.full_url, 401, 'UNAUTHORIZED',
            {'Content-Type': 'application/json', 'X-Backend-Role': 'openapi'}, body)

    monkeypatch.setattr(proxy.urllib.request, 'urlopen', fake_urlopen)
    h._proxy_to_backend()
    assert 401 in h.sent
    assert ('X-Backend-Role', 'openapi') in h.sent


def test_source_invariants_that_other_tests_lock():
    src = inspect.getsource(proxy.ProxyHandler._proxy_to_backend)
    assert 'X-Visitor-Id' in src and '_upstream_timeout' in src
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_proxy_openapi_split.py -q` → FAIL（`AttributeError: module 'proxy' has no attribute '_openapi_state'`）。

- [ ] **Step 3: 导入与配置** — `server/proxy.py`：

在 `:34` 的 `from utils.upload_limits import body_limit_for_path` 下面加一行：

```python
from utils.openapi_split import PROXY_PATH_PREFIXES
```

在 `:71` 的 `BACKEND_LOG = ...` 下面加：

```python
# 对外 AI 接口独立进程（OPENAPI_SPLIT=1 才启用；默认关 = 现状不变）。
# 线程数须 < 池上限；池上限须放得进 PG 剩余连接预算（子进程启动时自检）。
OPENAPI_PORT_DEFAULT = 3004
OPENAPI_THREADS_DEFAULT = 12
OPENAPI_DB_POOL_MAXCONN_DEFAULT = 14
OPENAPI_LOG = os.path.join(os.path.dirname(__file__), 'proxy-openapi.log')
```

- [ ] **Step 4: 辅助函数** — 在 `:188` 的 `class ProxyHandler` 之前加：

```python
def _openapi_split_enabled() -> bool:
    """OPENAPI_SPLIT=1 时把对外 AI 接口路由到独立进程。默认关：不改现状；
    生产在 server/.env 显式打开（前置条件见 docs/ops/openapi-split-上线与回滚.md）。"""
    return os.environ.get('OPENAPI_SPLIT', '0').strip().lower() in ('1', 'true', 'on', 'yes')


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name, '') or default)
    except (TypeError, ValueError):
        return default


def _openapi_port() -> int:
    return _env_int('OPENAPI_PORT', OPENAPI_PORT_DEFAULT)


def _openapi_url() -> str:
    return f'http://127.0.0.1:{_openapi_port()}'


def _openapi_port_conflict() -> str | None:
    """OPENAPI_PORT 与其他角色端口撞车时返回角色名，否则 None。"""
    port = _openapi_port()
    for name, other in (('BACKEND_URL', _backend_port()),
                        ('FLASK_PORT', _env_int('FLASK_PORT', 3002)),
                        ('MCP_HEALTH_URL', urlparse(MCP_HEALTH_URL).port or 3003),
                        ('PROXY_PORT', PROXY_PORT),
                        ('SE_WS_PORT', SE_WS_PORT),
                        ('OPENCODE_BASE_URL', urlparse(OPENCODE_BASE_URL).port or 4096)):
        if port == other:
            return name
    return None


# 路由态：独立进程就绪后置 True；之后它拒连即置 False。ThreadingHTTPServer
# 每连接一线程，单个 bool 的读写不需要锁。
_openapi_state = {'up': False, 'down_logged_at': 0.0}


def _is_openapi_path(path: str) -> bool:
    p = path.split('?', 1)[0]
    return any(p == pre or p.startswith(pre + '/') for pre in PROXY_PATH_PREFIXES)


def _upstream_base(path: str) -> str:
    """一次请求的上游：拆分前缀且独立进程在位 → 独立进程；否则主后端。
    全文件唯一的上游选择点。"""
    if _openapi_state['up'] and _is_openapi_path(path):
        return _openapi_url()
    return BACKEND_URL


def _mark_openapi_down() -> None:
    """独立进程拒连：关掉路由并留一条 ERROR（60s 内不重复刷屏）。"""
    _openapi_state['up'] = False
    now = time.time()
    if now - _openapi_state['down_logged_at'] >= 60:
        _openapi_state['down_logged_at'] = now
        print(f'[ERROR] 对外 API 独立进程 {_openapi_url()} 拒连——/api/v1 的 AI 接口'
              f'改由主后端承载（隔离失效，服务不中断）；重启 proxy 可恢复。'
              f'日志：{OPENAPI_LOG}', flush=True)
```

- [ ] **Step 5: 改 `_proxy_to_backend`**（`:211-269`）。先 Read 该函数，再做两处替换：

(5a) 把 `url = BACKEND_URL + _safe_upstream_path(backend_path)` 一行改为：

```python
        upstream_path = _safe_upstream_path(backend_path)
```

(5b) 把从 `# Build upstream request, forward relevant headers` 这行注释开始、到函数末尾 `pass  # client disconnected` 的整段（含原有的 `req = urllib.request.Request(url, ...)` 与请求头 for 循环——它们引用的 `url` 已在 5a 删掉，必须一并替换），替换为：

```python
        # Build upstream request, forward relevant headers
        # Accept-Encoding 必须透传：后端对大 JSON（AI 会话消息列表）做 gzip，
        # 不透传浏览器就永远收不到压缩响应（utils/openapi_hooks.py::_gzip_json_response）。
        #
        # 上游选择：拆分前缀且独立进程在位时先送独立进程，并备一条回退主后端——
        # 它「拒连」= 进程已死、这次请求肯定没进应用，改送主后端是安全的。
        # 超时 / HTTP 5xx 不回退：请求可能已产生副作用，重放等于重复执行。
        # SSE 流永不整体读、逐段转发；非 SSE 按路径分档：/api/ai/chat/* 30s，其余 120s。
        timeout = _upstream_timeout(self.path, stream)
        base = _upstream_base(self.path)
        bases = [base] if base == BACKEND_URL else [base, BACKEND_URL]
        for i, b in enumerate(bases):
            req = urllib.request.Request(b + upstream_path, data=body, method=self.command)
            for header in ('Content-Type', 'Authorization', 'X-API-Key', 'X-Visitor-Id', 'Accept',
                           'Accept-Encoding'):
                value = self.headers.get(header)
                if value:
                    req.add_header(header, value)

            try:
                with urllib.request.urlopen(req, timeout=timeout) as resp:
                    if stream:
                        self._relay_stream(resp)
                    else:
                        self._relay_buffered(resp)
                return
            except urllib.error.HTTPError as e:
                resp_body = e.read()
                self.send_response(e.code)
                content_type = e.headers.get('Content-Type', 'application/json')
                self.send_header('Content-Type', content_type)
                # 独立进程的角色头在 4xx/5xx 上也要透出：无 key 的 401 是探针与
                # 排障判断「隔离是否生效」的依据。
                if e.headers.get('X-Backend-Role'):
                    self.send_header('X-Backend-Role', e.headers['X-Backend-Role'])
                self.send_header('Content-Length', len(resp_body))
                self.end_headers()
                self.wfile.write(resp_body)
                return
            except urllib.error.URLError as e:
                if i + 1 < len(bases) and isinstance(e.reason, ConnectionRefusedError):
                    _mark_openapi_down()
                    continue
                msg = f'{{"error":"Backend unavailable: {e.reason}"}}'.encode()
                self.send_response(502)
                self.send_header('Content-Type', 'application/json')
                self.send_header('Content-Length', len(msg))
                self.end_headers()
                self.wfile.write(msg)
                return
            except (BrokenPipeError, ConnectionResetError):
                return  # client disconnected
```

- [ ] **Step 6: `_relay_buffered` 响应头白名单**（`:314-316`）加一项：

```python
            if key.lower() in ('content-type', 'content-disposition',
                               'content-encoding', 'vary',
                               'x-total-count', 'cache-control', 'x-backend-role'):
```

- [ ] **Step 7: `wait_for_backend` 加 `probe_path` 形参**（`:650-660`）：

```python
def wait_for_backend(url, timeout=15, probe_path='/auth/login'):
    """Wait until the backend responds. probe_path 可换：独立进程只有 /v1 与 /healthz。"""
    start = time.time()
    while time.time() - start < timeout:
        try:
            urllib.request.urlopen(url + probe_path, timeout=2)
        except urllib.error.HTTPError:
            return True  # got a response (405 etc.), server is up
        except Exception:
            time.sleep(0.5)
    return False
```

- [ ] **Step 8: 新启动器** — 在 `start_backend` 函数结束之后（`:615` 后）加：

```python
def start_openapi_backend():
    """Start the isolated Open API backend (server/openapi_app.py) as a subprocess.

    刻意不复用 start_backend：那边命令行里的 BACKEND_THREADS_DEFAULT 与
    env['BACKEND_THREADS'] 被两个单测按源码字面钉着，而且两个进程的入口模块、
    绑定地址（只绑回环）、线程数、DB 池上限都不同。
    """
    server_dir = os.path.dirname(__file__)
    env = opencode_launch.child_env()
    env['FLASK_DEBUG'] = '0'
    threads = max(1, _env_int('OPENAPI_THREADS', OPENAPI_THREADS_DEFAULT))
    env['BACKEND_THREADS'] = str(threads)
    # 子进程做连接预算自检时需要知道「主后端池」有多大：它的 DB_POOL_MAXCONN 即将
    # 被覆写成自己的值，所以主后端的值另起一个名字传过去（72 = db.py 的默认）。
    env['DB_POOL_MAIN_MAXCONN'] = str(_env_int('DB_POOL_MAXCONN', 72))
    env['DB_POOL_MAXCONN'] = str(max(threads, _env_int(
        'OPENAPI_DB_POOL_MAXCONN', OPENAPI_DB_POOL_MAXCONN_DEFAULT)))
    # pathlib 形态写入（项目里 open(变量, 'w') 会被安全钩子拦）
    log = Path(OPENAPI_LOG).open('w', encoding='utf-8', errors='replace')
    return subprocess.Popen(
        [sys.executable, '-c',
         'import openapi_app; from waitress import serve; '
         f'serve(openapi_app.app, host="127.0.0.1", port={_openapi_port()}, threads={threads})'],
        cwd=server_dir,
        env=env,
        creationflags=_NO_WINDOW,
        stdout=log,
        stderr=subprocess.STDOUT,
    )
```

- [ ] **Step 9: 跑绿**：
  `cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_proxy_openapi_split.py tests/test_proxy.py tests/test_proxy_upload_limits.py tests/test_proxy_diagnostics.py -q` → 全 PASS（既有 proxy 测试一并回归）。

- [ ] **Step 10: Commit**：`git add server/proxy.py server/tests/test_proxy_openapi_split.py && git commit -m "feat(proxy): 对外 AI 接口按前缀路由到独立进程 + 拒连回退主后端 + 启动器 start_openapi_backend"`

---

### Task 7: 代理——启动编排、残留清理、指纹

**Files:**
- Modify: `server/proxy.py:932-936`、`:964` 之前、`:1090-1092`、`:1113-1114`、`:1180`、`:1234` 之后、`:1307` 之后
- Test: `server/tests/test_proxy_openapi_split.py`（追加）、`server/tests/test_perf_config_defaults.py`（追加）

**Interfaces:**
- Consumes: Task 6 的全部符号。
- Produces: 指纹角色 `'OPENAPI_URL'`；`main()` 在拆分启用时启动独立进程并把就绪态写入 `_openapi_state['up']`。

- [ ] **Step 1: 写失败测试** — 追加到 `server/tests/test_proxy_openapi_split.py` 末尾：

```python
# --- 指纹与残留清理 ---------------------------------------------------------------

def test_openapi_fingerprint_is_the_missing_api_key_401():
    assert proxy._FINGERPRINT_PROBE_PATHS['OPENAPI_URL'] == ('/v1/ai-batches',)
    ok, detail = proxy._fingerprint_ok(
        'OPENAPI_URL', 401, b'{"error":"Missing API key"}')
    assert ok, detail
    assert proxy._fingerprint_ok('OPENAPI_URL', 200, b'{}')[0] is False
    # 主后端的「未登录」401 不算独立进程的指纹
    assert proxy._fingerprint_ok(
        'OPENAPI_URL', 401, '{"error":"未登录"}'.encode())[0] is False


def _patch_world_isolated(monkeypatch, *, listeners, procs, probe_results=None):
    """自包含的最小 fake：隔离端口 + 假快照/监听者/树杀/探测。
    listeners 是 {port: [pid]}，会被 fake 树杀就地修改。返回 (probes, kills)。"""
    from types import SimpleNamespace
    monkeypatch.setattr(proxy, 'BACKEND_URL', 'http://127.0.0.1:3011')
    monkeypatch.setattr(proxy, 'MCP_HEALTH_URL', 'http://127.0.0.1:3013/health')
    monkeypatch.setattr(proxy, 'OPENCODE_BASE_URL', 'http://127.0.0.1:3016')
    monkeypatch.setattr(proxy, 'SE_WS_PORT', 1234)
    monkeypatch.setattr(proxy, 'PROXY_PORT', 8080)
    monkeypatch.setenv('PROXY_AUTOCLEAN', '1')
    monkeypatch.setattr(proxy, '_stale_check', SimpleNamespace(
        snapshot_processes=lambda: dict(procs),
        _cmdline_one=lambda pid: (procs.get(pid) or {}).get('cmd', '')))
    kills, probes = [], []
    plays = list(probe_results or [])

    def fake_kill(pid, snap):
        kills.append(pid)
        for pids in listeners.values():      # /T 树杀：被杀者与其直接子进程一起消失
            pids[:] = [p for p in pids
                       if p != pid and (procs.get(p) or {}).get('parent') != pid]
        return (True, '')

    monkeypatch.setattr(proxy, '_stack_stop', SimpleNamespace(_kill_tree=fake_kill))
    monkeypatch.setattr(proxy, '_probe_fingerprint',
                        lambda role, port: probes.append((role, port))
                        or (plays.pop(0) if plays else (False, '无剧本')))
    monkeypatch.setattr(proxy, 'serve_listener_pids',
                        lambda port: list(listeners.get(port, [])))
    return probes, kills


def _orphan_on_3004():
    return ({3004: [77]},
            {77: {'parent': 0, 'created': 1.0, 'cmd': 'python -c import openapi_app'}})


def test_prestart_cleanup_ignores_openapi_port_when_split_is_off(monkeypatch, capsys):
    listeners, procs = _orphan_on_3004()
    probes, kills = _patch_world_isolated(monkeypatch, listeners=listeners, procs=procs)
    proxy.prestart_cleanup()
    assert kills == [] and probes == []
    assert 'OPENAPI_URL' not in capsys.readouterr().out


def test_prestart_cleanup_kills_orphaned_openapi_process_when_split_is_on(monkeypatch, capsys):
    monkeypatch.setenv('OPENAPI_SPLIT', '1')
    listeners, procs = _orphan_on_3004()
    probes, kills = _patch_world_isolated(monkeypatch, listeners=listeners, procs=procs)
    proxy.prestart_cleanup()
    out = capsys.readouterr().out
    assert kills == [77]                        # 父已死：按孤儿清理，不过指纹
    assert probes == []
    assert '清理孤儿残留 pid=77 :3004（OPENAPI_URL' in out


def test_prestart_cleanup_probes_live_parent_openapi_listener(monkeypatch):
    monkeypatch.setenv('OPENAPI_SPLIT', '1')
    listeners = {3004: [77]}
    procs = {77: {'parent': 76, 'created': 2.0, 'cmd': 'x'},
             76: {'parent': 1, 'created': 1.0, 'cmd': '.venv main.py'}}
    probes, kills = _patch_world_isolated(
        monkeypatch, listeners=listeners, procs=procs,
        probe_results=[(True, '/v1/ai-batches 401 Missing API key 匹配')])
    proxy.prestart_cleanup()
    assert probes == [('OPENAPI_URL', 3004)]    # 父存活：先过行为指纹
    assert kills == [76]                         # 指纹吻合 → 链杀顶层包装
    assert listeners[3004] == []


def test_step_markers_are_unchanged():
    """[N/5] 被单测 / E2E / 提示文案 / 运行手册依赖：每个编号恰好出现一次。"""
    src = inspect.getsource(proxy.main)
    for n in range(1, 6):
        assert src.count(f'[{n}/5]') == 1, f'[{n}/5] 标记数量变了'
```

再追加到 `server/tests/test_perf_config_defaults.py` 末尾：

```python
def test_openapi_defaults_and_wiring(monkeypatch):
    import db
    import importlib
    from utils import conn_budget
    import proxy
    monkeypatch.delenv('DB_POOL_MAXCONN', raising=False)
    try:
        assert importlib.reload(db).POOL_MAXCONN == conn_budget.MAIN_POOL_MAXCONN == 72, (
            '主后端池默认值必须在 db.py / conn_budget.py / proxy 启动器三处一致')
    finally:
        monkeypatch.undo()
        importlib.reload(db)

    assert proxy.OPENAPI_THREADS_DEFAULT == 12
    assert proxy.OPENAPI_DB_POOL_MAXCONN_DEFAULT == 14, (
        '14 = 默认 PG(100) 下扣除预留与其他占用方后的可用量')
    assert proxy.OPENAPI_THREADS_DEFAULT < proxy.OPENAPI_DB_POOL_MAXCONN_DEFAULT
    monkeypatch.setenv('OPENAPI_SPLIT', '1')
    assert proxy._openapi_split_enabled() is True
    src = inspect.getsource(proxy.start_openapi_backend)
    assert 'OPENAPI_THREADS_DEFAULT' in src and 'openapi_app' in src
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_proxy_openapi_split.py tests/test_perf_config_defaults.py -q` → 新增用例 FAIL（无 `'OPENAPI_URL'` 角色；`step markers` 用例在 Task 6 后应已 PASS，作为守护保留）。

- [ ] **Step 3: 指纹** — `server/proxy.py`：

(3a) `_FINGERPRINT_PROBE_PATHS`（`:932-936`）加一个角色：

```python
_FINGERPRINT_PROBE_PATHS = {
    'MCP': ('/openapi.json', '/tools'),
    '智能写作(SE)': ('/',),
    'BACKEND_URL': ('/__fingerprint_probe__',),
    'OPENAPI_URL': ('/v1/ai-batches',),      # 无 key → 401 Missing API key
}
```

(3b) `_fingerprint_ok` 里 `if role == 'BACKEND_URL':` 分支之前加：

```python
    if role == 'OPENAPI_URL':
        if status != 401:
            return False, f'status={status}'
        try:
            err = (json.loads(body.decode('utf-8', 'replace')) or {}).get('error')
        except ValueError:
            return False, '401 响应不是 JSON'
        if err == 'Missing API key':
            return True, '401 Missing API key 匹配'
        return False, f'401 error={err!r}'
```

- [ ] **Step 4: `prestart_cleanup`** 四处改动：

(4a) `:1092`（`oc_port = ...`）之后加一行：

```python
    openapi_port = _openapi_port() if _openapi_split_enabled() else None
```

(4b) `:1113-1114` 的 `for name, port in (('BACKEND_URL', backend_port), ('MCP', mcp_port), ('智能写作(SE)', SE_WS_PORT)):` 拆成先组表再循环：

```python
    roles = [('BACKEND_URL', backend_port), ('MCP', mcp_port), ('智能写作(SE)', SE_WS_PORT)]
    if openapi_port is not None and openapi_port not in (
            PROXY_PORT, oc_port, backend_port, mcp_port, SE_WS_PORT):
        roles.append(('OPENAPI_URL', openapi_port))
    for name, port in roles:
```

(4c) `:1180` 的 OC 守卫元组加 `openapi_port`：

```python
    if oc_port not in (PROXY_PORT, backend_port, mcp_port, SE_WS_PORT, openapi_port):
```

(4d) docstring 规则②里的 `BACKEND_URL / MCP / SE 端口上` 改为 `BACKEND_URL / MCP / SE（拆分启用时含 OPENAPI_URL）端口上`。

- [ ] **Step 5: `main()`** — 在 `:1234`（主后端 "slow to respond" 分支结束）之后、`# Start MCP server` 注释之前插入：

```python
    # 对外 AI 接口独立进程（OPENAPI_SPLIT=1）：归在 [1/5] 名下，不新增步骤编号——
    # [N/5] 标记被单测 / E2E / 提示文案 / 运行手册同时依赖。失败不致命：/api/v1 的
    # AI 接口继续由主后端承载（隔离未生效，服务不中断），但必须喊出来。
    if _openapi_split_enabled():
        _conflict = _openapi_port_conflict()
        if _conflict:
            print(f'[ERROR] OPENAPI_PORT={_openapi_port()} 与 {_conflict} 的端口冲突：'
                  '请更换 OPENAPI_PORT，或设 OPENAPI_SPLIT=0 后重启。', flush=True)
            sys.exit(1)
        print(f'       OpenAPI backend (isolated) -> {_openapi_url()} ...', flush=True)
        openapi_proc = start_openapi_backend()
        procs.append(openapi_proc)
        if wait_for_backend(_openapi_url(), probe_path='/healthz'):
            _openapi_state['up'] = True
            print(f'       OpenAPI backend ready: {", ".join(PROXY_PATH_PREFIXES)}', flush=True)
        elif _report_dead_subprocess('OpenAPI backend', openapi_proc, OPENAPI_LOG):
            print('       [ERROR] 对外 API 独立进程启动失败——/api/v1 的 AI 接口'
                  '暂由主后端承载（隔离未生效，服务不中断）', flush=True)
        else:
            print(f'       [WARN] OpenAPI backend slow to respond; routed to main backend '
                  f'for now; see {OPENAPI_LOG}', flush=True)
```

在 `:1307` 的 `print(f'       API proxy:    /api/* -> {BACKEND_URL}', flush=True)` 之后加：

```python
    if _openapi_state['up']:
        print(f'       API proxy:    {", ".join(PROXY_PATH_PREFIXES)}/* -> '
              f'{_openapi_url()} (isolated)', flush=True)
```

- [ ] **Step 6: 跑绿**：
  `cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_proxy_openapi_split.py tests/test_perf_config_defaults.py tests/test_proxy_autoclean_fingerprint.py tests/test_proxy_plugin_gate.py tests/test_suggest_editor_rule_ai.py -q` → 全 PASS。

- [ ] **Step 7: Commit**：`git add server/proxy.py server/tests/test_proxy_openapi_split.py server/tests/test_perf_config_defaults.py && git commit -m "feat(proxy): 启用拆分时拉起对外 API 独立进程（[1/5] 名下）+ 残留清理角色 OPENAPI_URL + 行为指纹"`

---

### Task 8: 日志白名单与查看器选项

**Files:**
- Modify: `server/routes/ai_logs.py:44-58`、`src/api/adminLogs.ts:30-41`
- Test: `server/tests/test_ai_logs_routes.py:124-125`（改断言）

**Interfaces:**
- Produces: 白名单逻辑名 `proxy-openapi`（文件 `server/proxy-openapi.log`，由 Task 6 的 `OPENAPI_LOG` 写入）。

- [ ] **Step 1: 改测试** — `server/tests/test_ai_logs_routes.py:124-125` 的集合改为六项：

```python
    assert set(LOG_FILES) == {'chat', 'serve', 'proxy-backend',
                              'proxy-mcp', 'proxy-se', 'proxy-openapi'}
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_ai_logs_routes.py -q` → FAIL（白名单缺 `proxy-openapi`）。

- [ ] **Step 3: 改 `server/routes/ai_logs.py`** — `LOG_FILES` 与 `LOG_LABELS` 各加一行（都放在 `proxy-se` 之后）：

```python
    'proxy-openapi': os.path.join(_SERVER_DIR, 'proxy-openapi.log'),
```

```python
    'proxy-openapi': 'proxy-openapi.log',
```

- [ ] **Step 4: 改 `src/api/adminLogs.ts`** — 类型联合改为 `| 'chat' | 'serve' | 'proxy-backend' | 'proxy-mcp' | 'proxy-se' | 'proxy-openapi'`，`ADMIN_LOG_OPTIONS` 末尾加：

```typescript
  { value: 'proxy-openapi', label: 'proxy-openapi.log' },
```

- [ ] **Step 5: 跑绿**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_ai_logs_routes.py -q` → PASS；仓库根 `npx vue-tsc --noEmit` → 0 错误。

- [ ] **Step 6: 真浏览器验证** — `npm run build` 后按 CLAUDE.md「proxy.py Verification」起 proxy 栈，登录 → 运行日志查看器：拆分未启用时没有 `proxy-openapi.log` 页签（文件不存在）；启用后出现并能读到内容。

- [ ] **Step 7: Commit**：`git add server/routes/ai_logs.py src/api/adminLogs.ts server/tests/test_ai_logs_routes.py && git commit -m "feat(logs): 运行日志查看器白名单加入 proxy-openapi.log"`

---

### Task 9: 运维脚本认识新进程

**Files:**
- Modify: `server/scripts/stale_check.py:83`（之后加常量）、`:239`（`_classify`）、`:264`（之前加 `_split_findings`）、`:324-331`、`:363-364`、`:477`（之后调用）
- Modify: `server/scripts/stack_stop.py:55-56`、`:129-135`、`:168-169`、`:197-201`
- Modify: `start.sh:66`
- Modify: `scripts/prod-slow-diag/prod_slow_diag.ps1:44-45`、`:50-51`、`:119`
- Test: `server/tests/test_stale_check.py`（追加）

**Interfaces:**
- Consumes: Task 6 的 env 名与默认端口。
- Produces: `stale_check.OPENAPI_PORT`、`stale_check.OPENAPI_SPLIT`、进程类型 `对外API后端`、`stale_check._split_findings(listeners, split_enabled, openapi_port) -> list[dict]`。

- [ ] **Step 1: 写失败测试** — 追加到 `server/tests/test_stale_check.py` 末尾：

```python
def test_classify_openapi_backend_by_command_line():
    assert stale_check._classify(
        'python -c "import openapi_app; from waitress import serve; '
        'serve(openapi_app.app, host=\'127.0.0.1\', port=3004, threads=12)"'
    ) == '对外API后端'
    # 主后端的 waitress 命令行仍归「后端」——「多后端并存」只数这一类
    assert stale_check._classify(
        'python -c "import app; from waitress import serve"') == '后端'


def test_split_findings_flags_enabled_but_missing():
    out = stale_check._split_findings([], True, 3004)
    assert len(out) == 1 and '未在监听' in out[0]['title']
    assert 'proxy-openapi.log' in out[0]['suggest']


def test_split_findings_flags_leftover_when_disabled():
    out = stale_check._split_findings(
        [{'pid': 9, 'kind': '对外API后端'}], False, 3004)
    assert len(out) == 1 and '仍在监听' in out[0]['title']
    assert ' 9' in out[0]['suggest'] or '/PID 9' in out[0]['suggest']


def test_split_findings_quiet_when_consistent():
    assert stale_check._split_findings(
        [{'pid': 9, 'kind': '对外API后端'}], True, 3004) == []
    assert stale_check._split_findings([], False, 3004) == []
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_stale_check.py -q` → FAIL（无 `对外API后端` 分类、无 `_split_findings`）。

- [ ] **Step 3: 改 `server/scripts/stale_check.py`**：

(3a) `:83`（`SE_WS_PORT = ...`）之后加：

```python
OPENAPI_PORT = int(_env('OPENAPI_PORT', '3004') or 3004)
OPENAPI_SPLIT = _env('OPENAPI_SPLIT', '0').strip().lower() in ('1', 'true', 'on', 'yes')
```

(3b) `_classify` 在 `if 'waitress' in c or 'app.py' in c:` **之前**加：

```python
    if 'openapi_app' in c:
        return '对外API后端'
```

(3c) `def _kill_hint` 之前加：

```python
def _split_findings(listeners: list[dict], split_enabled: bool,
                    openapi_port: int) -> list[dict]:
    """对外 API 独立进程与 OPENAPI_SPLIT 开关的一致性（纯函数，可单测）。"""
    api = [it for it in listeners if it.get('kind') == '对外API后端']
    if split_enabled and not api:
        return [{'level': 'warn',
                 'title': f'OPENAPI_SPLIT=1 但对外 API 独立进程未在监听（:{openapi_port}）',
                 'detail': 'proxy 启动时它失败并被回退到了主后端——隔离未生效。',
                 'suggest': '看 server/proxy-openapi.log 尾部（常见原因：连接预算超限）。'}]
    if not split_enabled and api:
        return [{'level': 'warn',
                 'title': 'OPENAPI_SPLIT 未启用但对外 API 独立进程仍在监听',
                 'detail': '上一轮启用拆分的残留：空闲，但占着 PG 连接。',
                 'suggest': _kill_hint([it['pid'] for it in api])}]
    return []
```

(3d) `collect()` 的 `ports` 列表（`:324-331`）末尾加：

```python
        ('对外API(OPENAPI_PORT)', OPENAPI_PORT),
```

(3e) `collect()` 的端口兜底链（`:363-364`）在 `elif port in (backend_port, FLASK_PORT):` 之前加：

```python
            elif port == OPENAPI_PORT:
                kind = '对外API后端'
```

(3f) `collect()` 里多后端并存判定（`:467-477`）之后加：

```python
    findings.extend(_split_findings(listeners, OPENAPI_SPLIT, OPENAPI_PORT))
```

- [ ] **Step 4: 改 `server/scripts/stack_stop.py`**：

(4a) `_KIND_ORDER`（`:55-56`）改为：

```python
_KIND_ORDER = {'代理(proxy)': 0, '后端': 1, '对外API后端': 1, 'MCP': 2, '智能写作(SE)': 3,
               'OC serve': 4}
```

(4b) `collect()` 的 `wanted` 列表（`:129-135`）在 `('智能写作(SE)', sc.SE_WS_PORT),` 之后加：

```python
        ('对外API(OPENAPI_PORT)', sc.OPENAPI_PORT),
```

(4c) `collect()` 的端口兜底（`:168-169`）在 `elif port in (backend_port, sc.FLASK_PORT):` 之前加：

```python
                elif port == sc.OPENAPI_PORT:
                    kind = '对外API后端'
```

(4d) `verify()` 的 `ports` 列表（`:197-201`）在 `('智能写作(SE)', sc.SE_WS_PORT)]` 之前加：

```python
             ('对外API(OPENAPI_PORT)', sc.OPENAPI_PORT),
```

- [ ] **Step 5: 改 `start.sh` 与诊断脚本**：

`start.sh:66` 的 `for port in 3001 3003 1234; do` 上方加一行注释、端口表加 3004：

```bash
    # 3004 = 对外 API 独立进程（OPENAPI_SPLIT=1 时才有；清上一轮残留）
    for port in 3001 3003 1234 3004; do
```

`scripts/prod-slow-diag/prod_slow_diag.ps1`：

`:44-45` 改为：

```powershell
if ($pyCount -gt 7) {
    Write-Output "[!] python process count=${pyCount} (normal: proxy + backend + openapi backend (if OPENAPI_SPLIT=1) + mcp + batch-worker children; way more = leftovers from past restarts)"
}
```

`:50-51` 改为：

```powershell
Write-Output "== 3. TCP shape (:8080 proxy / :3001 backend / :3004 openapi backend) =="
$ports = 8080, 3001, 3004
```

`:119` 改为：

```powershell
foreach ($f in @('proxy-backend.log', 'proxy-openapi.log', 'ai-chat.log')) {
```

- [ ] **Step 6: 跑绿**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_stale_check.py -q` → 全 PASS。

- [ ] **Step 7: Commit**：`git add server/scripts/stale_check.py server/scripts/stack_stop.py start.sh scripts/prod-slow-diag/prod_slow_diag.ps1 server/tests/test_stale_check.py && git commit -m "feat(ops): stale_check / stack_stop / start.sh / prod-slow-diag 认识对外 API 独立进程"`

---

### Task 10: 索引覆盖诊断段

**Files:**
- Create: `scripts/prod-slow-diag/index_coverage.py`
- Modify: `scripts/prod-slow-diag/db_diag.py:68`（`conn.close()` 之前）、`scripts/prod-slow-diag/README.md`（判读表）
- Test: `server/tests/test_index_coverage.py`

**Interfaces:**
- Produces: `index_coverage.plan_summary(plan_lines) -> (indexes, seq_tables)`、`verdict(indexes, seq_tables, pages) -> (bool, str)`、`run(cur, out=print) -> list[str]`。

背景：spec §3 在开发库上确认 13 条热点 SQL 里 12 条已有索引路径（唯一例外 `api_keys.key_hash`，19 行 1 页，不是瓶颈）。开发库太小，绝对耗时不作数，所以把同一核查做成可在生产库运行的诊断段：关掉 seqscan 后看规划器能否给出索引路径，再对照表的堆页数。

- [ ] **Step 1: 写失败测试** — 新建 `server/tests/test_index_coverage.py`：

```python
"""scripts/prod-slow-diag/index_coverage.py：纯函数与主流程（假游标）。"""
import ast
import importlib.util
import os

_PATH = os.path.join(os.path.dirname(__file__), '..', '..', 'scripts',
                     'prod-slow-diag', 'index_coverage.py')


def _load():
    spec = importlib.util.spec_from_file_location('index_coverage', _PATH)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def test_plan_summary_extracts_indexes_and_seq_scans():
    ic = _load()
    lines = ['Limit',
             '  ->  Index Scan using idx_ai_chat_sessions_batch on ai_chat_sessions',
             '        Index Cond: (batch_id = 1)',
             '        ->  Seq Scan on action_expectations e']
    assert ic.plan_summary(lines) == (['idx_ai_chat_sessions_batch'],
                                      ['action_expectations'])


def test_verdict_only_alerts_on_big_tables_without_index_path():
    ic = _load()
    assert ic.verdict(['idx_x'], [], {}) == (False, '索引路径: idx_x')
    small = ic.verdict([], ['api_keys'], {'api_keys': 1})
    assert small[0] is False and 'api_keys(1 页)' in small[1]
    big = ic.verdict([], ['ai_batch_events'], {'ai_batch_events': 5000})
    assert big[0] is True and '[!]' in big[1]
    # 别的表走了索引、但有一张大表仍在顺扫：同样告警
    assert ic.verdict(['idx_x'], ['users'], {'users': 99999})[0] is True


class _FakeCur:
    """按关键字喂样本行与计划；记录全部 SQL。"""
    SAMPLES = [                                   # (关键字, 返回行)；先具体后宽泛
        ('api_key_id IS NOT NULL', ('u1', 'k1')),
        ('key_hash', ('kh',)),
        ('GROUP BY batch_id', ('bev1', 26)),
        ('ai_chat_batches', ('b1',)),
        ('ai_chat_sessions', ('s1',)),
    ]

    def __init__(self, plans_by_keyword):
        self.sqls, self._rows, self.plans = [], [], plans_by_keyword

    def execute(self, sql, params=None):
        self.sqls.append(sql)
        if sql.startswith(('SET ', 'RESET ')):
            self._rows = []
        elif sql.startswith('EXPLAIN'):
            self._rows = [('Seq Scan on phantom',)]
            for kw, plan in self.plans:
                if kw in sql:
                    self._rows = [(line,) for line in plan]
                    return
        elif 'pg_class' in sql:
            self._rows = [('api_keys', 1), ('ai_batch_events', 5000)]
        else:
            self._rows = [next(row for kw, row in self.SAMPLES if kw in sql)]

    def fetchone(self):
        return self._rows.pop(0) if self._rows else None

    def fetchall(self):
        rows, self._rows = self._rows, []
        return rows


def test_run_reports_only_big_tables_without_index_path():
    ic = _load()
    cur = _FakeCur([
        ('FROM api_keys', ['Seq Scan on api_keys k']),                 # 小表：不告警
        ('FROM ai_batch_events', ['Seq Scan on ai_batch_events']),     # 大表：告警
        ('FROM ai_chat_sessions',
         ['Index Scan using idx_ai_chat_sessions_batch on ai_chat_sessions']),
    ])
    lines = []
    alerts = ic.run(cur, out=lines.append)
    text = '\n'.join(lines)
    assert alerts == ['G event_cursor', 'M events_after_seq']
    assert '[!]' in text and 'api_keys(1 页)' in text
    set_at = cur.sqls.index('SET enable_seqscan = off')
    reset_at = cur.sqls.index('RESET enable_seqscan')
    explains = [s for s in cur.sqls[set_at:reset_at] if s.startswith('EXPLAIN')]
    assert len(explains) >= 10
    assert all(s.startswith('EXPLAIN (COSTS OFF) SELECT') for s in explains)


def test_every_execute_first_arg_is_a_literal():
    """项目安全钩子规则：execute 首参必须是字面量（隐式拼接的常量串也算）。"""
    with open(_PATH, encoding='utf-8') as f:
        tree = ast.parse(f.read())
    calls = [n for n in ast.walk(tree) if isinstance(n, ast.Call)
             and isinstance(n.func, ast.Attribute) and n.func.attr == 'execute']
    assert len(calls) >= 15
    for c in calls:
        assert isinstance(c.args[0], ast.Constant), ast.dump(c.args[0])
```

- [ ] **Step 2: 跑红**：`cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_index_coverage.py -q` → FAIL（文件不存在）。

- [ ] **Step 3: 新建 `scripts/prod-slow-diag/index_coverage.py`**：

```python
# -*- coding: utf-8 -*-
"""Open API 热点查询的索引覆盖核查（db_diag.py 调用）。

判据不是「计划里有没有 Seq Scan」——小表本就该顺扫——而是关掉 seqscan 后规划器
**能否给出索引路径**：给不出 = 谓词列上没有可用索引。再对照表的堆页数：小表
没索引不是问题，大表才是。

2026-12-16 设计核对（docs/superpowers/specs/2026-12-16-openapi-process-split-design.md §3）：
开发库上 13 条热点查询里 12 条已有索引路径，只有 api_keys.key_hash 没有（19 行、
1 页，不是瓶颈）。本脚本把同一核查搬到生产库——那才是数据量说话的地方。

用法:  cd <部署根>/server && python ../scripts/prod-slow-diag/db_diag.py
       （会自动带上这一段）
"""
import re

_SEQ_RE = re.compile(r'Seq Scan on (?:public\.)?(\w+)')
_IDX_RE = re.compile(r'(?:Index(?: Only)? Scan(?: Backward)?|Bitmap Index Scan) using (\w+)')

# 表堆页数超过它、且热点查询在它上面仍无索引路径时才标 [!]
BIG_TABLE_PAGES = 1000


def plan_summary(plan_lines):
    """纯函数：EXPLAIN 文本 → (用到的索引名, 仍为 Seq Scan 的表名)，均已去重排序。"""
    text = '\n'.join(plan_lines)
    return sorted(set(_IDX_RE.findall(text))), sorted(set(_SEQ_RE.findall(text)))


def verdict(indexes, seq_tables, pages):
    """纯函数：返回 (是否告警, 一行结论)。"""
    detail = '索引路径: ' + (', '.join(indexes) or '无')
    if seq_tables:
        detail += '; 顺扫: ' + ', '.join(
            f'{t}({pages.get(t, 0)} 页)' for t in seq_tables)
    missing = [t for t in seq_tables if pages.get(t, 0) > BIG_TABLE_PAGES]
    return bool(missing), detail + ('  [!] 大表无索引路径' if missing else '')


def _heap_pages(cur):
    cur.execute("SELECT c.relname, pg_relation_size(c.oid) / 8192 "
                "FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace "
                "WHERE n.nspname = 'public' AND c.relkind = 'r'")
    return {name: int(pages or 0) for name, pages in cur.fetchall()}


def _samples(cur):
    """取真实样本 id（空库/无样本时对应查询跳过）。"""
    cur.execute("SELECT id FROM ai_chat_batches ORDER BY created_at DESC LIMIT 1")
    batch = (cur.fetchone() or [None])[0]
    cur.execute("SELECT id FROM ai_chat_sessions WHERE batch_id IS NOT NULL "
                "ORDER BY created_at DESC LIMIT 1")
    session = (cur.fetchone() or [None])[0]
    cur.execute("SELECT batch_id, COALESCE(MAX(event_seq), 0) FROM ai_batch_events "
                "GROUP BY batch_id ORDER BY 2 DESC LIMIT 1")
    row = cur.fetchone()
    ev_batch, ev_seq = (row[0], max(0, int(row[1]) - 5)) if row else (None, 0)
    cur.execute("SELECT key_hash FROM api_keys ORDER BY last_used_at DESC NULLS LAST LIMIT 1")
    key_hash = (cur.fetchone() or [None])[0]
    cur.execute("SELECT user_id, api_key_id FROM ai_chat_batches "
                "WHERE api_key_id IS NOT NULL ORDER BY created_at DESC LIMIT 1")
    row = cur.fetchone()
    owner, key_id = (row[0], row[1]) if row else (None, None)
    return {'batch': batch, 'session': session, 'ev_batch': ev_batch, 'ev_seq': ev_seq,
            'key_hash': key_hash, 'owner': owner, 'key_id': key_id}


def _plans(cur, s):
    """逐条 EXPLAIN。每条的首参都是字面量（项目安全钩子规则：execute 不做字符串拼接）。"""
    out = {}

    def take():
        return [r[0] for r in cur.fetchall()]

    if s['key_hash'] is not None:
        cur.execute('EXPLAIN (COSTS OFF) SELECT k.id, k.name, k.is_active, k.owner_user_id, '
                    'u.username, u.role FROM api_keys k LEFT JOIN users u '
                    'ON u.id = k.owner_user_id WHERE k.key_hash = %s', (s['key_hash'],))
        out['A api_key_auth'] = take()
    if s['batch'] is not None:
        b = s['batch']
        cur.execute('EXPLAIN (COSTS OFF) SELECT id, status, batch_seq, batch_input_file, '
                    'workspace_path, opencode_session_id, error_message, last_message_preview, '
                    'model, (SELECT count(*) FROM action_expectations e '
                    'WHERE e.scope_id = ai_chat_sessions.id '
                    "AND e.last_status = 'failed') AS gate_failed "
                    'FROM ai_chat_sessions WHERE batch_id = %s AND deleted_at IS NULL '
                    'ORDER BY batch_seq', (b,))
        out['C sessions_with_gate'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT id, batch_seq, batch_input_file, status, '
                    'execution_generation, retry_count, error_message, gate_status, '
                    'gate_error, last_active_at FROM ai_chat_sessions '
                    'WHERE batch_id = %s AND deleted_at IS NULL ORDER BY batch_seq', (b,))
        out['D children_progress'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT max(execution_generation), max(last_active_at) '
                    'FROM ai_chat_sessions WHERE batch_id = %s', (b,))
        out['E progress_max'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT b.created_at, min(s.created_at) FILTER '
                    "(WHERE s.status IN ('running','completed','failed','cancelled','partial')) "
                    'FROM ai_chat_batches b LEFT JOIN ai_chat_sessions s ON s.batch_id = b.id '
                    'WHERE b.id = %s GROUP BY b.created_at', (b,))
        out['F progress_first_started'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT COALESCE(MAX(event_seq), 0) '
                    'FROM ai_batch_events WHERE batch_id = %s', (b,))
        out['G event_cursor'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT EXISTS(SELECT 1 FROM ai_chat_sessions '
                    "WHERE batch_id = %s AND status = 'paused')", (b,))
        out['H paused_exists'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT id FROM ai_chat_sessions '
                    'WHERE batch_id = %s AND deleted_at IS NULL', (b,))
        out['I usage_child_ids'] = take()
    if s['session'] is not None:
        cur.execute('EXPLAIN (COSTS OFF) SELECT meta FROM ai_chat_messages '
                    "WHERE session_id = %s AND role = 'assistant' AND meta IS NOT NULL",
                    (s['session'],))
        out['J session_usage'] = take()
    if s['owner'] is not None:
        cur.execute('EXPLAIN (COSTS OFF) SELECT *, '
                    '(SELECT count(*) FROM ai_chat_sessions s '
                    'WHERE s.batch_id = ai_chat_batches.id '
                    "AND s.status = 'cancelled') AS cancelled, "
                    '(SELECT count(*) FROM ai_chat_sessions s '
                    'WHERE s.batch_id = ai_chat_batches.id '
                    "AND s.status = 'paused') AS paused "
                    'FROM ai_chat_batches WHERE user_id = %s AND api_key_id = %s '
                    'ORDER BY created_at DESC LIMIT %s OFFSET %s',
                    (s['owner'], s['key_id'], 20, 0))
        out['K list_page'] = take()
        cur.execute('EXPLAIN (COSTS OFF) SELECT count(*) AS n FROM ai_chat_batches '
                    'WHERE user_id = %s AND api_key_id = %s', (s['owner'], s['key_id']))
        out['L list_count'] = take()
    if s['ev_batch'] is not None:
        cur.execute('EXPLAIN (COSTS OFF) SELECT event_seq, event_id, event_type, '
                    'aggregate_type, payload FROM ai_batch_events '
                    'WHERE batch_id = %s AND event_seq > %s ORDER BY event_seq LIMIT %s',
                    (s['ev_batch'], s['ev_seq'], 5))
        out['M events_after_seq'] = take()
    return out


def run(cur, out=print):
    """核查主流程。返回需要处理的条目名（空 = 没有「大表且无索引路径」）。"""
    pages = _heap_pages(cur)
    s = _samples(cur)
    cur.execute('SET enable_seqscan = off')
    try:
        plans = _plans(cur, s)
    finally:
        cur.execute('RESET enable_seqscan')
    alerts = []
    for name in sorted(plans):
        indexes, seq_tables = plan_summary(plans[name])
        bad, line = verdict(indexes, seq_tables, pages)
        out(f'  {name}: {line}')
        if bad:
            alerts.append(name)
    if not plans:
        out('  （库里没有批任务/事件/API 密钥样本，无可核查的查询）')
    out('  判读：只有带 [!] 的行需要处理（大表且无索引路径）；小表顺扫是正常的')
    return alerts
```

- [ ] **Step 4: 接入 `db_diag.py`** — 在 `:69` 的 `conn.close()` 之前插入：

```python
print('== Open API 热点查询索引覆盖（seqscan 关闭下的计划） ==')
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
try:
    import index_coverage  # noqa: E402
    index_coverage.run(cur)
except Exception as e:  # noqa: BLE001 —— 诊断段失败不拖垮前面已有的输出
    print(f'  [warn] 索引覆盖核查失败：{e}')
```

同时把 `db_diag.py:5` 的输出说明补上「、Open API 热点查询索引覆盖」。

`scripts/prod-slow-diag/README.md` 的判读表加一行：

```markdown
| 索引覆盖（db_diag.py 末段） | 任一条热点查询带 `[!]`（大表且无索引路径） | 外部查询热路径缺索引；小表顺扫是正常的，不用处理 |
```

- [ ] **Step 5: 跑绿 + 开发库实跑**：
  `cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest tests/test_index_coverage.py -q` → 4 PASS。
  `cd server && python ../scripts/prod-slow-diag/db_diag.py`（只读：`EXPLAIN` 不执行查询）→ 末段列出 A–M 各条的索引路径，与 spec §3 的结论一致（仅 A 无索引路径且为小表）。

- [ ] **Step 6: Commit**：`git add scripts/prod-slow-diag/index_coverage.py scripts/prod-slow-diag/db_diag.py scripts/prod-slow-diag/README.md server/tests/test_index_coverage.py && git commit -m "feat(diag): Open API 热点查询索引覆盖核查（关 seqscan 看索引路径 + 堆页数判读）"`

---

### Task 11: 真链路探针

**Files:**
- Create: `e2e/manual/openapi-split-probe/probe.py`、`e2e/manual/openapi-split-probe/README.md`

**Interfaces:**
- Consumes: Task 6、7 的 `proxy.ProxyHandler`、`proxy.start_openapi_backend`、`proxy._openapi_state`、`proxy.prestart_cleanup`。

- [ ] **Step 1: 新建 `e2e/manual/openapi-split-probe/probe.py`**：

```python
# -*- coding: utf-8 -*-
"""真链路探针：对外 AI 接口独立进程拆分（OPENAPI_SPLIT）。

真实 ProxyHandler / 真实 start_openapi_backend() / 真实 openapi_app 进程（waitress）/
真实 prestart_cleanup()；端口全部隔离。主后端用一个回显桩代替——探针不启动真的
主后端（那会连带拉起 OC watchdog 与全部调度器）。

  A. 启动与自证：/healthz 200、role=openapi、backgroundThreads 为空。
  B. 路由：拆分前缀 → 独立进程（401 + X-Backend-Role: openapi）；
     范围外的 /api/v1/* 与内部路径 → 主后端桩。
  C. 拒连回退：杀掉独立进程后，拆分前缀由主后端桩应答，代理打出 [ERROR]。
  D. 树杀：拉起独立进程的父进程被 /T 树杀后，独立进程随之消失。
  E. 残留清理：父已死的独立进程占着 OPENAPI_PORT 时，prestart_cleanup() 清掉它。

Run:  python e2e/manual/openapi-split-probe/probe.py          # 根目录即跑
需要 casemanage_test 库可达（独立进程的连接预算自检要连库，只读）。
注意：E 段跑的是真实 prestart_cleanup()，其第③步会顺手清掉本机既有的孤儿
multiprocessing 子进程——任何一次真 proxy 重启同样会清。
"""
import contextlib
import io
import json
import os
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

SERVER_DIR = os.path.normpath(os.path.join(
    os.path.dirname(os.path.abspath(__file__)), '..', '..', '..', 'server'))
DUMMY_CODE = (
    'import socket, time\n'
    's = socket.socket()\n'
    's.bind(("127.0.0.1", {port}))\n'
    's.listen(5)\n'
    'print("listening", flush=True)\n'
    'time.sleep(600)\n'
)
# 先起 dummy 再立刻退出：dummy 的父进程随之消失 → 成为「父已死的监听者」
SPAWNER_CODE = (
    'import subprocess, sys\n'
    'subprocess.Popen([sys.executable, "-I", "-c", {dummy!r}],\n'
    '                 stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,\n'
    '                 stderr=subprocess.DEVNULL)\n'
)


def _free_port() -> int:
    import socket
    s = socket.socket()
    s.bind(('127.0.0.1', 0))
    port = s.getsockname()[1]
    s.close()
    return port


def _listening(port: int) -> list[int]:
    from utils.opencode_global import serve_listener_pids
    return serve_listener_pids(port)


def _get(url: str, timeout: float = 5.0):
    """返回 (status, 小写头字典, body)；4xx/5xx 与拒连都不抛。"""
    try:
        with urllib.request.urlopen(url, timeout=timeout) as r:
            return r.status, {k.lower(): v for k, v in r.headers.items()}, r.read()
    except urllib.error.HTTPError as e:
        return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()
    except (urllib.error.URLError, OSError):
        return 0, {}, b''


def _wait(cond, timeout: float = 20.0, step: float = 0.3) -> bool:
    end = time.time() + timeout
    while time.time() < end:
        if cond():
            return True
        time.sleep(step)
    return cond()


def _kill_tree(pid: int) -> None:
    subprocess.run(['taskkill', '/F', '/T', '/PID', str(pid)],
                   capture_output=True, timeout=15)


class _StubMain(BaseHTTPRequestHandler):
    """主后端桩：任何路径回 200 + X-Backend-Role: main。"""

    def log_message(self, *args):
        pass

    def _reply(self):
        body = b'{"role":"main"}'
        self.send_response(200)
        self.send_header('Content-Type', 'application/json')
        self.send_header('X-Backend-Role', 'main')
        self.send_header('Content-Length', str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    do_GET = do_POST = do_PUT = do_DELETE = do_PATCH = _reply


def run() -> int:
    try:
        sys.stdout.reconfigure(encoding='utf-8', errors='replace')
    except Exception:  # noqa: BLE001
        pass
    tmp = tempfile.mkdtemp(prefix='openapi-split-probe-')
    port_api, port_proxy, port_stub = _free_port(), _free_port(), _free_port()
    # 子进程经 opencode_launch.child_env() 继承本进程环境：隔离端口 + 测试库
    os.environ.update({'OPENAPI_PORT': str(port_api), 'DB_NAME': 'casemanage_test'})
    sys.path.insert(0, SERVER_DIR)
    import proxy

    proxy.OPENAPI_LOG = os.path.join(tmp, 'proxy-openapi.log')
    proxy.BACKEND_URL = f'http://127.0.0.1:{port_stub}'
    results = []

    def check(name, ok, detail=''):
        results.append((name, bool(ok)))
        print(f"   [{'PASS' if ok else 'FAIL'}] {name}" + (f' —— {detail}' if detail else ''))

    print(f'== 对外 AI 接口独立进程真链路探针 ==')
    print(f'   独立进程 :{port_api}  代理 :{port_proxy}  主后端桩 :{port_stub}')

    stub = ThreadingHTTPServer(('127.0.0.1', port_stub), _StubMain)
    threading.Thread(target=stub.serve_forever, daemon=True).start()
    api_proc, px = None, None
    try:
        print('== A. 启动与自证 ==')
        api_proc = proxy.start_openapi_backend()
        api_url = f'http://127.0.0.1:{port_api}'
        ready = _wait(lambda: _get(api_url + '/healthz')[0] == 200, timeout=30)
        check('独立进程 /healthz 200', ready)
        _, _, body = _get(api_url + '/healthz')
        hz = json.loads(body) if body else {}
        check('role=openapi 且无后台线程',
              hz.get('role') == 'openapi' and hz.get('backgroundThreads') == [], str(hz))

        print('== B. 路由 ==')
        proxy._openapi_state['up'] = True
        px = ThreadingHTTPServer(('127.0.0.1', port_proxy), proxy.ProxyHandler)
        threading.Thread(target=px.serve_forever, daemon=True).start()
        base = f'http://127.0.0.1:{port_proxy}'

        def role_of(path):
            return _get(base + path)[1].get('x-backend-role')

        st, hdr, _ = _get(base + '/api/v1/ai-batches')
        check('/api/v1/ai-batches → 独立进程（401 + 角色头）',
              st == 401 and hdr.get('x-backend-role') == 'openapi', f'status={st}')
        check('/api/v1/ai-batches/x/events?afterSeq=0 → 独立进程',
              role_of('/api/v1/ai-batches/x/events?afterSeq=0') == 'openapi')
        check('/api/v1/prompt-templates → 独立进程',
              role_of('/api/v1/prompt-templates') == 'openapi')
        check('/api/v1/memories → 主后端（不拆）', role_of('/api/v1/memories') == 'main')
        check('/api/v1/collections/devices → 主后端（不拆）',
              role_of('/api/v1/collections/devices') == 'main')
        check('/api/v1/ai-approvals → 主后端（内部 JWT 接口）',
              role_of('/api/v1/ai-approvals') == 'main')
        check('/api/ai/chat/sessions → 主后端', role_of('/api/ai/chat/sessions') == 'main')

        print('== C. 拒连回退 ==')
        api_proc.kill()
        api_proc.wait(timeout=10)
        _wait(lambda: not _listening(port_api), timeout=10)
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            st, hdr, _ = _get(base + '/api/v1/ai-batches')
        check('独立进程死后拆分前缀由主后端应答',
              st == 200 and hdr.get('x-backend-role') == 'main', f'status={st}')
        check('代理打出 [ERROR] 并进入降级态',
              '[ERROR]' in buf.getvalue() and proxy._openapi_state['up'] is False)

        print('== D. 父进程树杀带走独立进程 ==')
        port_d = _free_port()
        log_d = os.path.join(tmp, 'proxy-openapi-treekill.log')
        parent_code = (
            'import sys, time; sys.path.insert(0, r"%s"); import proxy; '
            'proxy.OPENAPI_LOG = r"%s"; proxy.start_openapi_backend(); '
            'print("STARTED", flush=True); time.sleep(600)' % (SERVER_DIR, log_d))
        parent = subprocess.Popen(
            [sys.executable, '-c', parent_code], cwd=SERVER_DIR,
            env={**os.environ, 'OPENAPI_PORT': str(port_d)},
            stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL)
        ready_d = _wait(lambda: _get(f'http://127.0.0.1:{port_d}/healthz')[0] == 200,
                        timeout=30)
        _kill_tree(parent.pid)
        gone = _wait(lambda: not _listening(port_d), timeout=10)
        check('父进程 /T 树杀后独立进程端口释放', ready_d and gone)

        print('== E. 残留清理 ==')
        port_e = _free_port()
        subprocess.run(
            [sys.executable, '-I', '-c',
             SPAWNER_CODE.format(dummy=DUMMY_CODE.format(port=port_e))],
            cwd=tempfile.gettempdir(), stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL,
            check=True, timeout=30)
        _wait(lambda: _listening(port_e))
        env = {**os.environ, 'PROXY_AUTOCLEAN': '1', 'OPENAPI_SPLIT': '1',
               'OPENAPI_PORT': str(port_e), 'PROXY_PORT': str(_free_port()),
               'BACKEND_URL': f'http://127.0.0.1:{_free_port()}',
               'MCP_HEALTH_URL': f'http://127.0.0.1:{_free_port()}/health',
               'SE_WS_PORT': str(_free_port()),
               'OPENCODE_BASE_URL': f'http://127.0.0.1:{_free_port()}',
               'OPENCODE_RUNTIME_DIR': tmp}
        cleanup_code = (
            'import sys; sys.path.insert(0, r"%s"); '
            'sys.stdout.reconfigure(encoding="utf-8", errors="replace"); '
            'import proxy; proxy.prestart_cleanup()' % SERVER_DIR)
        r = subprocess.run([sys.executable, '-I', '-c', cleanup_code], env=env,
                           cwd=SERVER_DIR, capture_output=True, text=True,
                           encoding='utf-8', errors='replace', timeout=120)
        out = (r.stdout or '') + (r.stderr or '')
        check('父已死的独立进程被 prestart_cleanup 清理',
              f'清理孤儿残留' in out and f':{port_e}' in out
              and 'OPENAPI_URL' in out and not _listening(port_e))
    finally:
        for srv in (px, stub):
            if srv is not None:
                srv.shutdown()
                srv.server_close()
        if api_proc is not None and api_proc.poll() is None:
            api_proc.kill()

    failed = [n for n, ok in results if not ok]
    print(f'\n== 结果：{len(results) - len(failed)}/{len(results)} PASS'
          + (f'；失败：{failed}' if failed else ''))
    return 1 if failed else 0


if __name__ == '__main__':
    sys.exit(run())
```

- [ ] **Step 2: 跑探针**：仓库根 `python e2e/manual/openapi-split-probe/probe.py` → 末行 `14/14 PASS`，退出码 0。
  任何一项 FAIL 都先定位再改：A 段失败看 `proxy-openapi.log`（路径在探针输出的临时目录里）；C 段失败先确认 `_openapi_state['up']` 的翻转与 `[ERROR]` 打印。

- [ ] **Step 3: 新建 `e2e/manual/openapi-split-probe/README.md`**：

```markdown
# 对外 AI 接口独立进程：真链路探针

验证 `OPENAPI_SPLIT` 的五个环节（启动自证 / 路由 / 拒连回退 / 树杀 / 残留清理），
全部走真实进程与真实端口，仅主后端用回显桩代替。

    python e2e/manual/openapi-split-probe/probe.py

- 端口全部临时分配，不碰真实的 3001/3004/8080。
- 独立进程连 `casemanage_test`（只读：启动时的连接预算自检）。
- E 段会跑真实 `prestart_cleanup()`：其第③步会顺手清掉本机既有的孤儿
  multiprocessing 子进程（任何一次真 proxy 重启同样会清）。

设计与实施：`docs/superpowers/specs/2026-12-16-openapi-process-split-design.md`、
`docs/superpowers/plans/2026-12-16-openapi-process-split.md`。
```

- [ ] **Step 4: Commit**：`git add e2e/manual/openapi-split-probe && git commit -m "test(e2e): 对外 AI 接口独立进程真链路探针（路由/回退/树杀/残留清理）"`

---

### Task 12: 文档与上线手册

**Files:**
- Create: `docs/ops/openapi-split-上线与回滚.md`
- Modify: `server/.env.example:95`（之后加）、`docs/README.md:27`（之后加）、`CLAUDE.md:231`、`:312`、`:318`（之后加）、`:373`、`README.md:194`、`docs/user-guide/integration/ai-architecture.md:10`

- [ ] **Step 1: 新建 `docs/ops/openapi-split-上线与回滚.md`**：

````markdown
# 对外 AI 接口独立进程：上线与回滚

设计：`docs/superpowers/specs/2026-12-16-openapi-process-split-design.md`。

## 这是什么

`OPENAPI_SPLIT=1` 时，`server/proxy.py` 在主后端就绪后多拉起一个后端进程
（`server/openapi_app.py`，`:3004`，只绑回环），并把下面四个前缀路由到它：

- `/api/v1/ai-batches`
- `/api/v1/ai-sessions`
- `/api/v1/ai-orchestrations`
- `/api/v1/prompt-templates`

外部系统的调用地址、鉴权、请求与响应都不变。变的是：这些接口不再和内部页面、
SSE 长连接、后台 worker 共用一份线程池（64）和 DB 连接池（72）。
批任务的认领与执行仍在主后端。

## 上线前检查（生产库）

1. `SHOW max_connections;` —— 低于 100 时独立进程会因连接预算自检退出并回退主后端
   （默认池上限 14 = 100 − 预留 3 − 其他占用方 83）。要更大容量需上调它（需重启 PG）。
2. 跑 `scripts/prod-slow-diag/db_diag.py`，看「连接/事务形态」段的高峰连接数。
3. `netstat -ano | findstr :3004` 确认端口空闲。

## 启用

1. 部署代码，重启 proxy 栈。此时 `OPENAPI_SPLIT` 未设，行为与之前完全一致。
2. `server/.env` 加 `OPENAPI_SPLIT=1`，重启 proxy 栈。

可选配置（均有默认值）：`OPENAPI_PORT=3004`、`OPENAPI_THREADS=12`、
`OPENAPI_DB_POOL_MAXCONN=14`。线程数必须小于池上限。

## 验证

| 检查 | 期望 |
|---|---|
| proxy 启动输出 | `OpenAPI backend ready: /api/v1/ai-batches, ...` 与 `API proxy: /api/v1/ai-batches/... (isolated)` |
| `curl -i http://<host>:8080/api/v1/ai-batches` | `401` 且响应头含 `X-Backend-Role: openapi` |
| `curl http://127.0.0.1:3004/healthz` | `role=openapi`、`backgroundThreads` 为空数组 |
| `curl -i http://<host>:8080/api/v1/memories` | 响应头**没有** `X-Backend-Role`（留在主后端） |
| `python server/scripts/stale_check.py` | 无「对外 API 独立进程」相关告警，退出码不是 2 |
| 运行日志查看器 | 出现 `proxy-openapi.log` 页签 |

## 回滚

`server/.env` 里删掉 `OPENAPI_SPLIT` 或设为 `0`，重启 proxy 栈。
没有数据迁移，秒级。

## 排障

| 现象 | 原因 | 处理 |
|---|---|---|
| 启动输出 `[ERROR] 对外 API 独立进程启动失败`，`proxy-openapi.log` 含 `连接预算超限` | PG 连接预算放不下独立进程的池 | 按日志里的算式三选一：上调 `max_connections` / 下调 `OPENAPI_DB_POOL_MAXCONN` 与 `OPENAPI_THREADS` / 关闭拆分 |
| 启动输出 `OPENAPI_PORT=... 端口冲突` | 端口与其他角色撞车 | 换 `OPENAPI_PORT` |
| 运行中出现 `[ERROR] 对外 API 独立进程 ... 拒连` | 独立进程已退出，接口已回退主后端 | 看 `proxy-openapi.log` 尾部定位死因，重启 proxy 恢复隔离 |
| `curl -i` 没有角色头 | 隔离未生效（未启用 / 已回退） | 确认 `server/.env` 与启动输出 |
| `stale_check.py` 报「OPENAPI_SPLIT 未启用但独立进程仍在监听」 | 上一轮启用后的残留 | 按脚本给出的 taskkill 命令清理 |
````

- [ ] **Step 2: 改 `server/.env.example`** — 在 `:95` 的 `BACKEND_URL=http://127.0.0.1:3001` 之后加：

```
# 对外 AI 接口独立进程（2026-12-16）。=1 时 proxy 额外拉起 server/openapi_app.py，把
# /api/v1/{ai-batches,ai-sessions,ai-orchestrations,prompt-templates} 路由到它——与内部
# 页面、SSE 长连接、后台 worker 不再共用线程池和 DB 连接池。默认关。
# 前置条件是 PG 连接预算：独立进程启动时自检，超限即退出并回退主后端（日志在
# server/proxy-openapi.log）。上线/回滚见 docs/ops/openapi-split-上线与回滚.md。
OPENAPI_SPLIT=0
OPENAPI_PORT=3004
OPENAPI_THREADS=12
OPENAPI_DB_POOL_MAXCONN=14
```

- [ ] **Step 3: 改 `docs/README.md`** — `:27`（mcp 手册那条）之后加：

```markdown
- [`openapi-split-上线与回滚.md`](./ops/openapi-split-上线与回滚.md) — 对外 AI 接口独立进程（OPENAPI_SPLIT）的上线前置检查、验证、回滚与排障
```

- [ ] **Step 4: 改 `CLAUDE.md`** 四处：

(4a) `:231` 里 `default 40` 改为 `default 72`；同一行括号内的 `default 32 since 2026-10-09` 改为 `default 64 since 2026-11-02`。

(4b) `:312` 改为：

```markdown
1. `npm run build` (produces `dist/`), then `cd server && python proxy.py` (starts its own backend on `:3001` + serves `:8080`; with `OPENAPI_SPLIT=1` it also starts the isolated Open API backend on `:3004` — see `docs/ops/openapi-split-上线与回滚.md`).
```

(4c) `:318` 段落之后加一段：

```markdown
**Process split (opt-in, `OPENAPI_SPLIT=1`).** proxy.py starts a second backend (`server/openapi_app.py`, `:3004`, loopback only) that serves ONLY `/api/v1/{ai-batches,ai-sessions,ai-orchestrations,prompt-templates}`; everything else — including `/v1/memories`, the `/v1/collections|branches|files` data API and the internal `/v1/ai-approvals|artifacts` routes — stays on the main backend. The routing table lives in `server/utils/openapi_split.py`; `tests/test_openapi_split.py` fails on any `/v1` prefix that is not classified there. A change to a split Open API route must work on **both** entries, because the main backend still serves `/v1` as the fallback (`tests/test_openapi_app.py` locks route parity).
```

(4d) `:373` 括号内的 `default 32 since 2026-10-09 — kept below the DB pool's \`maxconn=40\`` 改为 `default 64 since 2026-11-02 — kept below the DB pool's \`maxconn=72\``。

- [ ] **Step 5: 改 `README.md:194`** — 行尾追加：

```markdown
；启用 `OPENAPI_SPLIT=1` 时对外 AI 接口另走独立进程（见 `docs/ops/openapi-split-上线与回滚.md`）。
```

- [ ] **Step 6: 改 `docs/user-guide/integration/ai-architecture.md:9-10`** — 在「不直连 OpenCode 或 MCP。」之后追加一句：

```markdown
生产可选：`OPENAPI_SPLIT=1` 时 proxy 另起一个只服务 `/v1/{ai-batches,ai-sessions,ai-orchestrations,prompt-templates}` 的后端进程（`:3004`，仅回环），与内部页面不共用线程池；外部系统的调用地址不变。
```

- [ ] **Step 7: Commit**：`git add docs/ops/openapi-split-上线与回滚.md server/.env.example docs/README.md CLAUDE.md README.md docs/user-guide/integration/ai-architecture.md && git commit -m "docs(ops): 对外 AI 接口独立进程上线/回滚手册 + 架构说明与 .env 示例"`

---

### Task 13: 全量回归与证据回填

**Files:**
- Modify: `docs/superpowers/specs/2026-12-16-openapi-process-split-design.md`（§6 追加实测结果）

- [ ] **Step 1: 停栈后跑全量后端单测**：按既有纪律先停 dev 栈与 OC serve，再
  `cd server && PYTEST_DISABLE_PLUGIN_AUTOLOAD=1 python -m pytest -q` → 0 failed（改动前先在同一环境记下基线数字，对比用）。

- [ ] **Step 2: 前端**：仓库根 `npx vitest run` → 全绿；`npm run build` → vue-tsc 0 错误。

- [ ] **Step 3: 真链路探针**：`python e2e/manual/openapi-split-probe/probe.py` → 全 PASS。

- [ ] **Step 4: proxy 栈人工验证**（CLAUDE.md「proxy.py Verification」）：
  `server/.env` 临时加 `OPENAPI_SPLIT=1` → `cd server && python proxy.py` → 按上线手册「验证」表逐项核对 → 用一把真实 API Key 经 `:8080` 调 `GET /api/v1/ai-batches`（200 + 角色头）与 `GET /api/v1/memories`（无角色头）→ 移除临时配置。
  在完成说明里明确写出「经 proxy.py 验证」。
  若此时 `feat/openapi-query-cache` 已合入 main，再加一项：经 `:8080` 发一个对外写请求（如创建空批），3s 内再读列表，拿到的是新值——证明缓存失效在独立进程内生效。

- [ ] **Step 5: 安全扫描**：`mcp__plugin_mimosa_mimosa__security_scan`（normal）→ 与基线对比零新增（新代码里写文件用 `Path(...).open('w')`、`execute` 首参全字面量，应不触发）。

- [ ] **Step 6: 证据回填** — 在 spec §6 表格之后追加「实测结果」小节：全量 pytest 数字、vitest 数字、探针 `N/N PASS`、`db_diag.py` 末段输出（A–M 各条的索引路径）、proxy 栈验证的 curl 结果摘要。把 spec 状态行改为「已实施，待合 main」。

- [ ] **Step 7: Commit**：`git add docs/superpowers/specs/2026-12-16-openapi-process-split-design.md && git commit -m "docs(openapi-split): 回填实测证据"`，随后按分支流程合入 main。

---

## Self-Review

**Spec coverage**

| spec 章节 | 对应任务 |
|---|---|
| §5.1 拆分范围 + 单一事实源 + 对账测试 | Task 2、Task 5（route parity / 只注册拆分前缀） |
| §5.2 独立进程入口（不导入 app.py、只绑回环、不挂 ai-chat.log） | Task 5 |
| §5.3 共用钩子抽取 | Task 1 |
| §5.4 跨进程唤醒 `_PgNotifier` | Task 3 |
| §5.5 路由、拒连回退、启动失败不致命、角色头（含 4xx 透传）、超时分档不变 | Task 6、Task 7 |
| §5.6 连接与线程预算 + 启动自检 | Task 4、Task 5、Task 6（默认值三处一致测试在 Task 7） |
| §5.7 启动编排、端口冲突、残留清理、指纹、树杀 | Task 7、Task 11（D/E 段） |
| §5.8 healthz、日志白名单、stale_check、stack_stop、start.sh、诊断脚本、索引覆盖诊断 | Task 5、8、9、10 |
| §6 测试与证据 | Task 1–11 的测试 + Task 11 探针 + Task 13 |
| §7 上线与回滚 | Task 12 手册 + Task 13 Step 4 |

**Placeholder scan**：Task 1 Step 3 的两个函数体是"从 `app.py:156-222` 逐字剪切"的明确指令（给了起止行与要删的装饰器行），不是待补内容；其余代码步骤均给出完整代码。

**Type consistency**：`_openapi_state`（dict，键 `up` / `down_logged_at`）在 Task 6、7、11 用法一致；`check_own_pool(own_pool, *, main_pool=None, db_config=None)` 在 Task 4 定义、Task 5 调用一致；`wait_for_backend(url, timeout=15, probe_path='/auth/login')` 在 Task 6 定义、Task 7 调用一致；`_split_findings(listeners, split_enabled, openapi_port)` 在 Task 9 定义与测试一致。

---

## 实施偏差记录（2026-12-16 实施时）

1. **Task 6 代理转发形态**：`urllib.request.Request(<变量拼的 URL>)` 被 Mimosa SSRF 钩子拦截（仓库里 proxy 的 SSRF 属已登记 by-design 基线，但钩子会拦新增文本）。落地为：
   - `_proxy_to_backend` 顶部派发 `if _upstream_base(self.path) != BACKEND_URL: return self._proxy_to_openapi(stream)`（主后端原有请求代码一字未动）；
   - `_proxy_to_openapi` 用 `http.client.HTTPConnection('127.0.0.1', _openapi_port())` 直连字面回环主机，发请求前经 `_openapi_target_allowed` 做环回边界校验（与 `opencode_client.push_target_allowed` 同口径）；
   - 拒连回退经 `_body_override` + `_read_backend_request_body` 复用已读 body 重走主后端原路径（不二次读 `rfile`）；
   - `wait_for_backend(probe_path=)` 改为独立函数 `wait_for_openapi_backend()`（GET `/healthz`，同为 `http.client` 形态）。
2. **新测试模块级 `from app import app`**（test_openapi_hooks / test_openapi_split / test_openapi_app）：规避 conftest 既有的子集顺序脆弱点——若 `app.py` 首次导入发生在 `app` 夹具的 patch 窗口内，其他路由模块会永久绑上假 `get_db`（用两个未改动的既有文件可复现：`pytest tests/test_open_api_prompt_templates.py tests/test_gzip.py` → test_gzip 3 挂）。此为既有问题，本分支不改 conftest（全局影响面不可控），只保证新文件不触发。
3. **Task 5**：`Flask('openapi_app', static_folder=None)`（Flask 默认会给应用挂 `/static/<path>` 路由，破坏「只注册拆分前缀」断言）；`test_healthz_*` 不在 pytest 进程断言 `backgroundThreads == []`（由子进程导入用例与探针 A 段负责）；接线用例用 `importlib.reload(openapi_app)` 重新触发导入期注入。
4. **Task 10**：`plan_summary` 的索引正则要兼容 `Bitmap Index Scan on <idx>`（PG 的 Bitmap 形态用 `on` 而非 `using`，否则 J/M 两行误报「索引路径: 无」）。
5. **Task 11 探针**：`_get` 用 `http.client` 直连字面回环主机（同第 1 条原因）。
6. Task 8 的真浏览器验证并入 Task 13 的 proxy 栈人工验证执行。

# 对外 AI 接口独立进程拆分与索引核对设计

- 日期：2026-12-16
- 分支：`feat/openapi-process-split`（待开）
- 范围：生产入口 `server/proxy.py` 把对外 AI 任务类接口路由到一个独立的后端进程
  （独享 waitress 线程池与 DB 连接池）；顺带核对外部查询热路径的索引覆盖。
- 状态：已实施并通过验证（2026-12-16，分支 `feat/openapi-process-split`），待合 main；§8 按推荐项执行
- 来源：2026-12-15「AI 任务多、外部轮询任务查询接口导致超时/503」的第 3 档。
  第 1 档（查询降载：鉴权热行、N+1、缓存、ETag）与第 2 档（限流、客户端退避、
  回调优先）不在本稿；第 3 档解决的是另一件事——**外部流量与内部页面、SSE 长连接、
  后台 worker 共用一份线程池和连接池**。

## 1. 问题

单个后端进程（waitress 64 线程、DB 池 72）同时承载四类负载：

| 负载 | 特征 |
|---|---|
| 内部页面 REST | 短请求，对延迟敏感 |
| SSE 长连接 | 每条整段占一个线程，上限 48（`utils/sse_guard.py`） |
| 后台 worker / 调度器 | 批任务认领、子会话推进、各类定时任务，借同一个 DB 池 |
| 对外 Open API | 外部系统高频轮询，单次代价比表面大（一个 200 子任务的批，查一次详情约 211 条 SQL） |

外部轮询一上来就占住线程和连接，其余三类一起排队；排在队列里的请求最终表现为
代理 120s 超时后的 502，或客户端自己先超时。第 1 档把单次代价降下来，但"共用"
这件事只有隔离能解决：只要还在同一个进程里，任何一处流量突增都会传导到其他处。

索引核对（原第 3 档第 9 项）的动机是上一轮口头判断「`ai_batch_events(batch_id)`、
`action_expectations(scope_id)` 在迁移里没看到索引」。实测结论相反，见 §3。

## 2. 现状约束（2026-12-16 实测）

| 事实 | 出处 | 对设计的含义 |
|---|---|---|
| `proxy.py` 只有一个上游：`BACKEND_URL` 同时决定启动端口和路由，全文件无按路径选上游 | `proxy.py:57`、`:115-118`、`:216` | 需要新增"按路径选上游"这一个决策点 |
| 启动步骤标记 `[N/5]` 被单测、E2E、提示文案、运行手册同时依赖 | `tests/test_suggest_editor_rule_ai.py:95`、`e2e/suggest-editor-rules.spec.ts:474,502` | 新进程不能新增步骤编号 |
| `start_backend` 的命令行与 env 透传被两个单测按**源码字面**钉住 | `tests/test_proxy.py:152-155`、`tests/test_perf_config_defaults.py:33-39` | 新启动器必须是独立函数，不能从 `start_backend` 抽公共helper |
| PG `max_connections=100`、`superuser_reserved_connections=3`（开发库 PG 18.2；**生产待核**） | `SHOW max_connections` | 连接预算是拆分的硬约束 |
| 最坏连接占用：主后端池 72、MCP 池 5、批 worker LISTEN 直连 1、导入池 3、字段索引调度器直连 1 | `db.py:25`、`mcp-server/db.py:11-12`、`batch_engine.py:1321`、`import_engine.py:739`、`field_index_scheduler.py:26,49` | 可用余量 = 100 − 3 − 82 = 15 |
| `import app` 的副作用：43 段启动迁移、保留期清理、插件落盘、一个租约 90s 不续期的定时调度器、12 个后台启动器 | `app.py:226-948`、`:270-275`、`:371-419`、`:993-1045` | 第二个进程**不能**原样 `import app`：除 4 个外其余启动器的租约都不续期，第二个进程会在 90s 后接管并双跑 |
| `get_worker().notify()` 只是进程内 `threading.Event` | `batch_engine.py:1281-1282` | 跨进程唤醒必须另找通路 |
| 入队类操作已有跨进程唤醒：DB 触发器在 `status→pending` 时 `pg_notify('batch_claim_ready')`，dispatcher 的专用 LISTEN 连接收到即 tick | `migrations/2026_09_26_batch_notify_trigger.py:23-36`、`batch_engine.py:1303-1333` | 创建/追加/重试/续跑/恢复不需要新增机制 |
| 只翻标志位的命令（取消、暂停、带 stop 的删除、通用命令）没有触发器，靠 `notify()` 立刻生效；dispatcher 空闲 tick 是 10s | `open_api_batches.py:565,1143,1208,1291`、`batch_engine.py:1408` | 不处理的话这些命令从"立刻"退化到"最多 10s" |
| `/v1` 下共 10 个蓝图，其中 `/v1/ai-approvals`、`/v1/artifacts` 是内部界面用的 JWT 接口 | `routes/ai_approvals.py:14`、`routes/artifacts.py:12` | 不能按 `/v1` 前缀一刀切 |
| 数据 API 的写保护读进程内集合 `import_lock._active/_system`，只有主进程会填 | `routes/open_api.py:374-377`、`utils/import_lock.py:25-27` | 数据 API 不能拆 |
| mem0/Chroma 自述单写者，主进程已持有实例 | `utils/memory.py:3` | `/v1/memories` 不能拆 |
| 两个进程给同一个 `ai-chat.log` 各挂一个滚动 handler：Windows 下轮转会被另一个进程的句柄卡住 | `utils/logging_setup.py:52-61` | 第二个进程不能挂这个文件 |

## 3. 索引核对结论：无需新增索引

方法：对 13 条热点 SQL 逐条 `EXPLAIN (ANALYZE, BUFFERS)`，并用
`SET enable_seqscan = off` 看规划器在禁用顺扫时能否给出索引路径——后者才是"谓词
列上有没有可用索引"的判据（小表默认选顺扫是正常的）。

| # | 查询 | 调用点 | 可用索引路径 | 结论 |
|---|---|---|---|---|
| A | API 密钥鉴权 `WHERE k.key_hash = %s` | `auth.py:188` | **无**（`api_keys.key_hash` 没有索引，禁顺扫后仍是 Seq Scan） | 不加：19 行、1 页、0.12ms；行数到千级再议 |
| B | 批次行 + 3 个相关子查询 | `batch_repo.py:454` | 同 K | 已覆盖 |
| C | 子会话列表 + 2 个门禁子查询 | `batch_repo.py:473` | `idx_ai_chat_sessions_batch` + `idx_action_expectation_mode (scope_id, mode)` | 已覆盖 |
| D / E / F / I | 子会话聚合（children、max、first_started、usage 取 id） | `batch_repo.py:1908`、`:1859-1869`、`:1438` | `idx_ai_chat_sessions_batch (batch_id, batch_seq)` | 已覆盖 |
| G | 事件游标 `MAX(event_seq)` | `batch_repo.py:1877` | `ai_batch_events_pkey (batch_id, event_seq)` 的 Index Only Scan Backward，2 个缓冲页 | 已覆盖 |
| H | `EXISTS(... status='paused')` | `batch_repo.py:1880` | `idx_ai_chat_sessions_admin_list` 或 batch 索引 | 已覆盖 |
| J | 会话用量（逐子任务） | `batch_repo.py:1411` | `idx_ai_chat_messages_session_seq` 位图扫描 | 已覆盖；成本来自 N+1（第 1 档），索引无能为力 |
| K / L | 列表页与计数 | `batch_repo.py:437-445` | `idx_ai_chat_batches_api_key (api_key_id, created_at DESC)`、`uniq_budget_scope` | 已覆盖 |
| M | 事件增量读 `afterSeq` | `batch_events.py:87` | 窄页走主键范围扫描；大页走 `idx_batch_events_created` | 已覆盖 |

**更正**：上一轮说「`ai_batch_events(batch_id)` 在迁移里没看到索引声明」是只 grep 了
迁移文件、没看库里的实际约束——主键 `(batch_id, event_seq)` 本身就覆盖了。

证据的局限：开发库极小（`ai_chat_messages` 2356 行、`ai_batch_events` 66 行、
`action_expectations` 2107 行），绝对耗时不代表生产。所以结论只取"索引路径是否存在"
这一项；生产库的实测由 §6 的诊断脚本补上。

## 4. 方案比较

| 方案 | 做法 | 评价 |
|---|---|---|
| **A. 独立入口进程（采用）** | 新入口模块只注册被拆分的蓝图，不导入 `app.py`；`proxy.py` 按路径前缀路由 | 后台任务"不跑"由构造保证；不动 `app.py` 的启动序列；进程启动快（不跑迁移） |
| B. 同一 `app.py` + 角色开关 | 第二个进程照常 `import app`，逐处加开关跳过维护逻辑 | 43 段迁移与维护逻辑交错，跳过要么大改 `app.py`、要么漏；不跳则第二个进程对运行中的主库再跑一遍 DDL（`ADD COLUMN IF NOT EXISTS` 仍会短暂拿 ACCESS EXCLUSIVE 锁） |
| C. 进程内准入上限 | 单进程内给对外接口加并发闸，超限快速 503 | 不解决 GIL、连接池、内存的共用；上限要从 SSE（48）和 REST 预留里挤；waitress 的排队发生在 Flask 之前，应用层计数器拦不住 |
| D. 代理层并发限制 | 在 `proxy.py` 对 `/api/v1` 加在途请求数闸 | 可作为后续的边缘保护，与 A 不冲突；单独做仍是 C 的隔离效果 |

## 5. 设计

### 5.1 拆分范围

路由分类的单一事实源是 `server/utils/openapi_split.py`；对账测试锁定"`/v1` 下没有
未归类的前缀"。

| 前缀（对外带 `/api`） | 去向 | 理由 |
|---|---|---|
| `/v1/ai-batches` | 独立进程 | 问题主体；全是 DB 读写，无进程内状态 |
| `/v1/ai-sessions` | 独立进程 | 建会话 = 插入一行 `pending`，由主进程的批 worker 认领执行 |
| `/v1/ai-orchestrations` | 独立进程 | 创建 run 只落库，主进程编排调度器 5s 轮询 |
| `/v1/prompt-templates` | 独立进程 | 无状态 CRUD |
| `/v1/memories` | 主后端 | mem0/Chroma 单写者 |
| `/v1/ai-scan-tasks` | 主后端 | `run-now` 在请求线程同步跑整轮扫描，完成回写依赖主进程 worker |
| `/v1/collections`、`/v1/branches`、`/v1/files`（含行操作） | 主后端 | 写保护读主进程的进程内状态；且有上传/导出类长请求 |
| `/v1/ai-approvals`、`/v1/artifacts` | 主后端 | 内部界面的 JWT 接口 |

### 5.2 独立进程：`server/openapi_app.py`

- 只注册 §5.1 的 4 个蓝图、共用钩子（§5.3）和 `/healthz`。**不导入 `app.py`**，
  所以启动迁移、保留期清理、插件落盘、定时调度器、12 个后台启动器都不执行；
  不挂 `ai-chat.log` 的滚动 handler，日志只走 stderr。
- 只绑 `127.0.0.1`：唯一合法调用方是本机 `proxy`。
- 后台执行仍全部在主后端：批任务认领、子会话推进、编排调度都不变。本进程不执行
  任何 AI 回合。
- 启动命令由 `proxy.py::start_openapi_backend` 发出，与 `start_backend` 平行：

  ```
  python -c "import openapi_app; from waitress import serve; \
             serve(openapi_app.app, host='127.0.0.1', port=3004, threads=12)"
  ```

### 5.3 共用钩子：`server/utils/openapi_hooks.py`

`app.py` 里两个应用级钩子（AI 对外 JSON 请求体门、JSON 响应 gzip）原样搬到该模块，
`app.py` 与 `openapi_app.py` 都调 `register_openapi_hooks(app)`。主后端在回退时仍
承载 `/v1`，两边各抄一份必然漂移。

### 5.4 跨进程唤醒：`batch_engine.use_pg_notifier()`

`openapi_app` 导入时调用一次。此后本进程的 `get_worker()` 返回 `_PgNotifier`：
不构建 `BatchWorker`，`notify()` 改为在池连接上执行
`SELECT pg_notify('batch_claim_ready', '')`——与入队触发器同一频道，主后端
dispatcher 的 LISTEN 连接收到即 tick。

- 覆盖"只翻标志位"的四个调用点，取消/暂停的生效时延与进程内一致。
- 12 处 `get_worker().notify()` 调用点一行不改。
- `_PgNotifier` 只实现 `notify()`：对外接口若用到 worker 的别的方法立刻
  `AttributeError`，而不是在没有 worker 的进程里静默操作内存状态。
- 唤醒是尽力而为：失败只记 warning，退回 dispatcher 的 10s tick。

### 5.5 代理路由与故障策略

- `OPENAPI_SPLIT=1` 时 `_upstream_base(path)` 对拆分前缀返回独立进程地址，其余
  返回 `BACKEND_URL`。这是全文件唯一的上游选择点。
- 独立进程**拒连**时改送主后端，并把路由态置为"降级"：请求肯定没进应用，重放
  是安全的；服务不中断，但隔离失效并打一条 `[ERROR]`（60s 内不重复）。
- **超时和 HTTP 5xx 不回退**：请求可能已产生副作用。
- 启动失败不致命：与 MCP、智能写作同一档——报告原因、回退主后端、继续启动。
- 没有守护与自动重启（与主后端一致）：降级后重启 proxy 才恢复隔离。
- 上游超时分档不变（120s）：拆分前缀下有上传、打包下载、LLM 翻译等合法长请求，
  在拿到分端点 p99 之前不收紧。
- 响应头 `X-Backend-Role: openapi`：独立进程的每个响应都带，代理在 2xx 与
  4xx/5xx 上都透传；主后端没有这个头。排障时 `curl -i` 一眼看出隔离是否生效。

### 5.6 连接与线程预算

| 项 | 默认 | env |
|---|---|---|
| waitress 线程 | 12 | `OPENAPI_THREADS` |
| DB 池上限 | 14 | `OPENAPI_DB_POOL_MAXCONN` |

14 是默认 PG（100）下的可用量：`100 − 3 预留 − (72 主后端池 + 5 MCP 池 + 1 LISTEN 直连 + 5 瞬态预留)`。
瞬态预留 5 = 导入池 3 + 字段索引调度器直连 1 + 余量 1。

独立进程启动时自检（`utils/conn_budget.py`）：连库读 `max_connections` 与
`superuser_reserved_connections`，按上式算可用量，`DB_POOL_MAXCONN` 超了就带着
算式和处理办法退出——进程退出后代理回退主后端并报错。默认配置在默认 PG 上恰好
通过（14 ≤ 14）。要更大容量需上调 PG `max_connections`（需重启 PG）。

### 5.7 启动编排与残留清理

- 独立进程在 `[1/5]` 主后端就绪后启动，输出缩进在主后端下面，不新增步骤编号。
- `OPENAPI_PORT` 与其他角色端口撞车 → 明确报错退出。
- `prestart_cleanup` 在拆分启用时多一个角色 `OPENAPI_URL`：父进程已死的监听者按
  孤儿清理；父进程存活的行为不明监听者过行为指纹（`GET /v1/ai-batches` →
  `401 {"error":"Missing API key"}`）后自动释放。
- 关停随 `procs` 列表树杀。

### 5.8 可观测与运维

- `GET /healthz`（仅本机）：角色、pid、线程数、池上限、拆分前缀、**不该存在的后台
  线程列表**。
- 日志落 `server/proxy-openapi.log`，加入运行日志查看器白名单。
- `stale_check.py`：新进程类型「对外API后端」（命令行含 `openapi_app`），不计入
  "多后端并存"；新增两条一致性检查——启用了拆分但进程不在、未启用但进程还在。
- `stack_stop.py`、`start.sh`、`prod_slow_diag.ps1` 认识新端口、新日志。
- `scripts/prod-slow-diag/index_coverage.py`：在生产库上复核 §3 的索引路径。

## 6. 测试与证据

| 层 | 内容 |
|---|---|
| 单测（新） | `test_openapi_hooks.py`、`test_openapi_split.py`、`test_pg_notifier.py`、`test_conn_budget.py`、`test_openapi_app.py`、`test_proxy_openapi_split.py`、`test_index_coverage.py` |
| 单测（改） | `test_perf_config_defaults.py`（默认值三处一致）、`test_ai_logs_routes.py`（白名单六项）、`test_stale_check.py`（新进程类型与一致性检查） |
| 子进程级 | `import openapi_app` 后线程恰为 `['MainThread']`、`sys.modules` 里没有 `app`、不碰 `ai-chat.log`、预算超限时退出 |
| 真链路 | `pg_notify` 经池连接发出后被 `LISTEN batch_claim_ready` 的连接收到 |
| 真链路探针 | `e2e/manual/openapi-split-probe/probe.py`：真实 `ProxyHandler` + 真实独立进程（隔离端口、测试库）——路由与角色头、范围外路径仍走主后端、拒连回退、父进程树杀带走子进程、`prestart_cleanup` 清理孤儿 |
| 回归 | 全量 pytest（串行、`casemanage_test`，须先停 dev 栈）；vitest；vue-tsc；Mimosa 与基线对比 |
| 人工 | `npm run build` 后 `OPENAPI_SPLIT=1 python proxy.py`，按 §7 验证 |

### 实测结果（2026-12-16，分支 `feat/openapi-process-split`）

- **后端全量**（串行、`casemanage_test`、dev 栈已停）：`3664 passed, 104 skipped, 18 deselected`，
  0 失败，6 分 02 秒。新增 68 条用例（含 3 条子进程级导入自证）。
- **前端**：`npx vitest run` 199 文件 / 1782 用例全过；`npm run build`（含 vue-tsc）成功。
- **真链路探针** `e2e/manual/openapi-split-probe/probe.py`：13/13 PASS（启动自证 / 路由 /
  拒连回退 / 树杀 / 残留清理五段）。
- **隔离 proxy 栈人工验证**（真实主后端 + 真实独立进程 + 真实 `proxy.py` 启动序列；
  库 `casemanage_test`、`OPENCODE_AUTOSTART=0`）：13/13 PASS——
  启动输出含 `OpenAPI backend ready` 与 `(isolated)` 横幅；无 key `/api/v1/ai-batches`
  → 401 + `X-Backend-Role: openapi`；带 key → 200 + 角色头；`/api/v1/memories`、
  `/api/v1/ai-approvals`、`/api/ai/chat/sessions` 均无角色头（主后端）；
  `/healthz` `role=openapi`、`backgroundThreads` 空；`proxy-openapi.log` 有内容；
  `stale_check.py` 识别「对外API后端」且不报未监听；结束后 8080/3001/3004 全部释放。
- **索引覆盖诊断**（开发库只读实跑 `db_diag.py` 末段）：A–M 与 §3 一致（仅 A 的
  `api_keys` 无索引且在 1 页表上）；未新增任何索引。
- **安全扫描**（Mimosa deep，`scan-2026-12-15T18-44-03.921Z-7fa6a13ec90d`，167 条）：
  本次新增/改动文件（`openapi_app.py`、`openapi_split.py`、`conn_budget.py`、
  `openapi_hooks.py`、`index_coverage.py`、探针、新测试）**零命中**；`proxy.py` 命中 9 条
  全是既有函数（4 条 SSRF 入口 + 3 条路径穿越 + 2 条命令注入，按 by-design 基线登记），
  新函数不在其中。`verdictEffect=none`，不据此宣称项目安全。
- **未做真浏览器点击验证的一项**：运行日志查看器的 `proxy-openapi.log` 页签只做了
  接口白名单单测与前端类型/构建验证（查看器按 `/ai/logs/files` 的 `exists && size>0`
  动态渲染，枚举增项不改渲染逻辑）。

## 7. 上线与回滚

前置检查（生产库）：

1. `SHOW max_connections;` —— 小于 100 时独立进程会因预算自检退出并回退。
2. 观察 `scripts/prod-slow-diag/db_diag.py` 的连接形态段，确认高峰连接数。
3. `netstat -ano | findstr :3004` 确认端口空闲。

步骤：

1. 部署代码，重启 proxy 栈（此时 `OPENAPI_SPLIT` 未设，行为与现在完全一致）。
2. `server/.env` 加 `OPENAPI_SPLIT=1`，重启 proxy 栈。
3. 验证：启动输出有 `OpenAPI backend ready` 与 `API proxy: /api/v1/ai-batches ... (isolated)`；
   `curl -i http://<host>:8080/api/v1/ai-batches` 返回 401 且带 `X-Backend-Role: openapi`；
   `curl http://127.0.0.1:3004/healthz` 的 `backgroundThreads` 为空；`stale_check.py` 无告警。

回滚：删掉或置 0 `OPENAPI_SPLIT`，重启 proxy 栈。没有数据迁移，秒级。

## 8. 待拍板

| # | 决策 | 推荐 | 另一选项 |
|---|---|---|---|
| D1 | 默认开关 | **默认关**，生产 `.env` 显式开 | 默认开。否决理由：连接预算是前置条件；默认关让既有测试与运维脚本零变化，回滚只需删一行 |
| D2 | 连接预算 | **不动 PG**，独立进程 12 线程 / 池 14 | 上调 `max_connections`（如 200）后可给到 32 线程 / 池 36。需重启 PG，放到观察到独立进程饱和之后 |
| D3 | 拆分范围 | **只拆 4 个 AI 前缀** | 连数据 API 一起拆。否决理由：需先把 `import_lock` 改成 DB 口径 |
| D4 | 故障策略 | **拒连回退主后端 + ERROR**，启动失败不致命 | 严格模式（独立进程不可用即拒绝服务）。保证隔离纯度，但自己制造停机 |

## 9. 已知边界 / 不做

- 过载时独立进程内仍是"排队 → 超时"，不产生 503；快速失败由第 2 档限流（429 +
  `Retry-After`）负责。waitress 的排队发生在 Flask 之前，应用层计数器拦不住。
- 独立进程没有守护；降级后要重启 proxy 才恢复隔离。
- 编排与扫描类接口的调度时延不变（编排 5s 轮询）。
- `/v1/memories`、数据 API 仍与内部页面共用主后端的池；将来要迁，先把
  mem0 与 `import_lock` 改造成跨进程口径。
- **与第 1 档响应缓存的交互**：`utils/openapi_cache.py`（`feat/openapi-query-cache`，
  短窗 3s / 终态 30s）自述"仅适用单进程部署"。拆分后它只在独立进程里服务对外读
  请求；失效由对外写请求触发，挂在蓝图上的 `after_request(bust_on_mutation)` 随蓝图
  进入独立进程，不需要额外接线。主后端里发生的变化（worker 推进、界面上的取消/
  重试）不触发失效——这一点与拆分前相同，陈旧上界仍是缓存 TTL。回退到主后端时
  用的是主后端自己的缓存实例；ETag 逐进程计算，切换瞬间最多多回一次 200 而非 304。
- 不新增任何索引。
- `mcp-server/tools/run_log_tail.py` 里的日志枚举早已与白名单不同步，本稿不动。

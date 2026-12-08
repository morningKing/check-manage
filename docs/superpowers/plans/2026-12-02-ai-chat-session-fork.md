# AI 会话分叉实施计划（P0 后端 + P1 前端）

- 日期：2026-12-02
- 状态：✅ 已实施并通过验证（结果见设计稿 §6）
- 设计依据：`docs/superpowers/specs/2026-12-01-ai-chat-session-fork-design.md`（已拍板四决策）
- 纪律：每个新用例先于实现 commit 跑红；实现后定向套件全绿；E2E 真实链路。

## 1. 交付范围

| 期 | 内容 |
| --- | --- |
| P0 | `ai_chat_session_forks` 迁移/基线 DDL/启动钩子（含 stale 作业收口）、`utils/session_fork.py`、`utils/workspace.fork_workspace`、OC v1 `fork_session/move_session` + v2 能力位 + Stub 模拟、`POST /sessions/<sid>/fork`（异步 job）+ `GET /sessions/<sid>/fork-jobs/<jobId>`、`list_sessions` 血缘字段 |
| P1 | 前端 api/store 轮询、MessageBubble 分叉按钮、AiChatView 确认弹窗/分叉横幅/血缘 chip |
| 不做（P2） | 侧栏分支图标、多标签 SSE 广播、`/fork` 命令、预览端点、进度百分比 |

## 2. 测试先行顺序

1. `server/tests/test_session_fork.py`（纯函数 + worker 编排 + 补偿/降级矩阵）→ 先红；
2. `server/tests/test_session_fork_routes.py`（mock DB + fake client：202/404/409/413、轮询、list_sessions 血缘）→ 先红；
3. `server/tests/test_session_fork_migration.py`（幂等建表/唯一索引）→ 先红；
4. `src/components/ai-chat/__tests__/MessageBubble.fork.test.ts`、`src/stores/__tests__/aiChat.fork.test.ts` → 先红；
5. `e2e/ai-full/session-fork.spec.ts`（0-LLM 种子 + `@llm` 原生冒烟）→ 实现后跑绿。

## 3. 后端步骤

1. **迁移** `server/migrations/2026_12_01_ai_chat_session_fork.py`：建表 + 索引（含 `uq_forks_running` 部分唯一索引、`uq_forks_new_session`）；
2. **基线 DDL** `server/db_schema/core.py`（表与索引同源 DDL）；
3. **app.py 注册块**：执行迁移 + `utils.session_fork.mark_stale_running(30)`（best-effort，warning 包裹）；
4. **workspace**：`fork_workspace(src, dst, *, max_mb)`——`copytree`（忽略 `opencode.json`、`.opencode/`）→ `create_session_workspace` 补齐脚手架；超限抛 `WorkspaceTooLarge`；
5. **OC 客户端**：v1 `fork_session/move_session`；v2 两方法抛 `NotImplementedError`；`AgentRuntime.capabilities()` 加 `fork`；`StubClient` 内存实现（复制前缀、重建 id、保 `time.created`、`move_session` 改 directory）；
6. **`utils/session_fork.py`**：
   - `resolve_fork_boundary(rows, copy_upper, oc_messages, has_pending_revert)`（纯函数）；
   - `build_message_id_map(src_msgs, forked_msgs)`（纯函数）；
   - `plan_fork(sid, msg_id)`（读 DB + OC）；
   - `execute_fork(job_id)`（copying → forking → finalizing，失败回退 replay / 清理补偿）；
   - `copy_session_rows / copy_files_records / copy_feedback / create_fork_session_row`；
   - `mark_stale_running(minutes)`；模块级 `_running_threads` 只用于防重入，权威状态在 DB。
7. **routes**：`POST /sessions/<sid>/fork`（同步守卫 + 202）、`GET /sessions/<sid>/fork-jobs/<jobId>`；`list_sessions` LEFT JOIN 血缘（`parentSessionId/parentTitle/forkedFromMessageId`）。
8. **撤销预览继承行**：`ai_revert.preview_undo/_finalize_plan`——会话有 fork 血缘且目标消息 `created_at < fork.created_at` 时 `fileCapability='none'`（一行查询，异常 fail-open）。

## 4. 前端步骤

1. `src/api/aiChat.ts`：`forkSession(id, messageId)`、`getForkJob(id, jobId)` + 类型；
2. `src/stores/aiChat.ts`：`forkJobs` 状态、`_pollForkJob`（1s/上限 15min）、`forkSession`（POST→轮询→loadSessions+openSession）、清理定时器；
3. `MessageBubble.vue`：`on-fork` prop + 「分叉」按钮（`Share` 图标，streaming 禁用，`data-test="fork-msg"`）；
4. `AiChatView.vue`：确认弹窗（按角色文案 + 工作区复制提示）、成功 toast、分叉横幅（`data-test="fork-banner"`）、血缘 chip（`分叉自：<title>` 点击跳转）；
5. vitest：store 轮询/失败/404；MessageBubble 按钮矩阵。

## 5. 验证

- `pytest server/tests/test_session_fork.py server/tests/test_session_fork_routes.py server/tests/test_session_fork_migration.py`
- 回归：`pytest server/tests/test_ai_revert.py server/tests/test_routes_ai_chat.py -q`（undo 预览改动）
- `npx vitest run src/stores/__tests__/aiChat.fork.test.ts src/components/ai-chat/__tests__/MessageBubble.fork.test.ts`
- 手工 curl（dev 栈）：种 0-LLM 会话（opencode_session_id NULL）→ POST fork → 轮询 → 断言 replay 模式新会话/消息/工作区/新 token。
- E2E：`npx playwright test e2e/ai-full/session-fork.spec.ts`（0-LLM 用例必跑；`@llm` 冒烟按需）。

## 6. 风险跟踪

- 继承消息撤销文件不还原（设计 §4.1）：`fileCapability='none'` 显式化；
- 进程崩溃残留 running 作业：启动钩子收口 + 文档化；
- 工作区体积：`AI_FORK_WORKSPACE_MAX_MB` 默认 2048，超限 413；
- `permission_mode` 继承（设计 §4.4）：一期随分叉延续。

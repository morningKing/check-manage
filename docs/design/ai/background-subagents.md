# 后台子代理（background subagents）接入

> 适用：OpenCode 1.19.3（`task(background=true)` 为实验能力）。
> 平台开关默认关闭；关闭时批任务行为与历史版本一致。

## 1. OC 侧事实（2026-12-05 真链路探针）

| 行为 | 实测 |
|---|---|
| `task(background=true)` | 立即返回 `<task id="…" state="running">Background task started`；父回合可正常结束 |
| 完成回注 | 后台任务完成后，父会话收到**合成 user 消息** `<task id="…" state="completed｜error">`，并自动开始新回合 |
| `task_id` 续跑 | 任务已结束 → 续跑同一子会话；**任务仍在跑 → 排队**（`BackgroundJob.extend`，返回 "Additional context sent to the running background task"） |
| 多开 | 同一轮可创建多个后台任务，各自独立完成、各自回注 |
| 深度 | `subagent_depth` 默认 1：父 → 子可以，子 → 孙默认被拒 |
| 生命周期 | job 在 OC 内存中；serve 重启即丢，无持久化/恢复 |
| 查询接口 | 1.19.3 无 `/experimental/job` 列表；平台只能从消息 part metadata + 合成回注推断 |

依赖的 env：`OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS=true`。这是 serve 级
开关，无法 per-session 关闭。

## 2. 平台开关

| 变量 | 默认 | 说明 |
|---|---|---|
| `AI_BACKGROUND_SUBAGENTS` | 0 | 平台总闸；开启时 `serve_env()` 给 serve 注入 OC 变量，并启用完成门 |
| `AI_BATCH_BACKGROUND_WAIT_SEC` | 900 | 后台 job 总等待上限；超时 abort 父+子会话，走可重试失败 |
| `AI_BATCH_BACKGROUND_LOST_SEC` | 300 | 对账器判定"后台 job 已丢失"的无进展窗口 |

- 管理页重启/看门狗路径（`opencode_global._restart_serve_locked`）与 proxy
  启动路径都会注入同一个变量；改 env 后需要**同时重启后端与 serve**
  （批 worker 在启动时读取开关）。
- `config.background_subagents_active()` 同时认 `AI_BACKGROUND_SUBAGENTS` 和
  显式设置的 `OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS`，避免"OC 开了但
  平台门没开"的半开状态。

## 3. 平台完成语义

### 3.1 识别

`batch_engine._background_job_state(raw)` 从原始消息推断：

- assistant tool part：`state.metadata.background === true`，取
  `jobId`/`sessionId`（1.19.3 同值，两键都认）。
- **每个 task part 是一条独立实例**（`start_idx` + `description`）：同一
  `task_id` 会被 prep/continue 复用多次，id 相同而 description 不同；
  终态回注只关闭「发生在它之前且 description 匹配」的实例。旧回注即使在
  新实例启动之后才到达，也不会误关新 job。
- user 消息文本：`<task id="…" state="completed|error">` 为终态回注；
  其 `<summary>Background task completed: <description></summary>` 提供归属描述。
- `pending`：有实例但没有匹配的终态回注。
- `awaiting_reply`：最后一条终态回注出现在最后一条 assistant 之后
  （父会话还没回应）。

收口判据：`pending` 为空且 `awaiting_reply === false`。

### 3.2 完成门

`_await_finished` 在稳定窗确认后、`_finish_with_guarantee` 之前：

1. 只有 facade 消息里出现过 `background` 标记才做后台检查；没有标记的批
   child 零额外 REST（关闭开关时更是完全不进入）。
2. 未收口：延后返回，抑制 180s stall 看门狗，由
   `AI_BATCH_BACKGROUND_WAIT_SEC` 单独计时。
3. 超时：abort 父会话 + 所有 pending 子会话，写
   `child.background_timeout`，抛 `_SessionTimeout(reason='background wait')`
   → 走现有自动重试预算。
4. `_finish_with_guarantee` 在 abort 前再复查一次；若确认后几毫秒内 job
   又起来，抛 `_BackgroundPending` 交回轮询，绝不提前 completed/abort。

`ABORT_ON_FINISH` 只在 `_finish_with_guarantee` 内生效，而它只在收口后调用，
因此后台 job 未收口时不会被 abort。

### 3.3 持久化

`_persist_conversation` 按 OC message id upsert，每个新回合（回注后父会话的
assistant 消息）自然落成新行。等待期间 `_raw_has_open_delegation(...,
include_background=True)` 保证快照短路不会跳过子代理树重拉。

### 3.4 对账/恢复

`_reconcile_stale_running`（worker 失联、租约过期时）：

- 后台 job 未收口时，用父 + pending 子会话的消息签名维护
  `_background_probe`。有进展 → 保持 running。
- 无进展超过 `AI_BATCH_BACKGROUND_LOST_SEC` → 写 `child.background_lost`，
  abort pending 子会话，落既有 `_requeue_lost(continue_on_same=True)`。
- `_requeue_lost` 同时 abort pending 后台子会话，避免父行重排后子会话继续
  烧 token。

serve 重启导致 job 丢失，就由这条"无进展窗口 → lost → requeue"兜底，最坏
重试一次。

## 4. 使用方式（批 prompt）

平台不主动教模型使用 background；需要时在批任务 prompt 里写清：

```text
如果存在与主任务互不依赖的准备工作（环境初始化、资料收集等），
用 task(background=true, subagent_type='general', prompt='...') 提前执行。
调用返回后继续主任务，不要等待、不要轮询。
收到后台任务完成回注后，用 task(task_id=<同一 id>) 追加后续信息，
或直接读取其结果继续。
```

模型侧工具 schema 由 OC 自动暴露 `background` 参数；平台只负责完成/恢复语义。

完整的依赖图/并行预热/task_id 续跑/轮次协议写法，见
[子代理协同提示词书写指南](../../user-guide/ai/subagent-collaboration-prompts.md)。

## 5. 已知限制

- **全局开关**：开启后任何批任务的模型都可能选择 background；平台保证安全，
  但不做逐批隔离。需要逐批控制时再加 DB 列 + 插件拦截（未在本次范围）。
- **单层**：A→B→C 嵌套委派被 OC 默认 `subagent_depth=1` 拦截；本次只支持
  父批 child → 子代理一层。
- **交互式**：父会话 idle 后才到的完成回注仍不会被 `chat_persist` 接收/落库，
  前端也不会自动刷新；本期只覆盖批任务/编排 agent step。
- **serve 重启**：后台 job 丢；平台按 lost 窗口重排，不能从中间恢复。
- **识别格式**：依赖 OC 的 task part metadata 与合成回注 envelope；OC 改格式
  时宁可超时也不误判（回注正则见 `_BG_TASK_TAG_RE` / `_BG_TASK_SUMMARY_RE`）。
- **description 必须区分 prep/continue**：同一 `task_id` 的多次 job 仅靠
  id 无法区分；平台用 `<summary>` 的 description 归属到 task part 实例。
  若模型对 prep 和 continue 使用相同 description，旧回注可能误关新实例
  （提示词指南已要求唯一 description）。

## 6. 关键代码

- `server/config.py`：开关/超时/`background_subagents_active()`
- `server/utils/opencode_launch.py`：`serve_env` 注入 + `background_subagents_enabled()`
- `server/utils/opencode_global.py`：管理页重启 env
- `server/utils/batch_engine.py`：`_background_job_state`、facade
  `background_state`、`_await_finished` 完成门、`_finish_with_guarantee` 复查、
  `_reconcile_stale_running` / `_requeue_lost` 恢复、`_build_reuse_directive`
- 测试：`server/tests/test_batch_background_subagents.py`

## 7. 验证

- 单测：`pytest server/tests/test_batch_background_subagents.py -q`（19 例，
  含同一 task_id 复用/旧回注乱序的归属回归）
- 回归：`pytest server/tests/test_batch_finish_guarantee.py
  server/tests/test_batch_completion.py server/tests/test_batch_engine.py
  server/tests/test_batch_pause_and_guards.py
  server/tests/test_batch_lease_heartbeat.py
  server/tests/test_batch_stall_diagnosis.py -q`
- 真链路：`e2e/manual/background-subagents/README.md`（需 dev 栈 + 真实模型）；
  可复用案例：[cases/health-endpoint-3-agent](../../../e2e/manual/background-subagents/cases/health-endpoint-3-agent/README.md)

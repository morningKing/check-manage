# AI 会话分叉设计（从某条消息开出新会话继续）

- 日期：2026-12-01
- 来源：用户需求「目前 AI 会话不支持分叉、在新对话中继续，研究如何集成」→ 调研结论：平台无分支能力；OpenCode 1.19.3 有原生 `fork` + `move-session`，平台撤销/重做已有可复用的锚点解析与重放机制。本设计补齐全链路。
- 状态：已实施（2026-12-02，P0 后端 + P1 前端；实施记录与验证结果见 §6）
- 证据：本机活体 OC serve（1.19.3，`OPENCODE_BASE_URL=http://127.0.0.1:4096`）实测 + 仓库既有实现（undo-redo spec / chat_persist / workspace / proxy 超时策略）全链路核对。撤销/重做把「分支会话（fork）」明确列为非目标（`2026-11-10-ai-chat-undo-redo-design.md` §0.1），本设计是其后续补齐。

## 0. 范围与决策记录

### 0.1 范围

**只开放普通交互会话**：本人所有、`COALESCE(kind,'chat')='chat'`、无 `batch_id` / `orchestration_run_id`、非扫描任务 / 客服会话；状态 `active|closed`（`deleted|archived` 拒绝）。批任务与编排子会话（含终态）返回 409——与撤销/清空同口径（`_execution_controlled`，`server/routes/ai_chat.py:1007`）。

分叉语义＝**以所选消息为界，把可见历史复制进一个全新会话，并带一份独立的工作区，之后在新会话里继续对话**；源会话零改动（不删消息、不改变撤销态、不动文件）。

不做（非目标）：

- 把分叉挂成源会话的「分支树」视图（一期是独立会话 + 单向血缘标注）；
- 把源会话的 OC 文件快照/撤销工作集迁到分叉（见 §4.1）；
- 跨用户分叉、批任务/编排/客服会话分叉；
- 分叉到「同一工作区的只读副本」等更细的工作区策略（一期只有「完整复制」与失败时的重放降级）。

### 0.2 已拍板的决策（2026-12-01 用户批准）

1. **工作区**：分叉复制一份源工作区（新会话独立工作区 + 独立 MCP token），文件/撤销/删除互不影响；复制有大小上限；
2. **分叉点语义按角色智能区分**：assistant 消息＝保留到该回合结束（含）；user 消息＝只保留该消息之前（便于在新会话里改写提问）；
3. **入口**：每条消息悬停操作行的「分叉」按钮（与 复制/编辑/重新生成/赞踩 同排）；
4. **降级**：OC2 / 旧版 OC 无原生 fork 时自动降级为「历史重放」（新空 OC 会话 + `context_replay_pending`，首轮注入最近 6 轮纯文本），响应与 UI 标注降级模式。

### 0.3 关键实证（设计依据，防重查）

| # | 事实 | 来源 |
| --- | --- | --- |
| E1 | `POST /session/{id}/fork {messageID}` 复制**严格早于** messageID 的消息到新会话；**不带 body** 则整会话克隆。返回 Session（新 `ses_` id、同 `directory`、`parentID=null`、标题追加 `(fork #1)`） | 活体实测 |
| E2 | fork 出的消息 **id 全部重建**，`info.time.created` 与 parts（含 tool `state.input/output/metadata`）逐字段保真；消息数 = 源前缀条数 | 活体实测 |
| E3 | `POST /experimental/control-plane/move-session {sessionID, destination:{directory}, moveChanges:false}` → 204；会话 `directory` 变为新目录、消息保留 | 活体实测 |
| E4 | 分叉会话上 `POST /session/{id}/revert {messageID}` 可用（返回 `revert.messageID` 校验通过），`unrevert` 可回滚 | 活体实测 |
| E5 | OC 1.19.3 的 V2 面（`/api/session/...`）**没有** fork 端点；平台 `OpenCodeClientV2` 也未实现 | OpenAPI `/doc` + 代码核对 |
| E6 | 平台 assistant 行 id＝该回合第一条 OC assistant 消息 id（`chat_persist.py` `turn_msg_id`），撤销/重做靠它做锚；fork 后必须重建该映射 | `ai_revert.resolve_undo_target` |
| E7 | 平台已有重放降级：`context_replay_pending` + `session_history.render_history_block`（最近 6 轮、仅 text parts），rebuild 撤销与批任务 continue 共用 | `ai_chat.py:1198` / `batch_engine.py:2857` |
| E8 | 代理对 `/api/ai/chat/*` 非 SSE 请求硬超时 **30s**（`server/proxy.py:149-175`，设计口径「REST 不应有 >30s 合法响应」）→ 工作区复制**必须异步**，同步端点会被代理截断 | proxy 代码 |
| E9 | 会话工作区根目录是 git 仓库（`.gitignore` 基线 + `uploads/`/`outputs/`/`AGENTS.md` 脚手架）；`opencode.json` 内嵌会话级 MCP token，**绝不能复制** | `utils/workspace.py:134-174` |
| E10 | `ai_chat_messages` 的 `seq` 为 BIGSERIAL，`search_text` 由 INSERT 触发器重建；`ai_chat_message_feedback` 对消息行 `ON DELETE CASCADE`，stash 搬行时 rating 需随行携带 | `2026_09_28_message_search_text.py` / `ai_revert.stash_rows` |

## 1. 语义与能力分级

**分叉（fork from message X）**＝新会话包含「到 X 为止的可见历史」并按角色取界：

| 所选消息 | 复制范围（平台行） | OC 分叉边界 | 说明 |
| --- | --- | --- | --- |
| assistant X | `seq <= X.seq` | X 回合之后的第一条 OC user 消息；没有则整会话 | 保留该回答，之后在新会话继续追问 |
| user X | `seq < X.seq` | X 对应的 OC user 消息（即「X 之前」）；没有则按同上规则解析 | 便于在新会话里改写提问（X 不进入新会话） |
| 空历史（首条 user） | 空 | 空（新会话 = 全新） | 允许但无意义，UI 置灰提示「该消息之前没有对话」 |

**源会话处于挂起撤销态（`ai_chat_session_reverts` 有行）时仍可分叉**：可见历史一定是撤销点之前的行；OC 侧的撤销点 user 消息天然是「可见最后回合之后的第一条 user 消息」，边界解析落到它即可，被撤消息不会被复制。实现把它写成显式不变量并配用例（§3）。

**能力分级**：

| 场景 | 上下文 | 工作区 | 模式 |
| --- | --- | --- | --- |
| OC v1 且有原生 fork/move（1.19.3 实测） | ✓ 原生消息级（含 tool 输出/推理） | ✓ 完整复制 | `native` |
| OC2 / 旧版无 fork / fork-move 失败 / 边界解析失败 | 近似（重建 + 最近 6 轮纯文本重放） | ✓ 完整复制 | `replay` |
| 工作区复制超限 / 源无工作区 | — | — | 拒绝（409/413，文案给上限与当前大小） |

`replay` 与 undo-redo 的 rebuild 同源（E7），响应与 UI 明确标注「上下文为近似重放，不含工具细节」。

## 2. 落点

### 2.1 迁移（照仓库三处落点惯例）

新表 `ai_chat_session_forks`（**作业 + 血缘一张表**，不新增 session 列）：

```sql
CREATE TABLE IF NOT EXISTS ai_chat_session_forks (
    id                   VARCHAR(100) PRIMARY KEY,          -- fork_ + hex（作业 id）
    source_session_id    VARCHAR(100) NOT NULL
                         REFERENCES ai_chat_sessions(id) ON DELETE CASCADE,
    user_id              VARCHAR(100) NOT NULL,
    forked_from_message_id VARCHAR(100),                    -- 平台消息 id（无 FK，消息可被撤销搬走）
    fork_seq             BIGINT,                            -- 复制范围上界（含）
    mode                 VARCHAR(20),                       -- native | replay
    copy_workspace       BOOLEAN NOT NULL DEFAULT TRUE,
    status               VARCHAR(20) NOT NULL DEFAULT 'running'
                         CHECK (status IN ('running','done','failed')),
    phase                VARCHAR(20),                       -- copying|forking|finalizing
    new_session_id       VARCHAR(100),                      -- done 后回填
    error_code           VARCHAR(50),
    error_message        TEXT,
    created_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    updated_at           TIMESTAMPTZ NOT NULL DEFAULT NOW(),
    completed_at         TIMESTAMPTZ
);
CREATE INDEX IF NOT EXISTS idx_forks_source ON ai_chat_session_forks(source_session_id, created_at DESC);
CREATE UNIQUE INDEX IF NOT EXISTS uq_forks_new_session
  ON ai_chat_session_forks(new_session_id) WHERE new_session_id IS NOT NULL;
CREATE UNIQUE INDEX IF NOT EXISTS uq_forks_running
  ON ai_chat_session_forks(source_session_id) WHERE status = 'running';
```

- `uq_forks_running`：同一源会话并发分叉只允许一个（跨进程也成立）；
- 血缘查询：`list_sessions` 用 `LEFT JOIN ai_chat_session_forks f ON f.new_session_id = s.id AND f.status='done'` + `LEFT JOIN ai_chat_sessions p ON p.id = f.source_session_id` 取 `parentSessionId/parentTitle/forkedFromMessageId`，源被删则自然为空；
- 启动钩子：`mark_stale_running(older_than_minutes=30)` 把残留 `running` 置 `failed`（进程崩溃兜底），在 `app.py` 迁移注册块调用（best-effort warning 包住，与现有迁移块同风格）；
- 落点文件：`server/migrations/2026_12_01_ai_chat_session_fork.py` + `server/app.py` 注册块 + `server/db_schema/core.py`（或新 `db_schema/ai_fork.py`）基线 DDL。

不做 `ai_chat_sessions.parent_session_id` 冗余列：血缘只走 forks 表，避免双源漂移。

### 2.2 核心模块 `server/utils/session_fork.py`

**`plan_fork(sid, msg_id) -> dict`（纯逻辑 + 1 次读 DB + 1 次 `get_messages`）**

1. 读会话行（`opencode_session_id/status/workspace_path/permission_mode/oc_runtime/...`）与目标消息 `seq/role`；
2. `copy_upper = target.seq if target.role=='assistant' else target.seq - 1`；`first_not_copied = copy_upper + 1`；
3. 读可见行 `[id, role, seq]`（主表；不含 stash）与 OC 消息列表 → 提炼 `oc_ids`；
4. 边界解析（复用 undo 的锚点思想，抽成 `resolve_fork_boundary(rows, copy_upper, oc_messages)`）：
   - 取 `anchor`＝`seq <= copy_upper` 中最近一条 id ∈ `oc_ids` 的 assistant 行；
   - `anchor` 存在 → `oc_boundary`＝锚之后第一条 OC user 消息 id；
   - `anchor` 不存在但复制范围内**没有** assistant 行（或 OC 为空）→ `oc_boundary=None`（空会话/整会话语义）；
   - 边界越界（复制范围尾部超出可见行）→ `mode='replay'`；
   - `copy_upper == 最后一条可见行.seq` 且**无挂起撤销** → `oc_boundary=None`（整会话 fork，E1）；
   - 其余解析失败 → `mode='replay'`；
5. 产 plan：`{mode, oc_boundary, copy_upper, copiedRows, ocMessages, workspaceMb, expectedNativeCount}`；
   - `expectedNativeCount`＝`oc_boundary` 在源 OC 列表中的下标（严格之前条数）；`None` 时为整个列表长度。执行后用 fork 结果条数核验，不符即回退 replay（§2.3）。

**`execute_fork(job_id)`（后台线程主体）**

| 阶段 | 动作 | 失败处理 |
| --- | --- | --- |
| `copying` | 源工作区 → 新会话工作区（§2.5）；新 token + `write_opencode_config`；`inject_global_skills` best-effort | 标记 failed；rmtree 新工作区 |
| `forking` | native：`client.fork_session(src_oc, oc_boundary, directory=src_ws)` → `client.move_session(new_oc, new_ws)`；replay：`client.create_session(directory=new_ws)` | native 任一步失败 → 删 fork 出的 OC 会话（尽力）→ **自动回退 replay**；replay 也失败 → failed + 清理工作区 |
| `finalizing` | 单事务：INSERT 新会话行 + 复制消息（§2.4）+ `ai_chat_session_files` + feedback + 更新 job 行 `status='done'` | 事务失败 → 删 OC 会话 + rmtree 工作区 → failed |

- 线程在路由内 `threading.Thread(daemon=True)` 启动（与 `compact_session` 同款，`ai_chat.py:1073`）；
- 全程 job 行 `phase/updated_at` 更新，供轮询；
- 结构化日志：`fork start/done/fail session= oc= mode= rows= files= ms=`。

**`build_message_id_map(src_msgs, forked_msgs)`（纯函数）**

- 以 `info.time.created` 逐位校验前缀（E2），返回 `{src_msg_id: forked_msg_id}`；长度/时间戳任一不符 → 返回 `None`（调用方回退 replay）。

**`copy_session_rows(conn, src_sid, dst_sid, copy_upper, id_map)`**

- 按 `seq` 升序读源行；`user` 行生成新 `msg_<hex>`；`assistant` 行优先用 `id_map[row.id]`，不在映射表（早期 OC 会话切换前的行、平台自造行）→ 生成新 `msg_<hex>`；
- `content` 原样复制（附件/图片 part 的路径相对工作区，工作区已复制）；`created_at` 保真；**`meta` 置 NULL**（避免把源会话的 tokens/cost/startedAt 复制进分叉、污染用量与性能窗口）；
- 不显式写 `seq`（BIGSERIAL 按插入顺序递增）；`search_text` 触发器随 INSERT 重建（E10）；
- 返回 `{copied, mapped}`。

**`copy_files_records / copy_feedback`**：`INSERT … SELECT`；feedback 按 id 映射回插（rating 保留，源行不受影响）。

**`create_fork_session_row(conn, src, ...)`**：复制 `user_id/title(+「（分叉）」)/project_menu_id/branch_id/group_id/permission_mode/oc_runtime/agent/model`；`kind='chat'`；`status='active'`；`workspace_path` 新路径；新 `session_token` + `token_expires_at`；`batch_id/scan_task_id` 空；`pinned_at` 不复制；`opencode_session_id` 按模式写 fork 的 OC id；replay 模式 `context_replay_pending=TRUE`。

### 2.3 端点（异步作业，避开 30s 代理上限 E8）

| 端点 | 语义 |
| --- | --- |
| `POST /sessions/<sid>/fork` body `{messageId}` | 同步守卫：404 / `_execution_controlled` 409 / `deleted,archived,revoked` 409 / `has_listener` 409 `SESSION_BUSY`「回合进行中，请先停止回复」/ 已有 running job 409 `FORK_IN_PROGRESS`；守卫通过 → 建 job 行 + 启线程 → `202 {jobId, status:'running', phase:'copying'}`。**工作区超限不在请求线程判断**（遍历大目录本身可能超 30s）：复制前在 worker 里用 `_tree_size_mb` 预检，超限置作业 `failed`（`FORK_WORKSPACE_TOO_LARGE`，带 `sizeMb/maxMb` 由 `error_message` 呈现），前端轮询拿到后 toast |
| `GET /sessions/<sid>/fork-jobs/<jobId>` | `{jobId, status, phase, newSessionId?, title?, mode?, error:{code,message}?}`；本人会话校验；job 不存在/已清理 404 |
| `GET /sessions` | 响应每行补 `parentSessionId/parentTitle/forkedFromMessageId`（§2.1 JOIN） |

工作区大小预检用现成 `_tree_size_mb`（`utils/workspace.py:71`）+ 新 env `AI_FORK_WORKSPACE_MAX_MB`（默认 2048，0=不限；超限直接 413，**在复制前**判断）。错误码沿用现有 `{error:{code,message,retryable,operation}}` 信封风格（undo 的 `_undo_error_response` 同款）。

### 2.4 消息复制与锚点映射（关键正确性面）

- **锚点不变量**：复制进新会话的 assistant 行，只要其源 id 在 fork 前缀里（`id_map` 命中），新行 id＝fork 后的 OC 消息 id → 分叉后的撤销/重做、`preview_undo` 锚点解析（E6）零改动即可工作；
- 未命中的 assistant 行用新平台 id：后续对这些行的撤销会走现有 rebuild 降级（`resolve_undo_target` 规则④），与「会话恢复换过 OC 会话」后的既有行为一致；
- user 行永远是平台 id（与现状一致）；
- `meta=NULL`、`created_at` 保真、`seq` 递增；被撤销搬进 stash 的行不复制（用户看到的才是分叉语义）；
- **子代理**：复制内容里的 `subtask_use` 引用仍指向源会话的 `ai_chat_subtasks` 行。子代理详情端点按 `subtask_id + owner` 校验（`ai_chat.py:1722` 注释明确不校验 sid），因此分叉里点开子代理仍可只读查看源轨迹；分叉自己的 `list_subtasks` 为空。一期接受该行为，文档化；不深拷贝子代理子树（id 是 OC 子会话 id，重建会断链）；
- **`ai_chat_session_files`**：复制源记录（同 `data_file_id`），分叉的「产出文件」面板在复制工作区上有连续语义；
- **点赞**：复制并映射新消息 id；
- **不复制**：`ai_chat_message_stash`、`ai_chat_session_reverts`、`ai_execution_attempts/usage`。

### 2.5 工作区复制（`utils/workspace.py` 新增 `fork_workspace(src, dst, *, max_mb)`）

- 顺序：`dst.mkdir(parents=True)` → `shutil.copytree(src, dst, dirs_exist_ok=True, ignore=...)` → `create_session_workspace(...)`（补齐 uploads/outputs；`.git` 已随复制存在时不会重复 init/commit）→ 写新 `opencode.json`；
- 排除：`opencode.json`（含源会话 MCP token，**安全红线** E9）、`.opencode/`（OC 项目级运行时目录，可重建且可能含缓存）；
- 保留：`uploads/`、`outputs/`、代码与嵌套 `.git`、根 `.git`（`变更文件` 面板与后续 git 操作连续）；
- 大小上限：复制前 `_tree_size_mb(src)` 预检；`AI_FORK_WORKSPACE_MAX_MB` 默认 2048（0=不限）；
- Windows：`copytree` 平铺复制；符号链接按默认解引用（工作区不应依赖 symlink）；失败清理 dst；
- 新 token：`generate_token(new_sid, AI_MCP_TOKEN_TTL_HOURS)` + `write_opencode_config(...)`（外部 MCP/内部 MCP 开关与 `create_session` 同参）。

### 2.6 OC 客户端能力（`utils/opencode_client.py` / `opencode_client_v2.py`）

```python
# OpenCodeClient（v1）
def fork_session(self, oc_sid, message_id=None, directory=''):
    body = {'messageID': message_id} if message_id else {}
    resp = requests.post(self._url(f'/session/{oc_sid}/fork'),
                         params={'directory': directory} if directory else None,
                         json=body, timeout=max(self.timeout, 60))
    resp.raise_for_status(); return resp.json()      # Session

def move_session(self, oc_sid, directory):
    resp = requests.post(self._url('/experimental/control-plane/move-session'),
                         json={'sessionID': oc_sid,
                               'destination': {'directory': directory},
                               'moveChanges': False}, timeout=self.timeout)
    if resp.status_code not in (200, 204): resp.raise_for_status()
```

- `AgentRuntime.capabilities()` 加 `'fork': True`（v1）/`False`（v2）；`session_fork` 按 `capabilities()['fork']` 选路，v2 直接 replay；
- `StubClient`（压测/单测栈）实现内存版 `fork_session/move_session`：按前缀复制消息、重建 id、保留 created，供 0-LLM 用例；
- OC 版本漂移：以 `capabilities` 为准；即使 v1 调用 404/400，也走「回退 replay」而不是报错（§2.2 阶段表）。

### 2.7 前端

- **API**（`src/api/aiChat.ts`）：`forkSession(id, messageId)`（POST，`timeout: 30000` 不适用——异步立即返回）、`getForkJob(id, jobId)`；
- **store**（`src/stores/aiChat.ts`）：
  - `forkingBySession: Record<sid, {jobId, status, phase}>` 与 `_forkPollTimer`；
  - `async forkSession(sourceId, msgId)`：POST → 1s 轮询 job（上限 15min，404 视为任务丢失）→ `done`：`loadSessions()` + `openSession(newSessionId)` + 清状态，返回 `{sessionId, title, mode}`；`failed`：清状态并抛结构化错误；`forking` 期间重复点击直接复用/拒绝；
  - 仅刷新 `sessions` 列表即可让侧栏出现新会话；无需改消息窗口逻辑；
- **UI**：
  - `MessageBubble.vue`（`213-242` 操作行）加「分叉」按钮（`Share` 图标，`data-test="fork-msg"`），user/assistant 都显示，`streaming` 时禁用；新增 `on-fork` 回调 prop；
  - `AiChatView.vue`：确认弹窗文案按角色给界（`assistant：保留到这条回答结束；user：保留这条提问之前的对话`）+「将复制工作区文件」；失败按 `FORK_WORKSPACE_TOO_LARGE` 给出大小与上限；成功后 `ElMessage.success('已创建分叉会话')`；
  - 会话头部血缘 chip：`分叉自：<parentTitle>`（点击 `openSession(parentSessionId)`，源被删则纯文本），复用分析会话「复制原会话 ID」的展示位（`AiChatView.vue:1909` 同区域）；
  - 分叉进行中：composer 上方小横幅 `正在分叉（复制工作区…）`（`data-test="fork-banner"`，与 revert banner 同区位样式），轮询阶段文案随 `phase` 变化；
  - 侧栏（P2）：标题前小分支图标 + tooltip「分叉自 …」。

### 2.8 审计与日志

- `log_operation('create','ai_chat_session',new_sid,title,f'从 {src_sid} 分叉（native/replay，复制 N 条消息）')`；
- `ai-chat.log`：每个 job 一条 start/done/fail，含 `job= source= new= mode= rows= files= workspaceMb= ms=`；
- job 表本身即审计（谁、从哪、何时、结果）。

### 2.9 与既有功能的交互

| 交互面 | 行为 |
| --- | --- |
| 源会话挂起撤销 | 允许分叉；可见历史即分叉语义；OC 边界＝撤销点 user 消息，被撤消息不复制（用例锁） |
| 源会话回合运行中 | 409（`has_listener`），与撤销/删除同口径 |
| 分叉后源会话继续对话/撤销/删除 | 互不影响（消息行、OC 会话、工作区均独立） |
| 分叉会话撤销/重做 | 继承消息：上下文可撤（OC 对新 id 实测可用 E4），但**文件不还原**——撤销预览对「继承行」标 `fileCapability='none'`（判据：行 `created_at` < fork job `created_at` 且存在 fork 血缘；避免新工作区无旧快照却显示可还原）；分叉后新回合的快照在自身项目下，正常可还原 |
| 分叉会话删除 | 走现有 `delete_session`：删自身 OC 会话 + 自身工作区；血缘行因 `new_session_id` 保留（ON DELETE 不级联），列表 JOIN 不到即不展示 |
| 批任务/编排 | 源为受控子会话 409；分叉出的普通会话不参与批任务 |
| 全局搜索/大纲/导出/Open API | 复制行是普通消息行，天然可见（搜索会同时命中源与分叉，符合「两个真实会话」语义） |
| 用量/性能分析 | 复制行 `meta=NULL`，分叉不继承源会话 tokens/cost/perf 窗口（§2.4） |

## 3. 测试

- **pytest（`server/tests/test_session_fork.py`，独立库）**：
  - 边界矩阵：assistant 目标（含回合）/ user 目标（不含）/ 首条 user（空）/ 最后一条 assistant（整会话 fork）/ 源会话挂起撤销（边界=撤销点）/ 锚缺失→replay / 无助手行→空会话 / OC 列表多出尾部消息（有挂起撤销时仍正确）；
  - 映射与复制：assistant id 映射、user 新 id、未命中行新 id、`meta=NULL`、`created_at` 保真、seq 递增、feedback 映射、files 记录复制、stash 不复制；
  - 工作区：复制保留 uploads/outputs/.git，**不复制 `opencode.json`（断言新 token ≠ 源 token）与 `.opencode/`**；超限 413；复制失败清理；
  - 作业：并发分叉 409（唯一索引）、轮询状态机、失败补偿（OC 会话删除、工作区清理）、`mark_stale_running`；
  - 降级：v2 capability → replay + `context_replay_pending=TRUE`；replay 后首轮发送注入历史（复用 `test_ai_chat_recall` 桩法）；
  - 路由：202/404/409/413 全码；`list_sessions` 血缘字段；源会话行/消息/撤销态零变化。
- **vitest**：store 轮询成功自动打开新会话、失败上抛、404 任务丢失、重复点击防护；`MessageBubble` 按钮渲染与禁用矩阵；血缘 chip 跳转。
- **E2E（Playwright，真实链路）**：
  1. **0-LLM 确定性用例**（`e2e/ai-full/session-fork.spec.ts` 之一）：DB 种一条 `kind='chat'`、`opencode_session_id=NULL`、带 3 条消息与临时工作区（含 `uploads/` 文件）的会话 → 打开 → 在 assistant 消息上分叉 → 断言 replay 模式：新会话自动打开、消息内容/顺序一致、工作区文件存在、`opencode.json` 是新 token、源会话消息数不变；finally 清理两会话 + 临时目录；
  2. **真实 OC 原生用例**（`@llm` 冒烟，同 spec）：UI 建会话发一条短提示（复用 smoke 的宽超时）→ 等回复 → 分叉 assistant → 断言 `mode=native`、新会话窗口一致、血缘 chip 可跳回源、源会话零变化；
  3. 守卫用例：流式中分叉按钮禁用/409；批子会话入口 409（DB 种子）。
  - 纪律：新用例先于实现 commit 跑红（用户测试要求），实现后全绿。
- **性能**：分叉总耗时以工作区复制为主 → 异步 + 预检上限；DB 复制走单事务 + `seq` 索引；轮询 1s，无长连接。

## 4. 风险与开放点

1. **继承消息的文件撤销**：OC 快照按项目/worktree 隔离（undo spec E8），新工作区没有源项目的旧快照；设计用「血缘 + 行创建时间早于 fork」把撤销预览降为 `fileCapability='none'`，但**不做文件还原**是一期明确取舍（上下文仍可原生回退）。
2. **崩溃残留**：工作区已复制、OC 会话已建而进程崩溃 → job 行留 `running`（启动钩子置 failed）；工作区/OC 空会话成为孤儿（可人工清理，不自动删——无法安全区分「已提交但没来得及更新 job」的极端窗口）。与批任务 TTL 遗留同类，文档化即可。
3. **磁盘增长**：每个分叉一份完整工作区；上限 env 兜底，长期需接入现有工作区配额/回收体系（`AI_WORKSPACE_QUOTA_MB/RETENTION_DAYS` 口径一致）。
4. **`permission_mode` 继承**：分叉继承源会话的 `ask|bypass`。同用户主动行为，按「会话设置随分叉延续」处理；若安全评审要求，改为强制 `ask` 只需一行（设为显式决策点）。
5. **子代理轨迹**：分叉内旧 stub 指向源会话子代理（只读可看）；若产品要求「分叉链接不指向源会话」，需要深拷贝子代理树 + 内容重写 + OC 子会话迁移（大工程，一期不做）。
6. **OC 漂移**：fork/move 端点为 `experimental` 面（move）；升级 OC 时用 capability + 条数核验兜底，失败自动 replay，不会阻塞主流程。
7. **整会话 fork 的尾部消息**：`copy_upper==最后可见行且无挂起撤销` 才用 no-body fork；若 OC 侧确有平台不可见的尾部消息（现有机制下仅挂起撤销一种来源，已被排除），会被一并复制——列为已知残余风险，配用例覆盖主路径。
8. **代理 30s**：端点已异步化；若未来把复制改为可取消/带进度，需要扩展 job 表 `progress` 字段与取消端点，不在一期。

## 5. 分期

| 期 | 内容 | 交付 |
| --- | --- | --- |
| P0 | 迁移 + `session_fork` 核心（plan/execute/映射/补偿）+ v1 客户端 fork/move + replay 降级 + 异步端点/轮询 + 血缘列表字段 | 后端可用（curl 可完成全流程） |
| P1 | 前端消息按钮 + 确认弹窗 + 轮询 + 自动打开新会话 + 血缘 chip + 分叉横幅 | 用户可用 |
| P2 | 侧栏分支图标、多标签页 `session.fork` 广播（复用 session_event_bus + SSE allow-list）、`/fork` 前端命令、预览端点（消息条数/工作区大小）、job progress | 体验补齐 |

关键文件清单：`server/migrations/2026_12_01_ai_chat_session_fork.py`、`server/app.py`（注册+stale 钩子）、`server/db_schema/core.py`（或 `ai_fork.py`）、`server/utils/session_fork.py`、`server/utils/workspace.py`（`fork_workspace`）、`server/utils/opencode_client.py`、`server/utils/runtime/{base,opencode_local,opencode_v2_local,stub}.py`、`server/routes/ai_chat.py`（2 个端点 + list_sessions JOIN）、`src/api/aiChat.ts`、`src/stores/aiChat.ts`、`src/components/ai-chat/MessageBubble.vue`、`src/views/ai-chat/AiChatView.vue`，以及对应 pytest/vitest/E2E。

## 6. 实施记录（2026-12-02）

落地范围：P0 + P1（P2 未做，保持设计原样）。

| 层 | 落点 |
| --- | --- |
| 迁移/基线 | `server/migrations/2026_12_01_ai_chat_session_fork.py`、`server/db_schema/core.py`（同源 DDL）、`server/app.py`（启动注册 + `mark_stale_running(30)`） |
| 核心 | `server/utils/session_fork.py`：`resolve_fork_boundary` / `build_message_id_map`（纯函数）、`plan_fork`、`start_fork`（202）、`execute_fork`（copying→forking→finalizing + 补偿）、复制/血缘/作业 SQL |
| 工作区 | `server/utils/workspace.py`：`fork_workspace` + `WorkspaceTooLarge`；根 `opencode.json` / 根 `.opencode/` 排除 |
| OC 能力 | `opencode_client.py` 加 `fork_session/move_session`；V2 两方法 `NotImplementedError`；`capabilities()['fork']` v1 True / v2 False；`StubClient` 内存版 |
| 路由 | `server/routes/ai_chat.py`：`POST /sessions/<sid>/fork`（202）、`GET /sessions/<sid>/fork-jobs/<jobId>`、`list_sessions` 血缘 JOIN |
| 撤销交互 | `server/utils/ai_revert.py`：撤销上下文带 `inherited`（继承行 `fileCapability='none'`，reason `fork-inherited-no-snapshot`） |
| 前端 | `src/api/aiChat.ts`（fork API + 类型）、`src/stores/aiChat.ts`（`forkJobs` + 1s 轮询 + 自动打开新会话）、`MessageBubble.vue`（分叉按钮）、`AiChatView.vue`（确认弹窗/分叉横幅/血缘 chip） |

验证（2026-12-02）：

- pytest：`test_session_fork.py`（18）+ `test_session_fork_routes.py`（12）全绿；回归 `test_ai_revert / test_routes_ai_chat / test_opencode_client_undo / test_opencode_client_v2 / test_runtime_stub / test_undo_migration` 共 221 全绿；workspace/runtime/session 相关 123 全绿；
- vitest：新增 `aiChat.fork.test.ts`（4）+ `MessageBubble.fork.test.ts`（3）全绿；全量 1706/1707（唯一失败为 `LogViewer.test.ts` 缓冲裁剪用例，单跑通过、与本次改动无关的既有 flake）；
- E2E（真实 dev 栈 + 真 OC :4096）：
  - `TC-FORK-01`（0-LLM）：种子会话 → 分叉 → `mode=replay`、新会话自动打开、血缘 chip、4 条消息、工作区文件复制、独立 `opencode.json`、源会话零改动；
  - `TC-FORK-02`（@llm）：真模型回合 → 分叉 → `mode=native`（OC fork + move 成功）、窗口一致、可继续输入。

实施偏差（相对设计稿）：

1. 工作区超限从「POST 同步 413」改为「worker 预检 → 作业 failed」，原因见 §2.3；
2. 作业行同时承担血源：`source_session_id` 删除时级联删作业（父会话删除后，分叉会话仍可独立存在，只是血缘 chip 不再显示）；
3. E2E 真模型从 `opencode/minimax-m3.1-flash-free`（已下线）改用 `opencode/deepseek-v4.1-flash-free`。

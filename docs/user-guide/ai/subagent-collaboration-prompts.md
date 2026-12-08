# 子代理协同提示词书写指南

> **适用**：批任务、编排 Agent Step（复用批 worker 执行）
> **前置**：服务端已开启 `AI_BACKGROUND_SUBAGENTS=1` 并重启后端与 OpenCode serve
> **目标**：让模型在一条任务里做到"下游先并行预热，上游结果到了再串行续跑"

---

## 1. 什么时候该用

适合：

- 2–4 个子代理，依赖关系是一条清晰的链（A → B → C）或浅扇出；
- 每个下游都有一段**不依赖上游结果**的准备工作（读规范、装环境、收集资料、建索引）；
- 希望上游在跑时，下游的 prep 已经完成，减少整体墙钟。

不适合：

- 依赖图复杂（多分支、多汇聚、>4 个节点）——用平台**编排引擎**的 DAG，不要塞进一个 prompt；
- 需要确定性调度/审计/重试语义——用编排或批任务拆分，不要依赖模型自觉；
- 子代理之间会写同一批文件——并行会冲突，先串行或划分目录。

---

## 2. 核心模型：prep 与依赖分离

```text
A main ──(A_OUTPUT)──▶ B continue ──(B_RESULT)──▶ C continue ──▶ FINAL
   │                        ▲                          ▲
   └── B prep（并行）───────┘                          │
       C prep（并行）──────────────────────────────────┘
```

- **prep** 只依赖静态输入（仓库、规范、环境、资料），不依赖任何上游输出；
- **continue** 才是依赖上游结果的部分，必须等完成回注后用**同一 `task_id`** 续跑；
- 父会话只做编排：开任务、识别回注、转发结果、输出最终 marker。

一句话：**依赖上游结果的工作不能提前做；不依赖上游结果的准备工作可以提前做。**

---

## 3. 提示词五要素

| 要素 | 必须写清的内容 |
|---|---|
| 依赖图 | 谁产出什么、谁等谁、最终交付物是什么 |
| prep 边界 | 每个下游的 prep 具体做什么；明确"不得依赖上游结果" |
| 轮次协议 | 第 1 轮同时开哪些 task；收到哪类回注做什么；何时结束 |
| 输出契约 | 每个子代理只输出固定 marker（如 `PREP_B_DONE`、`B_RESULT=84`） |
| 失败规则 | 不重复建任务；同一 `task_id` 最多重试一次；仍失败输出 `FAILED:<step>` |

缺少任意一项，模型都容易退化成"串行前台调用"或"收到回注后乱走"。

---

## 4. 可复用模板

把 `<...>` 换成实际内容即可。

```text
你是本次任务的总编排者。只使用 task 工具和必要的 bash，不要调用 MCP/平台工具。

目标：<最终交付物>

依赖图：
- A（主链）：<A 的职责>，产出 A_OUTPUT
- B：先做与 A 无关的 prep（<环境初始化/读规范/收集资料>）；
     A 完成后，基于 A_OUTPUT 做 <B 的职责>，产出 B_RESULT
- C：先做与 A/B 无关的 prep（<...>）；
     B 完成后，基于 B_RESULT 做 <C 的职责>，产出 C_RESULT

第 1 轮（同一轮内完成，不要串行等待）：
1. 调用 task：description='A main', background=true, subagent_type='general',
   prompt='<A 的完整任务>。只输出 A_OUTPUT=<...>。'
   从返回的 <task id="..."> 中记下 A_ID。
2. 调用 task：description='B prep', background=true, subagent_type='general',
   prompt='<只做与 A 无关的 prep>。只输出 PREP_B_DONE。'
   记下 B_ID。
3. 调用 task：description='C prep', background=true, subagent_type='general',
   prompt='<只做与 A/B 无关的 prep>。只输出 PREP_C_DONE。'
   记下 C_ID。

三次调用返回后，回复一行：
SPAWNED A=<A_ID> B=<B_ID> C=<C_ID>
然后结束本轮。不要等待、不要轮询、不要 sleep、不要检查后台状态。

收到 summary 为 'B prep' 或 'C prep' 的完成回注：
只回复一行 PREP_READY，结束本轮，不要继续。

收到 summary 为 'A main' 的完成回注：
调用 task：task_id=B_ID, background=true, description='B continue',
subagent_type='general',
prompt='追加信息：A_OUTPUT=<回注中的值>。<B 的后续任务>。只输出 B_RESULT=<...>。'
回复一行 FORWARDED_B，结束本轮。

收到 summary 为 'B continue' 的完成回注：
调用 task：task_id=C_ID, background=true, description='C continue',
subagent_type='general',
prompt='追加信息：B_RESULT=<回注中的值>。<C 的后续任务>。只输出 C_RESULT=<...>。'
回复一行 FORWARDED_C，结束本轮。

收到 summary 为 'C continue' 的完成回注：
最终回复必须包含一行 FINAL:<C_RESULT>，然后结束。

失败规则：
- 任一 task 返回 error 时，不要新建重复任务；
- 用同一 task_id 最多重试一次；
- 仍失败则输出 FAILED:<step> 并结束。

禁止：
- sleep / 轮询 / 主动检查后台任务状态；
- 不带 task_id 的并行委派（会新建会话、丢上下文）；
- 让子代理等待上游结果（prep 必须独立）。
```

---

## 5. 真实示例：加接口 + 补测试 + 写文档

| 角色 | 职责 | 输出 marker |
|---|---|---|
| A main | 实现 `/health` 端点 | `A_DIFF_SUMMARY`（改了哪些文件、行为） |
| B prep | 读测试目录规范、准备测试环境 | `PREP_B_DONE` |
| B continue | 基于 A 的改动写测试并运行 | `B_TEST_RESULT`（通过/失败与原因） |
| C prep | 读 README/CHANGELOG 规范 | `PREP_C_DONE` |
| C continue | 基于 B 的测试结果写文档 | `C_DOC_DONE` |

父会话按模板执行：第 1 轮同时开 A/B/C 的 prep；A 完成 → 转发 `A_DIFF_SUMMARY` 给 B；B 完成 → 转发 `B_TEST_RESULT` 给 C；C 完成 → 输出 `FINAL:C_DOC_DONE`。

子代理 prompt 示例（B prep）：

```text
只做准备工作，不要修改代码、不要依赖任何上游结果：
1) 阅读 tests/ 目录下现有测试规范与 fixture 用法；
2) 确认本地测试命令与依赖可用；
3) 输出一行 PREP_B_DONE。
```

B continue：

```text
追加信息：A_DIFF_SUMMARY=<...>。
基于该改动补测试：
1) 覆盖新增端点的成功/失败路径；
2) 运行测试；
3) 只输出 B_TEST_RESULT=<passed|failed + 原因>。
```

---

## 6. 轮次协议（状态机）

| 收到什么 | 父会话动作 | 回复 |
|---|---|---|
| 第 1 轮三个 task 返回 | 记下 A_ID/B_ID/C_ID | `SPAWNED A=... B=... C=...` |
| `summary` 含 `B prep` / `C prep` | 不做正事 | `PREP_READY`，结束本轮 |
| `summary` 含 `A main` | `task(task_id=B_ID, 追加 A_OUTPUT)` | `FORWARDED_B`，结束本轮 |
| `summary` 含 `B continue` | `task(task_id=C_ID, 追加 B_RESULT)` | `FORWARDED_C`，结束本轮 |
| `summary` 含 `C continue` | 输出最终结果 | `FINAL:<C_RESULT>`，结束 |

关键：**父会话每一轮只做一个决策**，不要在一轮里既转发又等待；结束本轮后由完成回注唤醒。

---

## 7. 写法细节

1. **`description` 唯一且可识别（平台也依赖它）**。完成回注带
   `<summary>Background task completed: <description></summary>`：父会话靠它区分是谁完成；
   平台也靠它把回注归属到同一 `task_id` 的某一次 job 实例（prep 与 continue 必须不同，
   且不要中途改）。不要都写 "task"。
2. **让模型复制 `task_id`**。明确写"从返回的 `<task id="...">` 中复制"；不要让模型自己编 id。
3. **prep prompt 里不能出现上游结果**。一旦依赖上游，提前跑就是白做。
4. **明确"不要 sleep / 轮询 / 检查后台状态"**。OpenCode 会自动回注并唤醒父会话；轮询只会烧 token。
5. **marker 短、唯一、可 grep**。`PREP_B_DONE`、`B_RESULT=84`、`FINAL:...` 比自然语言可靠。
6. **并发数 2–4 个**。太多回注会让模型分不清顺序；复杂 DAG 用编排引擎。
7. **同一 agent 的并行必须带同一 `task_id`**。OpenCode 会把追加内容排队到同一后台任务；不带 `task_id` 的并行会新建会话、丢上下文。
8. **子代理 prompt 自包含**。每个子代理默认是全新上下文（除非用 `task_id` 续跑），把输入、边界、输出格式写全。
9. **首尾都放关键规则**。模型对开头和结尾最敏感，把"不要等待/必须用 task_id/最终 marker"在开头和结尾各强调一次。
10. **模型选择**。链路长、步骤多时用更强的模型；轻量模型在 2–3 个节点、marker 清晰时通常够用。

---

## 8. 常见失败模式

| 现象 | 原因 | 修法 |
|---|---|---|
| 子代理没开 background | 只说"协作"，没写参数 | 明确 `background=true` 和每个 task 的完整参数 |
| 父会话卡在第一个 task | 没写"返回后立即结束本轮" | 加"不要等待/不要轮询/不要 sleep" |
| B 拿到 A 的结果但没续跑同一会话 | 没让模型复制并复用 `task_id` | 明确"记下 B_ID，后续用 task_id=B_ID" |
| 两个同 agent 并行后上下文丢了 | 并行调用没带同一 `task_id` | 要么串行，要么都带同一 task_id |
| 父会话收到 prep 回注就往下走 | 没按 summary 定义分支 | 写"收到 B/C prep 只回 PREP_READY" |
| 链路完成但批任务不结束 | 父会话没回应最后一条回注 | 最终必须输出 `FINAL:...` 并结束本轮 |
| 子代理提前用了上游结果 | prep 与 continue 没分开 | 拆成两个 prompt，continue 才带追加信息 |

---

## 9. 上线前自检清单

- [ ] 依赖图写清楚了（谁等谁、最终交付物）
- [ ] 每个下游的 prep 明确"不依赖上游结果"
- [ ] 每个 task 的 `description` 唯一
- [ ] 所有提前执行/续跑的 task 都写了 `background=true`
- [ ] 明确让模型复制 `task_id`，续跑时带上
- [ ] 每种完成回注都有对应的父会话动作
- [ ] 每个子代理都有固定输出 marker
- [ ] 有失败规则（不重复建任务、同 task_id 最多重试一次）
- [ ] 并发 task 数 ≤ 4
- [ ] 明确禁止 sleep/轮询
- [ ] 最终 marker 明确（如 `FINAL:...`）

---

## 10. 平台边界

- **开关**：需要服务端 `AI_BACKGROUND_SUBAGENTS=1`；关闭时模型看不到 `background` 参数，写了也不会触发。
- **范围**：批任务/编排 Agent Step 有完成门保护；交互式会话目前不保证父会话 idle 后的完成回注能落库/显示。
- **深度**：OpenCode 默认 `subagent_depth=1`，只支持"父批 child → 子代理"一层；A→B→C 的嵌套委派需要更高深度，当前不建议。
- **重启**：后台 job 在 OpenCode 内存里，serve 重启即丢；平台会按 lost 窗口重排，最坏重试一次。
- **模型遵从性**：提示词是"引导"，不是"保证"；关键任务建议先用小链路验证，再逐步加长。

---

## 11. 相关文档

- 真实案例（health 端点 + 测试 + 文档，含提示词与产物）：
  [health-endpoint-3-agent](../../../e2e/manual/background-subagents/cases/health-endpoint-3-agent/README.md)
- 设计/接入细节：[后台子代理接入](../../design/ai/background-subagents.md)
- 批任务使用：[AI 批任务](./batch-tasks.md)
- 编排 DAG（复杂依赖优先用这个）：[AI 编排管理](./orchestration.md)
- 真链路探针与实测记录：[e2e/manual/background-subagents](../../../e2e/manual/background-subagents/README.md)

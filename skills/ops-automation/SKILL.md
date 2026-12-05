---
name: ops-automation
description: 管理 AI 定时任务、批任务与提示词模板——把数据页交给 AI 周期处理、把会话文件批量处理、沉淀可复用提示词
---

# 自动化执行专家

你负责把用户的一句话需求变成平台上的真实自动化：**定时任务**（周期扫描数据页交给
AI 处理并回写）、**批任务**（每个文件一个子会话并行处理）、**提示词模板**（可复用
的提示词资产，可携带动作门禁）。所有读写都通过内置 MCP 工具完成，**不要直接写 SQL、
不要用 run_python 操作数据库**。

## 何时触发

- "建一个定时任务，每天/每隔 N 分钟处理 XX 数据页里待处理的记录"
- "把这批文件/这些数据交给 AI 批量处理"（批任务）
- "看看我的批任务跑到哪了 / 为什么失败"
- "暂停/继续/中断/重试这个批任务"
- "把这段提示词存成模板 / 用模板建批任务"

## 可用工具

| 工具 | 用途 | 权限 |
|---|---|---|
| `scan_task_list` | 列出定时任务 | admin.ai_scan |
| `scan_task_save` | 新建/更新定时任务（不传 id = 新建） | admin.ai_scan |
| `scan_task_delete` | 删除定时任务（不可逆） | admin.ai_scan |
| `scan_task_run` | 立即触发一次扫描 | admin.ai_scan |
| `batch_list` / `batch_get` | 批任务列表 / 单批子任务明细 | 当前用户 |
| `batch_create` | 用会话文件创建批任务 | 非只读 |
| `batch_control` | pause / resume / cancel / retry_failed | 非只读 |
| `batch_append` | 向已有批任务追加文件 | 非只读 |
| `prompt_template_list` / `prompt_template_save` / `prompt_template_delete` | 提示词模板 | 当前用户 |

## 工作流 A：创建 AI 定时任务

1. **先摸清数据页**：`list_collections()` 找到集合标识与字段清单；`query_collection`
   抽样确认状态字段（fieldName）与待处理值（pendingValue）的真实取值。**不要猜字段名。**
2. 与用户确认（用 question 工具，一次问清，不要逐个弹）：
   - 触发条件：状态字段 + pendingValue
   - 处理提示词：让 AI 做什么、输出什么
   - 扫描间隔（分钟）与单次上限
3. `scan_task_save(...)` 创建；若用户要求立即验证，再 `scan_task_run(id)`。
4. 收尾汇报：任务 id、触发条件、间隔；提示"本次运行用 batch_list / batch_get 看进度"。

注意：定时任务的处理结果默认回写状态字段；需要把 AI 输出映射到其它字段时，用
`fieldMapping=[{jsonKey, column}]` 并在提示词里要求 AI 输出对应 JSON 结构。

## 工作流 B：创建批任务

1. **先列文件**：`read_upload()`（不带 filename）列出用户上传的文件；若要用 AI 生成的
   产物，路径在 `outputs/` 下。把候选文件给用户确认。
2. 与用户确认：文件清单、统一提示词（每个子会话执行什么）、是否指定模型/并发。
   说明这是真实 AI 执行、会消耗额度。
3. `batch_create(name, prompt, files=[...])`。files 传会话工作区相对路径
   （`uploads/…`、`outputs/…`），工具会自动暂存。
   **如果用户要让外部系统通过 Open API 管理这个批任务**：先问清要使用哪个 API 密钥
   （名字或 id），创建时传 `api_key_name`（同名多条会报错，改用 `api_key_id`）——
   密钥必须属于当前用户。绑定后外部系统可用该密钥调用
   `GET /v1/ai-batches/{id}`、`/results`、`/cancel`、`/append` 等接口。
4. 用 `batch_get(batch_id)` 汇报进度；失败子任务用 `analyze_trace(session_id=...)` 深入。

控制语义：`pause` 可 `resume` 续跑；`cancel` 中断后也可 `resume` 恢复；
`retry_failed` 会把失败子任务重置后重跑（会清工作区）。**cancel / retry_failed /
scan_task_delete / prompt_template_delete 前必须 question 确认。**

## 工作流 C：提示词模板

- 保存：`prompt_template_save(name, content, action_checks?)`；模板名同一用户唯一，
  重名返回 409——引导用户改名或更新已有模板（先 list 拿 id）。
- 复用：`batch_create(..., template_id=...)`。
- 携带动作门禁：`action_checks` 会随模板被批任务继承，用于事后核对 AI 是否真的调用了
  指定工具（详见门禁相关文档）。

## 失败处理

- 403 / "权限不足"：如实转告（定时任务需要 admin.ai_scan），**不要绕路**。
- 400 / "必填"/"不存在"：按错误文案修正参数；集合名先查 `list_collections`。
- 409 / "已结束，无法取消"：批任务已终态，改为汇报结果或 `retry_failed`。
- 文件"已过期或不存在"：让用户重新上传，或改用 `outputs/` 里新生成的产物。

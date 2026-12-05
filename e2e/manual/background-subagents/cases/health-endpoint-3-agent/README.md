# 案例：health 端点（3 子代理串行依赖 + 并行预热）

> 2026-12-05 真链路实测通过。用作以后写同类协同提示词的参考模板。

## 场景

在一个空的批任务工作区里交付最小 `/health` 能力：

- **A main**：实现 `app/health.py` + `app/main.py`
- **B**：先并行准备测试环境（prep），A 完成后补 `tests/test_health.py` 并运行
- **C**：先并行准备文档大纲（prep），B 完成后写 `README.md`

依赖关系：A → B → C；B/C 的 prep 与上游结果无关，所以在第 1 轮同时启动。

## 文件

| 文件 | 说明 |
|---|---|
| [parent-prompt.md](./parent-prompt.md) | 父会话（总编排者）的完整提示词 |
| [subagent-prompts.md](./subagent-prompts.md) | A/B/C 五个 task 的完整子代理提示词 |
| [input/repo_spec.txt](./input/repo_spec.txt) | 上传给批任务的输入规格 |
| [artifact/](./artifact/) | 本次真实运行产出的代码/测试/README/大纲 |
| [observed-run.md](./observed-run.md) | 实测轨迹、时间、校验结果与事件 |

## 实测结果

- 模型：`opencode-go/claude-haiku-5-5`
- 批任务状态：`completed`（约 53s）
- 5 个后台 task：`A main / B prep / B continue / C prep / C continue`
- 最终父会话输出：`FINAL:C_DOC_DONE`
- 产物校验：
  - `health()` → `{'status': 'ok', 'version': '1.0'}`
  - `python -m app.main` → `{"status": "ok", "version": "1.0"}`
  - `python -m unittest discover -s tests -v` → 3 tests OK
- 无 `premature_finish / background_timeout / background_lost`

## 复用方法

1. 复制 `parent-prompt.md`，替换目标、依赖图、各 task 的 prompt 和 marker。
2. 必须保留：
   - 每个 task 的 `description` 唯一（prep 与 continue 必须不同）；
   - 提前执行/续跑的 task 都带 `background=true`；
   - 明确让模型复制 `task_id`，续跑时带上；
   - 按回注 `summary` 分派动作；
   - 最终 marker（如 `FINAL:...`）；
   - 失败规则（不重复建任务、同 task_id 最多重试一次）。
3. 先用 2–3 个节点的小链路验证模型遵从性，再加长。

## 关键教训

- **`description` 是平台归属同一 `task_id` 多次 job 的唯一稳定标识**。本次真实运行中，
  B prep 的完成回注在 B continue 启动**之后**才到达；只按 id + 顺序会把 B continue
  误判成已完成，批任务提前收口并 abort。修复后按回注 `<summary>` 的 description
  匹配到具体 task part 实例。
- 父会话可能在 prep 回注到达前就续跑（只要它已经拿到 `task_id`），这是正常的；
  提示词和平台都要能处理这种乱序。
- 模型可能写错 marker（本次出现过 `FFORWARDED_C`），但最终 `FINAL:C_DOC_DONE`
  和产物校验通过；关键判据以产物与最终 marker 为准。
- 子代理复用同一会话时，prep 与 continue 的 description 不能相同；否则旧回注
  无法与新 job 区分。

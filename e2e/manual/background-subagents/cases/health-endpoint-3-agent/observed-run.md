# 实测轨迹（2026-12-05）

- 模型：`opencode-go/claude-haiku-5-5`
- 隔离栈：测试库 `casemanage_test` + 后端 3014 + OpenCode serve 4199（`--pure`）
- 批任务：`cfae982a-46bf-4e3d-8c7b-eb725e8ad329`
- 开关：`AI_BACKGROUND_SUBAGENTS=1`
- 状态：`running` → `completed`（约 52.8s）

## 后台 task（全部 `background=true`）

| description | child session | 结果 |
|---|---|---|
| A main | `ses_db9c1c6c9ffezHDikXpHW18SV3` | `A_DIFF_SUMMARY=新增 app/__init__.py、app/health.py、app/main.py；health() 返回 {"status":"ok","version":"1.0"}；python -m app.main 已验证输出` |
| B prep | `ses_db9c1c4afffeMoIKFqj0C5yQuO` | `PREP_B_DONE` |
| B continue | 同上（复用 task_id） | `B_TEST_RESULT=passed` |
| C prep | `ses_db9c1c2a8ffeQvBvx0tmnG2x6f` | `PREP_C_DONE` |
| C continue | 同上（复用 task_id） | `C_DOC_DONE` |

## 父会话关键回合

```text
SPAWNED A=ses_db9c1c6c9ffe… B=ses_db9c1c4afffe… C=ses_db9c1c2a8ffe…
PREP_READY
PREP_READY
FFORWARDED_C        ← 模型拼写错误（少了一个 O），不影响后续
FINAL:C_DOC_DONE
```

## 产物校验（在批任务工作区执行）

```text
$ python -c "from app.health import health; print(health())"
{'status': 'ok', 'version': '1.0'}

$ python -m app.main
{"status": "ok", "version": "1.0"}

$ python -m unittest discover -s tests -v
test_health_returns_expected_fields ... ok
test_render_health_json_is_parseable ... ok
test_render_health_json_matches_health ... ok
Ran 3 tests ... OK
```

## 批事件

未出现 `child.premature_finish`、`child.background_timeout`、
`child.background_lost`。

## 本次发现并修复的平台 bug

第一次运行（同一案例、同一模型）在 B continue 还在写测试时就把批任务标成
`completed` 并 abort，C continue 从未启动。

根因：

1. B prep 和 B continue 复用同一个子会话 id（`task_id` 复用），所以
   `jobId`/`sessionId` 相同；
2. B prep 的完成回注在 B continue 启动**之后**才到达父会话；
3. 平台只按 id + 消息顺序判断，旧 prep 回注把新起的 B continue 实例关闭了，
   完成门误以为所有 job 已收口。

修复：`_background_job_state` 为每个 task part 记录实例（start_idx +
description），终态回注按 `<summary>Background task completed: <description>`
匹配到具体实例；旧回注只能关闭同 description 的旧实例。新增
`test_background_state_old_injection_arrives_after_new_instance` 锁住该乱序。

教训：**prep 与 continue 的 `description` 必须不同**，且不要中途改；它是平台
归属同一 `task_id` 多次 job 回注的唯一稳定标识。

# 后台子代理真链路探针

验证 `task(background=true)` 在批任务里跨父回合存活时，平台不提前 completed、
不误 abort，最终能收到回注并产出结果。

## 前置

- 独立测试库 `casemanage_test`（已有规范用户 `user-admin`）。
- 独立的 OC serve 端口（示例 4197）与后端端口（示例 3012），不要用正在用的
  3002/4096 栈。
- OC 1.19.3 二进制；模型 `opencode-go/deepseek-v4.1-flash` 可用。
- 后端 env 至少：

```text
DB_NAME=casemanage_test
FLASK_PORT=3012
OPENCODE_BASE_URL=http://127.0.0.1:4197
OPENCODE_AUTOSTART=0
AI_BACKGROUND_SUBAGENTS=1
AI_BATCH_BACKGROUND_WAIT_SEC=120
AI_BATCH_BACKGROUND_LOST_SEC=30
AI_BATCH_MAX_AUTO_RETRY=0
AI_WORKSPACE_ROOT=<临时目录>
AI_CHAT_WORKSPACE_ROOT=<临时目录>
AI_WORKSPACE_QUOTA_MB=0
AI_WORKSPACE_RETENTION_DAYS=0
```

OC serve 启动时带 `OPENCODE_EXPERIMENTAL_BACKGROUND_SUBAGENTS=true`，建议
`--pure` 避免平台插件干扰。

## 步骤

1. 起独立 OC serve 与后端，等 `/app` 与 `/ai/chat/batches` 可访问。
2. 用 `auth.create_token({'id':'user-admin','username':'admin','role':'admin'})`
   生成 JWT（与后端同一 `JWT_SECRET`）。
3. `POST /ai/chat/batches/staging/upload` 上传一个占位文件，拿到
   `{name, path}`。
4. `POST /ai/chat/batches` 创建单文件批任务，prompt 要求：
   - 立即 `task(background=true, subagent_type='general', prompt='sleep 12 && echo BG_PREP_DONE')`；
   - 返回后只回复 `SPAWNED` 并结束本轮；
   - 收到完成回注后最终回复 `FINAL:BG_PREP_DONE`。
5. 每 2s 轮询 `GET /ai/chat/batches/<id>` 与
   `GET /ai/chat/sessions/<sid>/messages`，同时直连 OC
   `GET /session/<ocid>/message` 检查 task part 的
   `state.metadata.background === true`。
6. 读 `GET /ai/chat/batches/<id>/events` 检查事件。

## 通过判据

- `spawned=true`：child 消息里出现 `SPAWNED`。
- `running_after_spawn=true`：出现 `SPAWNED` 后、`FINAL` 前，child 仍为
  `running`（完成门在等后台 job）。
- `bg_meta=true`：OC 原始消息里的 task part 带 `background: true`。
- `final=true`：最终消息包含 `FINAL:BG_PREP_DONE`。
- `status=completed`。
- 事件里没有 `child.premature_finish`、`child.background_timeout`、
  `child.background_lost`。

## 2026-12-05 实测

```text
stack ready
staged {'name': 'probe.txt', 'path': 'batch-staging/user-admin/.../probe.txt'}
batch a5e68a1e-41cc-4941-9b70-0d96b9ac906c
[  2.1s] status=running
[ 43.2s] status=completed
summary: {"spawned": true, "running_after_spawn": true, "final": true,
          "bg_meta": true, "status": "completed", "bad_events": [],
          "final_text": "\n\nSPAWNED\nFINAL:BG_PREP_DONE"}
```

## 清理

探针结束后 `DELETE /ai/chat/batches/<id>`，终止后端与 OC serve，删除临时
工作区根。测试库到期可直接重建。

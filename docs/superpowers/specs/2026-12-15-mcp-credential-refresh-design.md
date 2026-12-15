# 外部 MCP 请求头凭据托管（自动刷新）设计

- 日期：2026-12-15
- 分支：`feat/mcp-credential-refresh`
- 范围：外部（remote）MCP 服务把「会过期的请求头凭据」交给平台托管：AI 在会话里
  遇到鉴权失败可以自己调工具刷新并重试；平台另有回合前对齐与定时兜底。

## 1. 问题

线上外部 MCP 的配置是静态的：`ai_mcp_servers` 行 → 会话创建时快照进工作区
`opencode.json`（6 处写点，**存量工作区从不改写**）→ OpenCode 按目录缓存 MCP 状态与
Config（`InstanceState` / `ScopedCache`，改文件不生效）。个人 MCP 的请求头凭据（如
`Authorization: Bearer …`）会过期，过期后模型调用该服务的工具只会拿到上游的 401
错误文本，没有任何自愈路径。

## 2. OpenCode 1.19.3 实测约束（探针 `e2e/manual/mcp-credential-probe/`，12/12）

| 结论 | 含义 |
|---|---|
| 改 `opencode.json` 不影响运行中的实例 | 持久化 ≠ 生效 |
| `POST /mcp?directory=<ws>` 运行时新增/替换并立即连接 | 热生效的正路；会关闭旧客户端 |
| 同一 LLM 请求内推送 → 该步后续调用得到 `Not connected` | **推送只允许在回合边界或工具调用内**；定时兜底绝不可推 |
| 模型能看到上游 401 的错误体文本，看不到状态码 | 模型只能按文案判断（「鉴权失败/过期」），工具描述按此写 |
| 连接期 401 在 `oauth` 缺省时表现为 `needs_auth` | 托管服务的条目必须显式写 `oauth: false` → 连接失败表现为 `failed` |
| 工具在每步开始时解析 | 连接失败的服务的工具不在当步工具列表里，工具调用内的推送下一步才可见 |

## 3. 数据模型

`ai_mcp_servers.credential JSONB NOT NULL DEFAULT '{}'`（迁移
`2026_12_15_mcp_server_credential`，`init_db` 幂等补列）：

```jsonc
{
  "header": "Authorization",          // headers 里会过期的键（大小写不敏感）
  "prefix": "Bearer ",                // 写入前缀；脚本只输出裸值
  "refresh": {
    "type": "command",
    "command": ["python", "refresh.py"], // argv，不经 shell
    "cwd": null, "timeoutSec": 60,
    "extract": "trim" | "last_line" | "json:data.token"
  },
  "trigger": "probe" | "expire" | "always",
  "ttlMinutes": 60,                   // trigger=expire 必填
  "autoRefresh": { "enabled": false, "intervalMinutes": 10, "leadMinutes": 5 },
  // 平台维护的运行态（前端不提交，后端按 header 相同合并保留）：
  "expiresAt": null, "version": 0, "lastRefreshAt": null, "lastRefreshBy": null,
  "lastStatus": null, "lastError": null, "lastCheckAt": null
}
```

- **新值写回 `headers` 本身**：6 处写 `opencode.json` 的代码一行不动，用的永远是当前值。
- 每次值变化 `version` +1；值相同不升版本（`unchanged`）。
- 摘要/错误/日志一律只出现脱敏值（`mask_secret` = `****` + 末 4 位）。脚本 stdout 是
  密钥：不落日志；失败信息只含退出码 + stderr 尾巴。
- 校验（`normalize_credential`）：仅 remote；header `^[A-Za-z0-9-]{1,100}$`；
  command 为非空 argv 数组；timeoutSec 1–300；intervalMinutes 1–1440；lead < ttl。

## 4. 三条触发路径

| 路径 | 入口 | 是否推送会话 | 说明 |
|---|---|---|---|
| 模型自愈 | 内置工具 `mcp_credential_refresh(server)` | **是**（工具调用内，合规） | 脚本 → 写库 → 改写工作区文件 + 推给本会话；冷却窗口内不重复跑脚本但仍推当前值 |
| 手动 / 测试脚本 | `POST /ai/mcp-servers/<id>/credential/refresh` | 否 | 管理界面「刷新」（force）/「测试脚本」（dryRun 不落库） |
| 定时兜底 | `mcp_credential_scheduler`（复用 scan scheduler 骨架） | 否 | 每 tick 1 分钟 + DB 租约；只更新库，会话在下一回合开始时对齐 |
| 回合前对齐 | `ensure_session_mcp_fresh`（交互 `send_message` + 批 `_run_one`） | 是（回合边界） | 只动工作区里已有的托管服务；库与文件不一致即成对改文件 + 推送；失败只记日志 |

刷新服务 `refresh_credential` 返回 `status`：`refreshed | unchanged | cooldown
| dry-run`；`force` 跳过 60s 冷却；每服务一把锁（等锁上限 = 脚本超时 + 10s）。

**送达顺序**（模型自愈）：调用工具 → 脚本 → 写库 → 改工作区 `opencode.json` → `POST /mcp`
推送（OC 立即用新头重连）→ 工具返回「本会话已重连成功，请在下一步重试刚才的工具」。
同批并行调用里的该服务调用仍会失败（连接刚被替换），`next` 里已向模型说明。

## 5. 接口与工具

- 管理端点：`POST /ai/mcp-servers/<id>/credential/refresh`
  body `{dryRun?, force?, source?: 'user'|'llm', sessionId?}`，`require_permission('admin.ai_settings')`；
  400（参数/脚本失败/未托管）、404（不存在）。
- 内部转发白名单（`ai_admin_internal`）：`POST ^/ai/mcp-servers/<seg>/credential/refresh$`；
  显式拒绝 `/ai/mcp-servers/internal*`。
- 内置 MCP 工具 `mcp_credential_refresh`（group=ops, access=write，`_TOOLS` 71 / 可见 70）：
  拒绝内置 `check-manage`；未配置托管给出指引；只回脱敏值与下一步提示。
- `mcp_server_list` 给模型的 `credential` 摘要：header / trigger / version / expiresAt /
  lastStatus / lastRefreshAt / lastRefreshBy / lastError / autoRefresh（**无值、无脚本命令**）。
- 触发方式与定时判定（`needs_refresh`）：`expire` 无过期时间或进入提前量 → 刷；`always` 每次
  检查都跑；`probe` 先做一次 MCP `initialize` 探测，**只有 401/403 才刷**。
- 探测安全：`probe_target_allowed` 只允许 http/https、禁止 userinfo、解析后拒绝
  loopback/private/link-local/reserved（`AI_MCP_PROBE_ALLOW_PRIVATE=1` 可放行），不跟随
  重定向；本机/内网地址的 `probe` 会得到 `error:…`（跳过，不跑脚本）——界面已提示改选
  `expire` / `always`。推送安全：`push_target_allowed` 只允许回环地址（OC 在本机）。

## 6. 前端

`McpServersCard.vue`：
- 表格新增「凭据」列：托管标签 + `v{version}` + 上次刷新失败标记 + 「刷新」（force）；
  未托管显示 `—`。
- 编辑弹窗（仅 remote）嵌入 `McpCredentialSection.vue`：开关、凭据请求头、值前缀、刷新
  脚本（每行一个参数）、工作目录、超时、取值方式（trim / 最后一行 / JSON 路径）、触发方式、
  （expire 时）有效期、自动刷新 + 检查间隔 + 提前量，底部安全提示。
- 弹窗底部「测试脚本」（已保存且托管启用时）：先保存当前表单，再 dryRun 试跑，提示里
  只有脱敏值。
- 组件只回传配置键（运行态由后端按 header 合并）；`{}` = 取消托管。

## 7. 测试与证据

- 后端单测：`test_mcp_credentials.py`（63）、`test_mcp_credential_turn_hooks.py`（4）、
  `test_mcp_credential_scheduler.py`（9）、`test_routes_mcp_credential.py`（8）、
  `test_ai_admin_internal.py`（+4）；全量 3510 passed / 104 skipped。
- mcp-server：253 passed / 9 skipped（含 registry 71、sync 70×4）。
- 前端：vitest 198 文件 / 1777 用例；vue-tsc 0。
- OC 探针：`e2e/manual/mcp-credential-probe/probe.py` 12/12（S1–S6）。
- 真实链路 E2E：`e2e/ai-full/ai-mcp-credential.spec.ts` 3 passed（1.5–1.9m，不烧 LLM）：
  1. 自愈全链路（401 → failed → 工具 → 真脚本 → 库/文件/OC 三处一致 → 冷却复推 →
     dry-run → 护栏 → 失败不含密钥）；
  2. 管理界面（托管标签/版本、刷新、编辑弹窗、测试脚本；截图
     `e2e/screenshots/ai-full/mcp-credential-{list,dialog}.png`）；
  3. 定时兜底（调度器改库且不触碰运行中会话的工作区）。

## 8. 已知边界

- OpenCode 2 适配层不支持 `push_mcp`（抛 `RuntimeCapabilityError`）；对齐/推送会降级为只改
  工作区文件，下一回合生效（符合「文件 + 推送成对」的降级语义）。
- 定时兜底的 `probe` 对不可达/非公网目标不跑脚本（安全限制），需选 `expire`/`always`。
- 冷却窗口 60 秒内模型重复触发不会重跑脚本（但每次都重连）。
- 刷新脚本是管理员配置的本机命令：平台按配置信任它，不做沙箱。

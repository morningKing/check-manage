# OpenCode `/event` 监听器泄漏修复方案

> 问题现象：生产 `opencode serve` 反复出现
> `Possible EventTarget memory leak detected. 11 event listeners added to [M$]`
>
> 修复提交：`8c278f23`（合入 `main`，未推送）
> 涉及模块：AI 对话 SSE、后台持久化 listener、客服公开 SSE、OpenCode 客户端取消能力

---

## 1. 现象与影响

`opencode serve` 是单进程运行时；平台侧每条 `GET /event?directory=<工作区>` 订阅都会在 OpenCode 内部 EventTarget 上注册监听器，Node 默认监听器上限为 10。超过后会出现 `MaxListenersExceededWarning`，并可能伴随事件分发变慢、对话流式内容丢失或 SSE 连接异常。

平台侧 AI 会话的 SSE、后台 listener、客服 SSE 均会订阅 OpenCode `/event`，生产并发使用时监听器数量容易被放大到 10 以上。

---

## 2. 根因分析

### 2.1 聊天 SSE 300s 收流后未关闭上游

旧实现 `server/routes/ai_chat.py` 中每条聊天 SSE 都会启动独立 `sse-pump-*` 线程：

```text
浏览器 EventSource
  → Flask sse_events
    → sse-pump 线程 → OpenCode /event?directory=<工作区>
```

原逻辑：

1. 每条 SSE 有 `SSE_MAX_LIFETIME_SEC=300s` 寿命，到期后主 generator 直接 `return`；
2. `finally` 只释放 `sse_guard` 槽位、注销 `session_event_bus`，**没有停止 `sse-pump` 线程，也没有关闭上游 HTTP response**；
3. OpenCode 目录级 `/event` 在 `server.connected` 后可能长时间静默（心跳不可依赖）；旧 pump 在事件/心跳持续时读超时不会触发，且收流本身不取消上游，旧 pump 线程、无界队列与 `/event` 连接会残留；
4. 浏览器 EventSource 在 300s 后自动重连，新建一条 `/event`；旧连接继续残留；
5. 单个页签每隔 5 分钟就可能多残留一条监听器/线程，久而久之达到 11 条触发警告。

### 2.2 多重消费者各自打开 `/event`

修复前同一会话工作区可能同时存在多条上游订阅：

- 浏览器聊天 SSE：每个页签一条；
- 后台持久化 listener：每个进行中的交互回合一条（`chat_persist.ensure_listener`）；
- 客服公开 SSE：`routes/kefu_public.py` 每位访问者一条；
- 批任务子会话被浏览器打开查看时也走聊天 SSE。

同一会话一个页签就是 2 条（SSE + listener），多页签/多用户叠加后很快超过 10 条。

### 2.3 客服 SSE 没有生命周期与取消

`kefu_public.events` 之前直接：

```python
for evt in client.subscribe_events(directory=sess[4]):
```

没有心跳 ping、没有最大寿命、没有 `read_timeout`、没有上游取消；访客标签关闭/断网或长期停留都可能留下长期 `/event` 订阅。

---

## 3. 修复方案

### 3.1 新增共享事件 Hub：`server/utils/opencode_event_hub.py`

核心目标：**同一工作区只保持一条 OpenCode `/event` 上游订阅**，所有消费者共享扇出。

```text
                       ┌─ chat SSE 页签 A ─┐
浏览器聊天 SSE ────────┤                   │
后台持久化 listener ───┼─ Hub（每工作区 1 条）──→ OpenCode /event?directory=...
客服公开 SSE ──────────┤                   │
批子会话查看 SSE ──────┴─ 各自 Queue      │
```

实现要点：

| 能力 | 实现 |
|---|---|
| 订阅共享 | 按 `(runtime client 栈, base_url, 规范化工作区目录)` 去重；生产 V1/V2 按客户端类型和 base_url 生成稳定 key，测试替身按对象身份隔离 |
| 扇出 | Hub 上游线程读取事件，复制到所有订阅者的独立 `queue.Queue` |
| 引用计数 | 每个订阅者 `HubSubscription.close()` 从订阅表移除；最后一个离开时触发上游关闭 |
| 主动取消 | 最后一个订阅者关闭时：置 `stop_event`，强制打断底层 socket 读（Windows `_real_close` / POSIX `shutdown`），再异步 `close()` response；读线程立即退出并释放上游连接 |
| 结束语义 | 上游 EOF/异常结束向所有订阅队列投递 `None`；迭代订阅者（如 listener）在异常退出时收到原始异常用于日志取证 |
| 超时 | 上游读超时由 `OPENCODE_EVENT_HUB_READ_TIMEOUT` 控制，默认 1800s（兼容后台 listener 30 分钟静默工具调用窗口）；旧 `AI_SSE_UPSTREAM_READ_TIMEOUT` 可作兼容回退 |

> 注：`resp.close()` 在 Windows/Python 下若另一个线程正在读 socket，会被 `BufferedReader` 读锁卡到上游读超时（默认 1800s）；Hub 必须先直接关闭底层 socket（Windows `_real_close()` / POSIX `shutdown()`）打断阻塞读，再异步 `close()` 兜底。仅调用 `resp.close()` 会在 SSE 收流后残留线程、TCP 连接与 OpenCode `/event` listener（见 §9）。

### 3.2 聊天 SSE 接入 Hub

`server/routes/ai_chat.py`：

- 删除 `_pump_upstream_events` 线程实现；
- `sse_events()` 直接向 Hub 注册订阅，并将 Hub 队列作为 SSE 主流队列；
- 保留平台事件总线 `session_event_bus` 的 `sse-bus` 转发线程，与 Hub 事件汇入同一队列；
- 在 `generate()` 的 `finally` 中调用 `hub_sub.close()`，保证：
  - 300s 寿命到期收流；
  - 浏览器断连 `GeneratorExit`；
  - 异常退出；
  - 正常上游结束
  都会取消本订阅，最后一个订阅者离开时立即关闭上游 `/event`；
- 原有 SSE 限制继续生效：
  - 并发槽位 `sse_guard`：默认 48（`BACKEND_THREADS - 16`）；
  - 心跳 ping：`SSE_PING_SEC` 默认 15s；
  - 单连接寿命：`AI_SSE_MAX_LIFETIME_SEC` 默认 300s。

### 3.3 后台持久化 listener 接入 Hub

`server/utils/chat_persist.py` 的 `_listener_thread` 改为：

```python
hub_sub = opencode_event_hub.subscribe(client, directory)
try:
    _run_listener(..., hub_sub, ...)
finally:
    hub_sub.close()
```

效果：交互会话的持久化 listener 与浏览器聊天 SSE 共用同一条上游订阅；回合结束（idle/error）listener 关闭自己的订阅，但如果仍有浏览器 SSE 在看，Hub 上游继续保留，不会出现额外重连。

### 3.4 客服公开 SSE 补齐生命周期

`server/routes/kefu_public.py` 的 `/kefu/sessions/<sid>/events`：

- 通过共享 Hub 订阅，不再直接 `for evt in client.subscribe_events()`；
- 新增心跳与寿命控制：
  - `AI_KEFU_SSE_PING_SEC`，默认 15s；
  - `AI_KEFU_SSE_MAX_LIFETIME_SEC`，默认 300s；
  - 心跳复用 `sse_guard.ping_frame()`（带填充字节的注释帧）；
- 客户端断开/寿命到期/异常退出时 `hub_sub.close()`，并释放原有 visitor/IP 并发计数；
- 访客前端 `createKefuEventStream` 已有断线自动重连，收流后会正常重连。

### 3.5 OpenCode 客户端支持取消

`server/utils/opencode_client.py`（V1）和 `server/utils/opencode_client_v2.py`（V2）的 `subscribe_events()` 增加可选参数：

```python
subscribe_events(directory='', read_timeout=None,
                  stop_event=None, on_response=None)
```

- 建立 HTTP 响应后回调 `on_response(resp)`，供 Hub 持有 response 引用；
- 事件行循环中检查 `stop_event`，发现取消立即退出并触发 `with` 上下文关闭连接；
- 建连超时限制为 `min(10s, read_timeout)`，避免 OpenCode 重启/拒连时建连线程挂满 1800s 读窗口；
- 无心跳阻塞在 socket read 时，Hub 强制打断底层 socket 读兜底（见 §9）；
- `utils/runtime/base.py` 与 `utils/runtime/stub.py` 同步支持这些可选参数，保持 V1/V2/Stub 契约一致。

---

## 4. 关键边界与注意事项

1. **进程内共享**：Hub 是后端进程内内存结构；当前部署约定为单后端实例。若未来多进程/多实例，每个进程各自持有一条上游订阅，总数仍随实例数增长，需引入跨进程事件总线或按实例分片。
2. **V2 全局流**：V2 的 `/api/event` 本身是全局流、客户端按 `location.directory` 过滤；当前 Hub 按工作区目录去重，同一目录多消费者共享一条，不同目录仍各自打开。后续如需进一步压缩 V2 订阅数，可让 Hub 对 V2 全局流做单连接多目录扇出。
3. **子代理事件**：Hub 只做连接复用，不改变事件过滤与子代理路由逻辑；原有 `apply_event`、`has_listener`、`session_event_bus`、快照爆发语义保持不变。
4. **上游异常**：Hub 上游异常结束会通知所有订阅者；listener 迭代器会将原始异常抛出并记录 `persist listener crashed` 日志；SSE 走 `None` 哨兵收流，浏览器自动重连。
5. **不改变数据库/协议**：本次无数据库迁移、无接口响应结构变化。

---

## 5. 配置项

| 配置 | 默认值 | 说明 |
|---|---:|---|
| `OPENCODE_EVENT_HUB_READ_TIMEOUT` | `1800` | Hub 上游 `/event` 读超时（秒），兼容静默工具调用 |
| `AI_SSE_UPSTREAM_READ_TIMEOUT` | `60` | 旧配置；仅在未设置 `OPENCODE_EVENT_HUB_READ_TIMEOUT` 时作为 Hub 读超时回退 |
| `AI_SSE_MAX_LIFETIME_SEC` | `300` | 聊天 SSE 单连接寿命，到期收流并取消上游订阅 |
| `AI_SSE_PING_SEC` | `15` | 聊天 SSE 空闲心跳周期 |
| `AI_KEFU_SSE_PING_SEC` | `15` | 客服公开 SSE 心跳周期 |
| `AI_KEFU_SSE_MAX_LIFETIME_SEC` | `300` | 客服公开 SSE 最大寿命 |
| `AI_SSE_MAX_CONCURRENT` | `BACKEND_THREADS - 16`（默认 48） | 聊天/批事件 SSE 共用并发槽位上限 |

---

## 6. 上线与回滚

### 上线步骤

1. 部署包含本修复的后端代码；
2. 重启 platform proxy 栈（包含主后端与 SSE 上游环境）；
3. **重启一次 `opencode serve`**，清理此前已经累积的旧监听器/连接；
4. 观察 `ai-chat.log` 中：
   - `opencode event hub start dir=...` / `stop dir=...`
   - `sse stream open/closed`
   - `persist listener start/stream ended`
5. 可选验证：在 AI 页签保持打开超过 5 分钟，观察后端到 OpenCode 4096 端口的 ESTABLISHED 连接不再持续增长；多页签打开同一会话时只保留一条 `/event` 订阅。

### 回滚

- 回滚代码并重启后端即可，无数据库迁移/数据结构变更；重启 `opencode serve` 清空连接。

---

## 7. 验证记录

- 新增 `server/tests/test_opencode_event_hub.py`，修复前因 Hub 尚未实现全部失败（5 个）：
  1. 同工作区多订阅者只产生一条上游订阅并扇出；
  2. 最后一个订阅者关闭时取消阻塞中的上游；
  3. 上游结束向下游投递 `None`；
  4. 聊天 SSE 到达寿命上限后关闭上游订阅；
  5. 客服 SSE 有心跳/寿命并在结束时关闭上游；
  6. 后台持久化 listener 通过 Hub 订阅并在结束时释放。
- 修复后：
  - `tests/test_opencode_event_hub.py`：6 passed
  - 受影响回归（`test_chat_persist*` / `test_mcp_credential_turn_hooks` / `test_runtime_event_bus` / `test_opencode_client` / `test_kefu_public_chat` / `test_sse_liveness`）：115 passed
  - `test_routes_ai_chat.py`：128 passed
  - 后端全量测试：3664 passed, 104 skipped, 18 deselected
- 本机用真实本地 HTTP SSE 上游 + `OpenCodeClient` 手工验证：最后订阅者 `close()` 后上游连接被取消，Hub 计数归零。
- 备注：既有 Playwright `e2e/ai-chat-session-control.spec.ts` 在本轮尝试时因本机 dev 栈登录/`create_session` 502 环境问题未跑通，未作为通过项。

---

## 8. 涉及代码清单

| 文件 | 改动 |
|---|---|
| `server/utils/opencode_event_hub.py` | 新增共享订阅 Hub（引用计数/扇出/取消/异常传递） |
| `server/routes/ai_chat.py` | 聊天 SSE 接入 Hub，删除独立 pump 线程，finally 关闭订阅 |
| `server/utils/chat_persist.py` | 后台持久化 listener 接入 Hub 并在回合结束时释放 |
| `server/routes/kefu_public.py` | 客服 SSE 接入 Hub，补心跳、最大寿命和上游取消 |
| `server/utils/opencode_client.py` | V1 `subscribe_events` 支持 `stop_event` / `on_response` |
| `server/utils/opencode_client_v2.py` | V2 `subscribe_events` 支持 `stop_event` / `on_response` |
| `server/utils/runtime/base.py` | runtime 门面透传取消参数 |
| `server/utils/runtime/stub.py` | stub 事件流支持 `stop_event` / `on_response` 取消语义 |
| `server/tests/test_opencode_event_hub.py` | 新增 Hub 与 SSE/客服/listener 生命周期回归（含阻塞流强制中断） |
| `server/tests/test_sse_liveness.py` | 更新共享 Hub 读超时断言 |

---

## 9. 2026-12-21 回退修复：强制打断上游读，消除连接/线程二次泄漏

上线 `8c278f23` 后数据页接口严重劣化。**根因**：OpenCode 目录级 `/event` 在首帧 `server.connected` 后长时间静默（实测心跳不可依赖）；Hub 上游读超时 1800s，SSE 读满 300s 收流时 `_shutdown` 只置 `stop_event` 并异步调用 `resp.close()`，但读线程正阻塞在 `resp.iter_lines()` 的 socket read（持有 `BufferedReader` 读锁），`resp.close()` 会一直等这把锁，无法唤醒读线程。

后果：每个收流的 SSE 都会残留 **1 个 Hub 线程 + 1 个 close 线程 + 1 条 OpenCode ESTABLISHED 连接 + 1 个 OC `/event` listener**，最长 30 分钟；浏览器每 300s 重连使同一页签最多按 6 倍累积。OpenCode EventTarget listener 重新超限，后端线程/TCP 连接堆高，最终普通 REST（数据页接口）明显变慢直至超时。真实隔离 OpenCode 1.19.3 复现：`sub.close()` 后 `active_hub_count()==0`，但 `oc-event-hub-*`、`oc-event-hub-close` 线程仍存活，到 OpenCode 的 TCP 仍为 ESTABLISHED。

**修复**：

1. `server/utils/opencode_event_hub.py`：新增 `_response_socket` / `_abort_stream_response`。`_close_response_async` 先定位 requests/urllib3 响应链底层 socket：POSIX 用 `shutdown(SHUT_RDWR)` 唤醒读；Windows 实测 `shutdown` 不唤醒另一线程阻塞 recv，且 `makefile` 引用下 `sock.close()` 只减 `_io_refs` 不关句柄，改用 `sock._real_close()` 真正关闭底层句柄，读线程立即以异常/EOF 退出；随后异步 `resp.close()` 兜底。
2. `OpenCodeClient` / `OpenCodeClientV2` 的 `subscribe_events`：建连超时限制 `min(10s, read_timeout)`，读超时保留长窗口；`on_response` 回调前再查一次 `stop_event`。
3. **回归验证**：
   - 新增 `test_hub_last_unsubscribe_aborts_real_blocked_http_read`（socketpair + 真实阻塞 `BufferedReader` 模拟 requests 读）：修复前失败（close 后阻塞读不退出），修复后通过。
   - `tests/test_opencode_event_hub.py` 7 passed；受影响 SSE/Hub/client/listener 回归 **111 passed**。
   - 真实隔离 OpenCode 1.19.3 复验：最后订阅 `close()` 后 `oc-event-hub-*` 线程 0.0s 退出、`active_hubs=0`、到 OpenCode 端口 ESTABLISHED 连接归零。

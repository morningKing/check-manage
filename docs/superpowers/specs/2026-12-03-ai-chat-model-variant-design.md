# AI 会话模型推理档位（model variant / reasoning effort）设计与实施记录

- 日期：2026-12-03
- 来源：2026-12-02「AI 会话能力 vs OC」盘点 P1——OC 的 `/provider` 暴露
  `model.variants`（low/medium/high/xhigh/max 等），`prompt_async` 支持顶层
  `variant`；平台 `/models` 丢弃了 variants，发送链路也没有 variant，页面上
  无法选择推理档位。
- 状态：已实施（后端 + 前端 + 单测 + 真实链路 E2E）

## 0. 范围

**做**：普通交互会话（含批任务子会话的只读展示路径不受影响）在模型选择器旁
选择推理档位；选择按会话持久化；发送时透传到 OpenCode。

**不做**：批任务/编排/定时任务的每子任务档位配置（批次模型配置仍只有
model）；压缩（compact）的档位；按模型记忆全局偏好（沿用模型选择的会话级
localStorage 语义）。

## 1. 契约

### 1.1 `GET /api/ai/chat/models`

每个模型新增 `variants: string[]`（排序去重）：

- V1 `/provider` 的 `variants` 是 `{name: settings}` 映射 → 取 keys；
- V2 是对象/字符串列表 → 取 `id`/`name` 或原值。

### 1.2 `POST /api/ai/chat/sessions/<sid>/messages`

请求新增可选 `variant: string`：

- 空/缺省 = 模型默认档位；
- 只接受 `[A-Za-z0-9._:-]{1,64}`，非法值在落库/派发前 `400 VARIANT_INVALID`；
- 透传到 runtime，响应回显 `variant`，审计 `augmentations.model_variant`
  留痕。

### 1.3 运行时语义

- **OC 1.x（当前默认栈）**：`prompt_async` body 顶层 `variant`（真机
  OpenAPI 与实测均支持）。session 失效恢复重发同样携带 variant。
- **OC 2.x**：prompt payload 没有 variant（OpenAPI `PromptInput` 只有
  text/files/agents）；带 variant 时先 `POST /api/session/:id/model`
  `{model:{providerID,id,variant}}`（实测 204，持久到会话），再发 prompt。
  无 model 时无法定位模型，忽略并告警。

## 2. 前端

- 输入区模型选择器旁新增档位下拉（`.composer-variant`），仅当当前生效模型
  （会话选择 > 服务端默认）有 variants 时显示；首项“默认档位”。
- 选择持久化 `localStorage: check-manage:ai-chat:variant:<sid>`，与模型/agent
  同生命周期；打开会话时 hydrate。
- 模型切换或模型列表后到时，若已存档位不属于新模型则自动清空，避免把无效
  档位发出去。该 watch 必须放在 `activeId` 定义之后（watch 创建即求值
  source，`composerModel` 依赖 `activeId`，提前会踩 TDZ）。
- 上下文状态条的模型名追加 ` · <variant>`，便于核对本轮实际档位。

## 3. 验证

- pytest：`test_routes_ai_chat.py` + `test_opencode_client.py` +
  `test_opencode_client_v2.py` 共 162 passed（含 variants 两种形态、路由透传、
  非法 variant 400、v1 body、v2 先 switchModel、无 model 忽略 variant）。
- vitest：`src/stores/__tests__/aiChat*` 14 个文件 118 passed
  （含新增 `aiChat.variant.test.ts` 4 例）；`vue-tsc --noEmit` 通过。
- Playwright（真实链路 vite → Flask → OpenCode 1.19.3 → 默认模型
  `opencode-go/deepseek-v4.1-flash`）：`e2e/ai-full/ai-chat-model-variant.spec.ts`
  1 passed（约 2 分钟）——UI 选 high → 浏览器请求体 `variant=high` → 回合真实
  返回 assistant → 刷新后档位保留。
- 服务端日志实证：
  `send_message ... variant=high` 与
  `opencode send_prompt_async ... variant=high`（2026-12-03 12:10，探针会话）。

## 4. 已知边界

- 非法 variant 由 OpenCode 拒绝时会进入既有“会话失效恢复”路径（新建 OC 会话
  重放历史后仍失败），最终 502；UI 只能选到模型声明的档位，正常路径不会触发。
- V2 的档位是会话级持久属性（先 switchModel），与平台“每消息带 model”的
  语义存在差异：切换档位后该 OC 会话后续 turn 沿用，直到再次切换。

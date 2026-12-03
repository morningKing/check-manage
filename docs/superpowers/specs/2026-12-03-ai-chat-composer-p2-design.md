# AI 会话输入区 P2（草稿 / 任意文件上传 / 排队插话撤回编辑）设计与实施记录

- 日期：2026-12-03
- 来源：2026-12-02「AI 会话能力 vs OC」盘点 P2 小快包：
  草稿切换即清空、拖拽/粘贴只收图片、运行中插话只能排队不能撤/改。
- 状态：已实施（前端 + store + 单测 + 真实链路 E2E）

## 1. 会话草稿

- 存储：`localStorage: check-manage:ai-chat:draft:<sid>`，按会话隔离；空白串
  视为无草稿（删除 key）。
- 落盘时机：输入 300ms 防抖；切换会话时同步保存旧会话、恢复新会话；页面
  unmount 时立即保存。删除会话/清空会话时清理对应 key。
- 恢复：`activeId` 变化时读取目标会话草稿写入输入框；发送成功后的清空会
  通过防抖删除草稿；发送失败回填输入框则草稿保留。防抖落盘按
  `_inputSessionId`（输入框当前归属）而不是响应式 `activeId.value`，
  避免切换会话时两个 watch 的 flush 顺序把旧文本写进新会话。
- welcome 屏（无会话）已输入的文字在创建会话时带入，不静默丢失。
- 边界：草稿只存文本，不存未上传的附件（附件本来就随上传落工作区，不在
  草稿范围）；localStorage 容量由浏览器配额兜底，未做逐会话总量限制。

## 2. 任意文件上传（拖拽/粘贴）

- 粘贴、拖拽、文件选择器三入口统一走 `uploadPickedFiles`：
  - png/jpg/jpeg/webp/gif → 后端识别为 image part，模型可直接看图；
  - 其他文件 → 作为普通附件；后端按文本可读性内联内容，否则给工作区路径；
  - bmp/HEIC/TIFF/AVIF/ICO 等“图片但后端不内联”的格式：仍上传为普通文件，同时
    提示「这些图片格式不支持内联识别，已作为普通文件上传」，不再直接丢弃。
- 拖拽仍保留原有防误伤：文本拖放（types 无 Files）不拦截；文件拖放先
  preventDefault 防止浏览器把文件当导航。

## 3. 排队插话撤回 / 编辑

- store 新增 `cancelQueuedMessage(sid, localId)`：从
  `queuedBySession` 与本地消息列表同步移除，返回被移除项（含文本/附件路径）；
  已被 `_drainQueue` 取走的返回 null。
- store 新增 `restoreAttachments(sid, files)`：编辑回填时把附件放回待发送区，
  同路径去重。
- MessageBubble：排队消息（`message.queued`）在 streaming 期间仍可点「编辑」
  （回调 `onEditQueued`），并新增「撤回」按钮（`onCancelQueued`，data-test=
  `cancel-queued`）。普通消息的编辑/重试仍按原规则在 streaming 期间禁用。
- 视图：撤回=纯删除 + toast；编辑=撤回 + 文本回填输入框 + 附件回填 + 聚焦。
- 未做：队列拖拽重排 / 多选批量撤回（OC2 queue panel 的增强项）。

## 4. 验证

- vitest：`src/stores/__tests__/aiChat*` 15 个文件 121 passed（新增
  `aiChat.queue.test.ts` 3 例）；`MessageBubble.test.ts` 8 passed（新增排队
  消息编辑/撤回用例）；`vue-tsc --noEmit` 通过。
- Playwright 真实链路（vite → Flask → OpenCode）：
  - `e2e/ai-full/ai-chat-composer-p2.spec.ts` 3 passed（最终 3.7m）：草稿刷新/
    隔离、`note.txt` 拖拽上传并落 `uploads/`、长回答回合中排队 → 撤回/编辑
    均未落库。
  - 回归：`ai-chat-image-input.spec.ts`（更新为非内联图片上传 + 提示）与
    `ai-chat-model-variant.spec.ts` 3 passed（4.3m）。

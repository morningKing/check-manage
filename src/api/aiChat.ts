/**
 * AI Chat API layer.
 *
 * - REST shims over /api/ai/chat/* via the shared axios `request` util.
 * - `createEventStream` opens an EventSource that auto-reconnects on error
 *   with delays 1s → 2s → 5s → 10s (then stops and reports). Caller may
 *   close at any time.
 */

import { get, post, del, patch, authParam } from '@/utils/request'

export interface AiSession {
  id: string
  title: string
  workspacePath: string
}

export interface AiSessionSummary {
  id: string
  title: string
  status?: string
  lastActiveAt?: string
}

/** 会话搜索命中：在标题、输入文件名或消息文本中匹配到关键词的会话。 */
export interface AiSessionSearchHit {
  id: string
  title: string
  status?: string
  lastActiveAt?: string
  /** 命中字段：标题='title'、消息内容='content'；
   *  批任务范围搜索另有输入文件='file'、最近预览='preview' */
  matchField: 'title' | 'content' | 'file' | 'preview'
  /** 内容/预览命中时的一行摘要（围绕关键词，已折叠换行）；标题/文件命中为空串 */
  snippet?: string
  /** 命中对象类型：'session'=会话（缺省/兼容旧返回）、'batch'=批任务本体
   *  （全量搜索按批任务名称命中，id 即批次 id，点击展开该批任务） */
  hitType?: 'session' | 'batch'
  /** hitType='batch' 时的进度：子任务 done/total 与失败数 */
  total?: number
  done?: number
  failed?: number
  /** 批任务范围搜索（batchId 参数）时命中子会话的批次上下文；
   *  全量搜索命中的批子会话（跨批）同样携带 */
  batchId?: string
  batchName?: string
  batchSeq?: number | null
  inputFileName?: string | null
  isBatchChild?: boolean
  /** content 命中时的消息锚点（title/file/preview 命中为 null） */
  messageId?: string | null
  seq?: number | null
}

export interface AiMessageMeta {
  durationMs?: number
  /** 真实生成窗口（文本/推理 part 的 time 之和，不含工具/排队间隙）；
   *  token 速度= tokensOutput / generationMs。旧消息可能没有该字段。 */
  generationMs?: number
  tokensInput?: number
  tokensOutput?: number
  cost?: number
}

export interface AiMessage {
  id: string
  role: 'user' | 'assistant' | 'tool'
  content: AiContentPart[]
  createdAt?: string
  meta?: AiMessageMeta | null
  /** 全局消息序列号（单调时序，分页 before 游标；服务端返回，流式新消息可能暂无） */
  seq?: number
  /** 运行中插话的排队标记：true = 尚未发送给 OpenCode，等当前回合结束自动发出 */
  queued?: boolean
  /** 点赞/点踩：1=赞 -1=踩 null=未评（服务端 LEFT JOIN 反馈表带出） */
  rating?: number | null
}

export type AiContentPart =
  | { type: 'text'; text: string }
  | { type: 'reasoning'; text: string }
  | { type: 'tool_use'; name: string; title?: string; status?: string; input?: unknown; result?: unknown; durationMs?: number; time?: { start: number; end: number } }
  | { type: 'file'; name: string; path: string }
  | { type: 'image'; name: string; path: string }
  | { type: 'run_result'; filename: string; exitCode: number; timedOut: boolean; stdout: string; stderr: string; outputFiles: string[] }
  | { type: 'mcp_services'; servers: McpServer[] }
  | { type: 'lsp_formatter'; lsp: LspServerStatus[]; formatters: FormatterStatus[]; error?: string }
  | { type: 'subtask_use'; subtaskId: string; agent: string | null; description: string | null; status: 'running' | 'completed' | 'failed'; segmentCount?: number }
  | { type: 'error'; text: string }

// OpenCode's built-in interactive multi-choice tool ("question"). Decoupled
// from AiContentPart/message history on purpose: this is live turn-blocking
// state (is the model waiting on the user right now?), not a persisted
// message part — see aiChat store's `pendingQuestion`.
export interface QuestionOption {
  label: string
  description: string
}

export interface QuestionInfo {
  question: string
  header: string
  options: QuestionOption[]
  multiple?: boolean
  custom?: boolean
}

export interface QuestionRequest {
  id: string
  sessionID: string
  questions: QuestionInfo[]
}

export interface AiFile {
  name: string
  path: string
  dir: 'uploads' | 'outputs' | 'workspace'
  size: number
}

export interface ChangedFile {
  path: string
  status: 'added' | 'modified' | 'deleted'
  // When a large brand-new untracked directory is collapsed, the entry is the
  // directory (path ends with '/') with kind='dir' and the file count.
  kind?: 'dir'
  count?: number
}

export interface FileDiff {
  status: 'added' | 'modified' | 'deleted' | null
  diff?: string
  content?: string
  truncated: boolean
}

export interface McpTool {
  name: string
  description: string
  /** mcp-server /tools 扩展的分组元数据（旧快照/外部源缺省时无此二字段） */
  group?: string
  group_name?: string
}
export interface McpServer { name: string; status: string; tools: McpTool[] }

/** OpenCode 按工作区文件类型惰性启动的 LSP 服务（字段随版本可能有差异，宽松解析） */
export interface LspServerStatus { name?: string; status?: string; root?: string; [k: string]: unknown }
/** Formatter 目录条目：默认全部 enabled:false，需在 OpenCode 配置 `formatter` 键启用 */
export interface FormatterStatus { name: string; extensions: string[]; enabled: boolean }

export function createSession(projectMenuId?: string) {
  // 服务端要建 workspace + 调 OpenCode create_session（冷目录 bootstrap
  // 可达 60-90s，见 opencode_client 注释）——全局 30s 超时会在生产环境
  // 把好端端的创建打成前端失败而实际成功（2026-09-28 生产实测）。
  // 180s 覆盖冷启动上限。
  return post<AiSession>('/ai/chat/sessions', { projectMenuId },
    { timeout: 180_000 })
}

export interface AiAnalysisSessionSummary extends AiSessionSummary {
  /** 分析的目标会话 id（标题「轨迹分析: sess_xxx」提取） */
  targetSessionId?: string | null
}

export interface AiSessionGroup {
  id: string
  name: string
  /** Element Plus 图标组件名，默认 Folder */
  icon?: string
  createdAt?: string | null
  count?: number
}

export interface AiGroupedSessionSummary extends AiSessionSummary {
  groupId?: string | null
  groupName?: string | null
  /** 置顶时间（ISO）；null/缺省=未置顶 */
  pinnedAt?: string | null
  /** 会话级权限模式：ask=弹卡（默认）/ bypass=监听器自动放行 */
  permissionMode?: 'ask' | 'bypass'
  /** 分叉血缘（fork design §2.1）：仅分叉会话有值；源会话被删则新会话
   *  仍存在但 parentSessionId/parentTitle 为空 */
  parentSessionId?: string | null
  parentTitle?: string | null
  /** 分叉点（源会话里的平台消息 id） */
  forkedFromMessageId?: string | null
  /** 历史归档标记：非置顶且超过闲置阈值 → 侧栏「历史会话」折叠区 */
  historical?: boolean
}

export function listSessions() {
  return get<{
    sessions: AiGroupedSessionSummary[]
    groups: AiSessionGroup[]
    analysisSessions: AiAnalysisSessionSummary[]
  }>('/ai/chat/sessions')
}

// ── 会话分叉（2026-12-01 fork design）──────────────────────────────────
export interface ForkStartResult {
  jobId: string
  status: 'running'
  phase: string
}

export interface ForkJobStatus {
  jobId: string
  status: 'running' | 'done' | 'failed'
  phase?: 'copying' | 'forking' | 'finalizing' | null
  mode?: 'native' | 'replay' | null
  newSessionId?: string | null
  title?: string | null
  error?: { code?: string; message?: string } | null
}

/** 从某条消息分叉（服务端异步作业：复制工作区 + OC fork，可能数秒~分钟）。 */
export function forkSession(id: string, messageId: string) {
  return post<ForkStartResult>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/fork`, { messageId })
}

/** 分叉作业轮询（store 每 1s 拉一次，直到 done/failed）。 */
export function getForkJob(id: string, jobId: string) {
  return get<ForkJobStatus>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/fork-jobs/${encodeURIComponent(jobId)}`,
    undefined, { silent: true })
}

/** 侧边栏「执行中」批量指示：当前用户回合在跑（服务端 listener 活跃）的会话 id。 */
export function getRunningSessions() {
  return get<{ runningSessionIds: string[] }>(
    '/ai/chat/sessions/running-states', undefined, { silent: true },
  )
}

// ── 会话自定义分组（轨迹分析为系统分组，不在此列） ─────────────────────
export function listSessionGroups() {
  return get<{ groups: AiSessionGroup[] }>('/ai/chat/session-groups')
}
export function createSessionGroup(name: string, icon?: string) {
  return post<AiSessionGroup>('/ai/chat/session-groups', { name, icon })
}
export function renameSessionGroup(gid: string, name: string, icon?: string) {
  return patch<{ ok: boolean }>(`/ai/chat/session-groups/${gid}`, { name, icon })
}
export function deleteSessionGroup(gid: string) {
  return del<{ ok: boolean }>(`/ai/chat/session-groups/${gid}`)
}
/** 会话移入分组（groupId=null 移回未分组） */
export function moveSessionToGroup(sid: string, groupId: string | null) {
  return post<{ ok: boolean; groupId: string | null }>(
    `/ai/chat/sessions/${sid}/group`, { groupId })
}
/** 置顶/取消置顶会话（pinned=false 取消；不改分组归属） */
export function pinSession(sid: string, pinned: boolean) {
  return post<{ ok: boolean; pinned: boolean }>(
    `/ai/chat/sessions/${sid}/pin`, { pinned })
}

/** 切换会话权限模式（Task 2 端点）：ask=弹卡（默认）/ bypass=监听器自动放行。
 *  翻到 bypass 时服务端放行存量挂起询问；developer+ 门控，批受控会话 409。 */
export function setPermissionMode(id: string, mode: 'ask' | 'bypass') {
  return patch<{ sessionId: string; mode: string }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/permission-mode`, { mode })
}

/** 搜索当前用户的会话：按标题、输入文件名或消息文本匹配（见后端 search_sessions）。
 *  传 opts.batchId 时仅搜索该批任务下的子会话（全部运行状态），否则保持普通
 *  会话搜索（active/closed）。 */
export function searchSessions(q: string, opts?: { batchId?: string }) {
  const params: Record<string, string> = { q }
  if (opts?.batchId) params.batchId = opts.batchId
  return get<{ sessions: AiSessionSearchHit[] }>('/ai/chat/sessions/search', params)
}

export function renameSession(id: string, title: string) {
  return patch<{ id: string; title: string }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}`, { title },
  )
}

export function closeSession(id: string) {
  return post<{ ok: boolean; status: string }>(`/ai/chat/sessions/${encodeURIComponent(id)}/close`, {})
}
export function reopenSession(id: string) {
  return post<{ ok: boolean; status: string }>(`/ai/chat/sessions/${encodeURIComponent(id)}/reopen`, {})
}
export function deleteSession(id: string) {
  return del<{ ok: boolean; status: string }>(`/ai/chat/sessions/${encodeURIComponent(id)}`)
}
export function clearSession(id: string) {
  // 同 createSession：清空要 rmtree 旧工作区 + OC 删/建会话（冷启动 60-90s）
  return post<{ ok: boolean; status: string }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/clear`, {},
    { timeout: 180_000 })
}

export function getMessages(id: string, opts?: { since?: string; before?: string; limit?: number }) {
  const q = new URLSearchParams()
  if (opts?.since) q.set('since', opts.since)
  if (opts?.before) q.set('before', opts.before)
  if (opts?.limit) q.set('limit', String(opts.limit))
  const qs = q.toString()
  return get<{ messages: AiMessage[]; hasMore?: boolean; revert?: RevertState | null }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/messages${qs ? '?' + qs : ''}`)
}

export function setMessageFeedback(sessionId: string, messageId: string,
                                   rating: 1 | -1 | 0) {
  return post<{ messageId: string; rating: number }>(
    `/ai/chat/sessions/${encodeURIComponent(sessionId)}/messages/`
    + `${encodeURIComponent(messageId)}/feedback`,
    { rating },
  )
}

/** 会话大纲条目：用户输入回合投影（GET /turns）；local 标记为前端在途补尾 */
export interface SessionTurn {
  id: string
  seq?: number
  createdAt?: string
  preview: string
  local?: boolean
}

export function getTurns(id: string) {
  return get<{ turns: SessionTurn[] }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/turns`)
}

/** 会话复用任务段：子会话里每条 user 消息 = 一次委派任务（边界）。
 *  ord 是该 user 消息在子会话全部 user 消息中的序号（跨拉取稳定）。 */
export interface SubtaskSegment {
  ord: number
  turn: number
  label: string
  firstMsgId: string
  startedAt: string
}

export interface SubtaskSummary {
  id: string
  agent: string | null
  description: string | null
  status: 'running' | 'completed' | 'failed'
  error: string | null
  /** 会话复用时的任务段（单次委派的会话只有 1 段；复用会话 ≥2 段） */
  segments?: SubtaskSegment[]
}

export interface SubtaskMessagesResult {
  subtask: SubtaskSummary
  messages: AiMessage[]
  truncated: boolean
  total: number
}

export function getSubtaskMessages(sessionId: string, subtaskId: string) {
  return get<SubtaskMessagesResult>(
    `/ai/chat/sessions/${encodeURIComponent(sessionId)}/subtasks/${encodeURIComponent(subtaskId)}/messages`)
}

export interface AgentMention { name: string; value: string; start: number; end: number }

export function sendMessage(
  id: string, content: string, attachments: string[] = [], model = '', agent = '',
  agentMentions: AgentMention[] = [], variant = '',
) {
  return post<{
    messageId: string
    model: string | null
    variant?: string | null
    agent?: string | null
  }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/messages`,
    { content, attachments, model, agent, agentMentions, variant },
  )
}

export interface ModelInfo {
  id: string         // "<providerID>/<modelID>"
  label: string      // human-readable "<provider> / <model>"
  providerID: string
  modelID: string
  connected: boolean
  /** 上下文窗口大小（tokens），供水位线计算；Provider 未声明时为空 */
  contextLimit?: number | null
  /** 推理档位（reasoning effort）变体名；空数组=该模型无档位可选 */
  variants?: string[]
}

export function listModels() {
  return get<{
    models: ModelInfo[]
    default: string
    openCodeDefaults: Record<string, string>
  }>('/ai/chat/models')
}

export interface AgentInfo {
  name: string
  description: string
}

export function listAgents() {
  return get<{ agents: AgentInfo[]; subagents: AgentInfo[]; default: string | null }>('/ai/chat/agents')
}

export function uploadFile(id: string, file: File) {
  const form = new FormData()
  form.append('file', file)
  return post<{ name: string; path: string; size: number }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/files`, form,
    { headers: { 'Content-Type': 'multipart/form-data' } },
  )
}

export function uploadSkill(id: string, file: File) {
  const form = new FormData()
  form.append('file', file)
  return post<{ name: string; path: string }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/skills`, form,
    { headers: { 'Content-Type': 'multipart/form-data' } },
  )
}

// The four loaders below run in the background on every openSession (and on
// session.idle); the store catches their failures on purpose. Pass `silent` so
// a transient backend blip doesn't fire a toast storm or 401-boot the user.

export function listFiles(id: string) {
  return get<{ files: AiFile[] }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/files`, undefined, { silent: true },
  )
}

/**
 * @ 联想服务端文件搜索：与 listFiles 不同，含嵌套 git 仓库（克隆代码树），
 * 按 q 评分截 top-N，不受 list 端点 1000 条截断影响。q 空返回扫描序前 N。
 */
export function searchFiles(id: string, q: string, limit = 20) {
  return get<{ files: AiFile[]; truncated?: boolean }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/files/search`, { q, limit }, { silent: true },
  )
}

/** 批任务子会话 → 所属批次 id(404 = 非批子会话)。通知/URL 直开批子会话用。 */
export function getBatchOfSession(sessionId: string) {
  return get<{ batchId: string }>(
    `/ai/chat/sessions/${encodeURIComponent(sessionId)}/batch`, undefined, { silent: true })
}

/** 会话最新 attempt 的拟合摘要（owner 只读；管理页 SkillOpt 有完整明细）。 */
export function getSessionSkillFit(id: string) {
  return get<{ data: Array<{ defKind: string; defName: string;
    stepsTotal: number; stepsHit: number; score: number; status: string }> | null }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/skill-fit`, undefined, { silent: true },
  )
}

/** 会话的全部工具调用时间线（根会话 + 全部子代理，agent_tool_calls 账本）。 */
export interface SessionToolCall {
  id: number
  ocSessionId: string
  subtaskId: string | null
  /** 子代理名；null = 根会话自己的调用 */
  agent: string | null
  tool: string
  argsPreview: string | null
  state: string | null
  occurredAt: string | null
}

export function getSessionToolCalls(id: string, tool?: string) {
  const q = tool ? `?tool=${encodeURIComponent(tool)}` : ''
  return get<{ calls: SessionToolCall[]; total: number }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/tool-calls${q}`)
}

export function getChanges(id: string) {
  return get<{ changes: ChangedFile[]; truncated: boolean; ok: boolean }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/changes`, undefined, { silent: true },
  )
}

// Expand a folded `dir/` change entry into its individual files.
export function expandChangeDir(id: string, dir: string) {
  return get<{ files: ChangedFile[] }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/changes/expand`, { dir }, { silent: true },
  )
}

export function getFileDiff(id: string, path: string) {
  return get<FileDiff>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/diff`,
    { path },
    { silent: true },
  )
}

// Capped text content of any workspace file (git-independent), for 产出文件 preview.
export function getFilePreview(id: string, path: string) {
  return get<{ content: string; truncated: boolean; binary: boolean }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/preview`,
    { path },
    { silent: true },
  )
}

export function getMcpServices(id: string) {
  return get<{ servers: McpServer[]; error?: string }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/mcp`, undefined, { silent: true },
  )
}

// LSP 活跃服务 + Formatter 目录（工作区维度，透传 OpenCode）。
export function getLspFormatter(id: string) {
  return get<{ lsp: LspServerStatus[]; formatters: FormatterStatus[] }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/lsp-formatter`, undefined, { silent: true },
  )
}

export interface PaletteCommand { name: string; description: string }
export function getCommands(id: string) {
  return get<{ commands: PaletteCommand[]; skills: PaletteCommand[] }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/commands`, undefined, { silent: true },
  )
}
export function abortSession(id: string) {
  return post<{ ok: boolean }>(`/ai/chat/sessions/${encodeURIComponent(id)}/abort`)
}

/** P0 §9.3 服务端回合状态：SSE 重连后查询，决定继续等流还是收敛到完成态。 */
export function getRuntimeState(id: string) {
  return get<{
    sessionId: string
    sessionStatus: string
    turnStatus: 'running' | 'idle'
    opencodeSessionId: string | null
    lastMessageId: string | null
    error: string | null
  }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/runtime-state`, undefined, { silent: true },
  )
}

export function getPendingQuestion(id: string) {
  return get<{ data: QuestionRequest | null }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/pending-question`, undefined, { silent: true },
  )
}
export function replyQuestion(id: string, requestId: string, answers: string[][]) {
  return post<{ ok: boolean }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/questions/${encodeURIComponent(requestId)}/reply`,
    { answers },
  )
}
export function rejectQuestion(id: string, requestId: string) {
  return post<{ ok: boolean }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/questions/${encodeURIComponent(requestId)}/reject`,
  )
}

/** 权限询问（permission.asked）：如 external_directory=ask 下读工作区外文件。 */
export interface PermissionRequest {
  id: string
  sessionID: string
  permission: string
  patterns: string[]
  metadata: { filepath?: string; parentDir?: string }
  always?: string[]
  /** 重水化时由后端标注：该询问来自本会话委派出去的子代理（值为 agent 名） */
  subtaskAgent?: string | null
}

export function getPendingPermission(id: string) {
  // items = 该会话**全部**挂起请求（可并发多条：模型一次发多个工具调用时
  // 每条 external_directory 都会各自询问）；data 保留首条以兼容旧调用方。
  return get<{ data: PermissionRequest | null; items?: PermissionRequest[] }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/pending-permission`, undefined, { silent: true },
  )
}
export function replyPermission(id: string, requestId: string,
                                response: 'once' | 'always' | 'reject') {
  return post<{ ok: boolean }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/permissions/${encodeURIComponent(requestId)}/reply`,
    { response },
  )
}

export function deleteFromMessage(id: string, msgId: string) {
  return del<{ deleted: number }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/messages/${encodeURIComponent(msgId)}`,
  )
}

/** 撤销态（undo-redo spec）：GET /messages 的 revert 块与 undo 响应共用。 */
export interface RevertState {
  mode: 'native' | 'rebuild'
  messageCount: number
  fileCount: number
  fileNames?: string[]
  createdAt?: string
  /* 后端 get_revert_state 同键返回：native 模式记录 oc 消息锚点，供重做/续传对齐 */
  ocMessageId?: string | null
  fromSeq?: number | null
  opencodeSessionId?: string | null
  /* rebuild 模式：撤销前的旧 OC 会话 id（重做切回目标，spec §2.2d） */
  prevOpencodeSessionId?: string | null
}

export interface UndoPreview {
  messageCount: number
  files: string[]
  fileCapability: 'full' | 'none' | 'stale'
  mode: 'native' | 'rebuild'
  reason?: string | null
}

/** 撤销预览（挂撤销菜单/确认框用）：silent — 预览失败不打扰用户。 */
export function undoPreview(id: string, msgId: string) {
  return get<UndoPreview>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/undo-preview`,
    { messageId: msgId }, { silent: true })
}

// undo/redo 响应携带 hasMore（批次 B1）：服务端整窗重算时一并给出
// 「是否还有更早历史」，前端据此校正「加载更早」分页游标（终审 M1）
export function undoToMessage(id: string, msgId: string) {
  return post<{ deleted: number; revert: RevertState | null; messages: AiMessage[]; hasMore: boolean }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/undo`, { messageId: msgId })
}

export function redoSession(id: string) {
  return post<{ deleted: number; messages: AiMessage[]; hasMore: boolean }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/redo`)
}

// 触发上下文压缩（TUI 的 /compact）：后端在后台线程调 OpenCode summarize，
// 压缩过程与结果经 SSE 推送。`model` 可选（"provider/model"），缺省用后端配置
// 的默认对话模型。
export function compactSession(id: string, model?: string) {
  return post<{ ok: boolean; message: string }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/compact`,
    model ? { model } : {},
  )
}

// 压缩一个子代理会话（task_id 复用场景下子会话上下文会单调增长）。
// 仅对已完结（completed/failed）的子任务开放；运行中返回 409。
export function compactSubtask(sid: string, subtaskId: string, model?: string) {
  return post<{ ok: boolean; message: string }>(
    `/ai/chat/sessions/${encodeURIComponent(sid)}/subtasks/${encodeURIComponent(subtaskId)}/compact`,
    model ? { model } : {},
  )
}

export function postCommand(id: string, command: string, args: string) {
  return post<{ messageId: string }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/command`, { command, arguments: args },
  )
}

export interface RunResult {
  exitCode: number
  timedOut: boolean
  stdout: string
  stderr: string
  outputFiles: string[]
  messageId?: string
}

export function runScript(id: string, code: string, filename?: string) {
  return post<RunResult & { messageId: string }>(
    `/ai/chat/sessions/${encodeURIComponent(id)}/run`, { code, filename },
  )
}

export function downloadFileUrl(id: string, path: string): string {
  return `/api/ai/chat/sessions/${encodeURIComponent(id)}/files/download?path=${encodeURIComponent(path)}${authParam('&')}`
}

export interface AiMemory {
  id: string
  memory: string
  /** mem0 返回的时间（可能缺省） */
  created_at?: string
  updated_at?: string
  /** P2 §7.4 来源标记（老条目缺省 → 系统记忆） */
  source?: string
  metadata?: { source?: string } | null
}

export function listMemories() {
  return get<{ memories: AiMemory[] }>('/ai/memories')
}
export function deleteMemory(id: string) {
  return del(`/ai/memories/${id}`)
}
export function addMemory(text: string, verbatim = false) {
  return post<{ ok: boolean; memories: AiMemory[] }>('/ai/memories', { text, verbatim })
}

export type StreamStatus = 'open' | 'reconnecting' | 'closed'

export interface StreamHandlers {
  onEvent: (event: { event: string; data: unknown }) => void
  onError: (err: Event) => void
  onStatus?: (status: StreamStatus) => void
}

// Backoff schedule for SSE reconnects (ms). The last value is held as the
// steady-state interval — previously we gave up after the 4th try (~18s) and
// silently stopped polling; now we keep retrying indefinitely so a long
// backend/network blip just appears as "reconnecting" in the UI and resumes
// when service returns.
const RECONNECT_DELAYS_MS = [1000, 2000, 5000, 10000, 20000, 60000]

export function createEventStream(sessionId: string, h: StreamHandlers) {
  const url = `/api/ai/chat/sessions/${encodeURIComponent(sessionId)}/events${authParam('?')}`
  let es: EventSource | null = null
  let closed = false
  let attempt = 0
  let timer: ReturnType<typeof setTimeout> | null = null

  const open = () => {
    if (closed) return
    es = new EventSource(url)
    es.onmessage = (e) => {
      try {
        h.onEvent({ event: 'message', data: JSON.parse(e.data) })
      } catch {
        h.onEvent({ event: 'message', data: e.data })
      }
    }
    // Real OpenCode event names (spec §12.4), re-emitted by the Flask SSE proxy.
    // OpenCode ≥1.15 streams token deltas as `message.part.delta` (part creation
    // still arrives as a `message.part.updated` snapshot); without this listener
    // every turn renders all at once after session.idle instead of streaming.
    for (const name of [
      'session.hello', 'message.updated', 'message.part.updated',
      'message.part.delta', 'session.idle', 'session.error',
      'question.asked', 'question.replied', 'question.rejected',
      // 权限门（external_directory ask）：漏登记 → 帧到了浏览器被静默丢弃，
      // 授权气泡在真实链路永不出现（2026-10-14 实测，回合静默挂起）。
      'permission.asked', 'permission.replied', 'permission.rejected',
      // 平台侧撤销/重做/提交广播，漏登记 → 其他标签页永不收敛
      'session.revert',
    ]) {
      es.addEventListener(name, (e: MessageEvent) => {
        try {
          h.onEvent({ event: name, data: JSON.parse(e.data) })
        } catch {
          h.onEvent({ event: name, data: e.data })
        }
      })
    }
    es.onerror = (err) => {
      h.onError(err)
      es?.close()
      if (closed) return
      h.onStatus?.('reconnecting')
      const i = Math.min(attempt, RECONNECT_DELAYS_MS.length - 1)
      timer = setTimeout(open, RECONNECT_DELAYS_MS[i])
      attempt += 1
    }
    es.onopen = () => { attempt = 0; h.onStatus?.('open') }
  }

  open()

  return {
    close() {
      closed = true
      if (timer) clearTimeout(timer)
      es?.close()
      h.onStatus?.('closed')
    },
  }
}

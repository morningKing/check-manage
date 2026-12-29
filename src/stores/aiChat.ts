/**
 * AI Chat Pinia store.
 *
 * Holds the multi-session chat state for the full-page assistant: session list,
 * per-session messages, live streaming text + reasoning, and pending uploads.
 * OpenCode sends part snapshots keyed by part id (not deltas), so we upsert
 * parts by id and only render parts belonging to an assistant message.
 */

import { defineStore } from 'pinia'
import {
  createSession, listSessions, renameSession as apiRenameSession,
  getRunningSessions,
  createSessionGroup, renameSessionGroup as apiRenameSessionGroup,
  deleteSessionGroup as apiDeleteSessionGroup,
  moveSessionToGroup as apiMoveSessionToGroup,
  pinSession as apiPinSession,
  setPermissionMode,
  type AiSessionGroup,
  closeSession as apiCloseSession, reopenSession as apiReopenSession,
  deleteSession as apiDeleteSession, clearSession as apiClearSession,
  getMessages, sendMessage, setMessageFeedback, uploadFile, uploadSkill, listFiles, searchFiles,
  getChanges,
  getMcpServices,
  getCommands, postCommand, abortSession, undoToMessage, redoSession as apiRedoSession,
  forkSession as apiForkSession, getForkJob,
  compactSession as apiCompactSession,
  getSubtaskMessages,
  getLspFormatter,
  getPendingQuestion, replyQuestion, rejectQuestion,
  getPendingPermission, replyPermission, getSessionSkillFit,
  getRuntimeState,
  getSessionToolCalls,
  getTurns,
  createEventStream,
  type AiMessage, type AiContentPart, type AiFile, type ChangedFile, type McpServer,
  type LspServerStatus, type FormatterStatus,
  type PaletteCommand, type StreamStatus, type AgentInfo, type QuestionRequest,
  type PermissionRequest, type SessionToolCall, type SessionTurn, type RevertState,
  type ForkJobStatus,
} from '@/api/aiChat'
import { parseAgentMentions } from '@/utils/agentMentions'
import { latestTodosFromMessages, type TodoItem } from '@/utils/todos'
import { computeUsage, EMPTY_USAGE, type SessionUsage } from '@/utils/aiUsage'

interface SessionMeta {
  id: string
  title: string
  status?: string
  /** 会话级权限模式：ask=弹卡（默认）/ bypass=监听器自动放行（Task 2 端点） */
  permissionMode?: 'ask' | 'bypass'
  /** 分叉血缘（fork design §2.1）：分叉会话才有；源会话删除后为空 */
  parentSessionId?: string | null
  parentTitle?: string | null
  forkedFromMessageId?: string | null
}

/** 分叉作业进度（store 轮询态；完成后清空）。 */
export interface ForkJobState {
  jobId: string
  status: 'running' | 'done' | 'failed'
  phase: string | null
}

interface PendingAttachment {
  name: string
  path: string
}

/** 运行中插话的排队项：回合结束后按序自动发出（见 _drainQueue）。 */
interface QueuedMessage {
  localId: string
  content: string
  paths: string[]
}

/** P0 §8：发送/执行失败后可恢复的回合状态——保留原始输入供一键重试。 */
export interface TurnFailure {
  /** 服务端已落库的 user 消息 id（重试前先删掉，避免历史重复） */
  messageId?: string
  /** 结构化错误信息（面向用户展示） */
  message: string
  /** 原始输入文本 */
  content: string
  /** 原始附件路径（重试时一并重发） */
  paths: string[]
}

interface State {
  sessions: SessionMeta[]
  /** 轨迹分析会话（kind=trace_analysis，侧栏独立折叠分组，不与普通会话混排） */
  analysisSessions: Array<SessionMeta & { targetSessionId?: string | null }>
  /** 用户自定义分组（轨迹分析是系统分组，不在此列） */
  groups: AiSessionGroup[]
  /** sessionId → groupId（渲染分组归属；null/缺失 = 未分组） */
  sessionGroupId: Record<string, string | null>
  /** 会话置顶时间（ISO）；null/缺省=未置顶 */
  sessionPinnedAt: Record<string, string | null>
  /** sessionId → 是否历史归档（非置顶且超过闲置阈值；服务端判定） */
  sessionHistorical: Record<string, boolean>
  activeSessionId: string | null
  messages: Record<string, AiMessage[]>
  /** 会话历史是否还有更早消息未加载（服务端分页窗口之外，大数据量优化 §1.1） */
  hasMoreMessages: Record<string, boolean>
  /** 当前已加载消息里最早一条的 seq（"加载更早"的 before 游标） */
  oldestLoadedSeq: Record<string, number | null>
  /** 会话大纲：用户输入回合投影（GET /turns；spec 2026-10-25-session-outline §5） */
  turnsBySession: Record<string, SessionTurn[]>
  /** 大纲拉取失败标记（面板行内重试；失败保留旧列表） */
  turnsError: Record<string, boolean>
  streaming: Record<string, boolean>
  /** 分叉作业进度：源会话 id → {jobId,status,phase}（done/failed 后删除） */
  forkJobs: Record<string, ForkJobState>
  /**
   * 服务端真相的「回合在跑」会话集合（running-states 端点轮询维护）。
   * 本标签页的 streaming 只覆盖自己发出/订阅的回合；跨标签页、页面刷新后
   * 仍在跑的回合只有服务端知道。侧边栏状态图标取两者并集（isSessionRunning）。
   */
  runningSessions: Record<string, boolean>
  reasoning: Record<string, string>
  thinking: Record<string, boolean>
  attachments: Record<string, PendingAttachment[]>
  /**
   * Per-session model preference for the composer dropdown.
   * Empty string / missing key → use backend default (OPENCODE_MODEL env).
   * Persisted in localStorage by AiChatView (`check-manage:ai-chat:model:<sid>`).
   */
  modelBySession: Record<string, string>
  /**
   * Per-session reasoning-effort variant for the composer model (e.g.
   * low/high/max from /models[].variants). Empty string → model default.
   * Persisted in localStorage (`check-manage:ai-chat:variant:<sid>`).
   */
  variantBySession: Record<string, string>
  /**
   * Per-session agent preference for the composer dropdown.
   * Empty string / missing key → use backend default agent.
   * Persisted in localStorage (`check-manage:ai-chat:agent:<sid>`).
   */
  agentBySession: Record<string, string>
  /** Cached list of subagents fetched by AiChatView. Used to resolve @ mentions on send. */
  subagents: AgentInfo[]
  /**
   * 每个子代理的执行计划(todo 快照),由轮询从子会话消息中提取。
   * key: 父会话 id;内层 key: 子会话 id。子代理的 SSE 事件不流经前端,
   * 这里的数据靠 pollSubtaskTodos 的轻量 REST 轮询维护。
   */
  subtaskTodoGroups: Record<string, Record<string, SubtaskTodoGroup>>
  outputs: Record<string, AiFile[]>
  /** 用户上传到会话 uploads/ 目录的文件（与 agent 产出分开列示，实时刷新）。 */
  uploads: Record<string, AiFile[]>
  /**
   * @ 联想服务端搜索结果（含克隆仓库文件）。key: 会话 id。query 记录该结果
   * 对应的 @ 过滤词，palette 仅在 query 与当前 token 匹配时采用；请求本身由
   * AiChatView 防抖触发，过期响应在 action 里按 seq 丢弃。
   */
  mentionSearch: Record<string, { query: string; files: AiFile[] } | null>
  /** @ 联想搜索的请求序号（防过期响应覆盖新结果）。 */
  mentionSearchSeq: Record<string, number>
  /**
   * @ 联想采纳、但不在 loadFiles 全集里的文件（克隆仓库文件——list 扫描
   * 跳过嵌套仓库）。单独成组**不进 outputs**：outputs 同时喂文件抽屉的
   * 产出分组，混入会让抽屉瞬态多出仓库文件。这里只喂气泡 chip 渲染与
   * palette 本地回退；下一次 loadFiles 不清理（文件真实存在，chip 保留）。
   */
  mentionChips: Record<string, AiFile[]>
  changes: Record<string, ChangedFile[]>
  /** 会话全部工具调用时间线（根 + 子代理，agent_tool_calls 账本；大数据量 §1.1 的快查视图） */
  toolCalls: Record<string, SessionToolCall[]>
  toolCallsLoading: Record<string, boolean>
  paletteItems: Record<string, { commands: PaletteCommand[]; skills: PaletteCommand[] }>
  streamStatus: Record<string, StreamStatus>
  // Concurrent uploads (file + skill) used to clobber a single boolean; this is
  // a refcount so the spinner only clears when ALL in-flight uploads finish.
  uploadingCount: number
  /**
   * OpenCode's built-in interactive multi-choice tool, currently blocking the
   * turn on a user answer. Deliberately NOT part of `messages[sid]` content —
   * it's live turn state, driven by the dedicated `question.*` SSE events (see
   * _handleEvent) plus a REST rehydrate call on session open (SSE is fire-once
   * and would otherwise lose a question asked while disconnected).
   */
  pendingQuestion: Record<string, QuestionRequest | null>
  /**
   * 该会话全部挂起授权请求（队列）。一个回合里模型可能并发多个工具调用，
   * 每条工作区外访问都会各自产生一条 external_directory 询问——旧实现只
   * 存一条（后到覆盖先到），被覆盖的那条在 UI 上永不可见，OpenCode 侧却
   * 一直挂着等应答 → 回合静默卡死（2026-10-14 实测）。
   */
  pendingPermissions: Record<string, PermissionRequest[]>
  /**
   * bypass 会话的「已自动放行」chip 流水：permissionMode=bypass 的会话收到
   * permission.asked 时（后端监听器已自动放行），记成轻量提示而非授权卡片。
   * 元素带请求 id——同一询问被 SSE 爆发/重连重放时按 id 去重。新回合开始
   * （sendUserMessage）清空；视图可调 clearAutoApproved 主动清除。
   */
  autoApproved: Record<string, { id: string; permission: string; at: number }[]>
  fitSummary: Record<string, Array<{ defKind: string; defName: string; stepsTotal: number; stepsHit: number; score: number; status: string }> | null>
  /**
   * 运行中插话队列（TUI 的 mid-turn queueing）：streaming 时发送的消息不调
   * 接口，先挂在这里并渲染成带「排队中」标记的本地气泡；当前回合 session.idle
   * 后逐条发出。drain 点有二：session.idle 事件、SSE (重)连 open（补偿断线期
   * 错过的 idle）。
   */
  queuedBySession: Record<string, QueuedMessage[]>
  /**
   * 每会话 token 用量（F1 上下文水位线/成本感知）：由消息 meta 计算，
   * 会话打开 / 回合结束重算，message.updated 流式中就地刷新 contextTokens。
   */
  usageBySession: Record<string, SessionUsage>
  /**
   * P0 §8.2：发送失败后的可恢复失败态（错误卡 + 一键重试）。置非空时前端
   * 必须已清除 streaming/thinking；重试成功或开始新回合时清空。
   */
  turnFailure: Record<string, TurnFailure | null>
  /** P0 §12.3：停止生成请求进行中的会话（防重复点击/重复 abort）。 */
  aborting: Record<string, boolean>
  /** P0 §12.3：会话级操作进行中标记（close/delete 等防重复触发）。 */
  sessionOpBusy: Record<string, string | null>
  /** 撤销态（重做横幅数据源）：null = 无挂起撤销。服务端权威，本地只缓存。 */
  revertState: Record<string, RevertState | null>
  /** /undo 命令的输入框回填：视图 watch 后取走并置 null。 */
  composerRefill: Record<string, string | null>
  _stream: { close(): void } | null
  /** 当前 SSE 订阅所属的会话 id(批子会话 live-poll 的让位依据) */
  streamSid: string | null
  /** 页面后台/keep-alive 失活期间是否暂停了 SSE（恢复时重连并对账） */
  streamSuspended: boolean
}

let _streamingAssistantMsgId: Record<string, string | null> = {}
let _assistantMsgIds: Record<string, Set<string>> = {}
let _partIndexById: Record<string, Record<string, number>> = {}
let _reasoningByPart: Record<string, Record<string, string>> = {}
// messageID -> 真实子会话 id（来自 tool:'task' part 的 state.metadata.sessionId）
let _toolChildByMsg: Record<string, Record<string, string>> = {}
// messageID -> subtask part 的 part id（用于同消息去重/回补子会话 id）
let _subtaskPartByMsg: Record<string, Record<string, string>> = {}
// 新建会话是异步的（先走 createSession API 才切 activeSessionId）；期间用户
// 点发送会用旧 activeSessionId 把消息发进上一个会话。记录进行中的创建，
// sendUserMessage 先等它落定。
let _pendingNewSession: Promise<string> | null = null
// 子代理 todo 轮询进行中的会话(防重入;子代理的 SSE 事件不流经前端,
// 实测 1.18.30 下 446 帧全属父会话,所以走 REST 轻轮询)。
const _subTodoPolling: Record<string, boolean> = {}
// 平台会话 id → OpenCode 内部 sessionID 锚点（后端 SSE 订阅起点的
// session.hello 事件 / runtime-state 接口提供）。SSE 事件携带的 sessionID
// 是 OC 内部 id，与订阅用的平台 id 不同，事件归属路由据此判别父会话。
const _ocSidBySession: Record<string, string | null> = {}
// 平台会话 id → 已发现子代理的 OC sessionID 集（task part 的
// state.metadata.sessionId）。刻意不随 _resetStreamState 清空——跨回合的
// 归属判别需要它（子代理事件在多段委托/切回场景下随时可能到达）。
const _childSids: Record<string, Set<string>> = {}
// 平台会话 id → { 子会话 id: agent 名 }。授权气泡要标注来源（子代理发起的
// 询问浮到父会话 UI 时，用户得知道这条不是父级发起的）。同样不随回合清空。
const _childAgentBySid: Record<string, Record<string, string>> = {}
// session.revert 防抖定时器（撤销/重做/提交在爆发期会连发多帧，只重载一次）。
const _revertReloadTimers: Record<string, ReturnType<typeof setTimeout>> = {}
// 平台会话 id → 回合代号：每次 _beginTurn 自增。SSE 重连/打开会话的异步
// runtime-state 对账据此识别「查询期间已开了新回合」——陈旧 idle 响应不得
// 清掉新回合的 streaming，也不得把旧队列提前 drain 出去。
const _turnEpoch: Record<string, number> = {}

// 分叉轮询去重：同一源会话同一时刻只允许一个轮询 promise（双击/多入口共享）。
const _forkPromises = new Map<string, Promise<{
  sessionId: string; title: string | null; mode: string | null
}>>()
const _sleep = (ms: number) => new Promise<void>(r => setTimeout(r, ms))

/** 从事件 payload 提取该事件所属的 OpenCode sessionID（与后端
 * chat_persist.event_session_id 同构：props.sessionID / part / info）。 */
function _eventSessionId(data: any): string | null {
  if (!data || typeof data !== 'object') return null
  if (typeof data.sessionID === 'string' && data.sessionID) return data.sessionID
  for (const k of ['part', 'info'] as const) {
    const v = data[k]
    if (v && typeof v === 'object' && typeof v.sessionID === 'string' && v.sessionID) {
      return v.sessionID
    }
  }
  return null
}

/** 该事件是否来自子代理/无关会话（而非本流订阅的父会话）。有 OC 锚点时
 * sessionID ≠ 锚点即外部事件——后端代理已滤掉无关会话，能到达这里的
 * 「未知 id」只可能是子代理（如发现事件被角落路径丢弃时）；无锚点
 * （旧后端/锚点获取失败）退化为按已发现的子代理 id 判别。 */
function _isForeignEvent(sid: string, evSid: string | null): boolean {
  if (!evSid) return false
  const oc = _ocSidBySession[sid]
  if (oc) return evSid !== oc
  return _childSids[sid]?.has(evSid) ?? false
}

export interface SubtaskTodoGroup {
  childSid: string
  agent: string | null
  description: string | null
  status: 'running' | 'completed' | 'failed'
  /** 委托气泡所在父消息下标(todo 定位按钮的跳转锚点) */
  delegateMsgIdx: number
  todos: TodoItem[] | null
}

export const useAiChatStore = defineStore('aiChat', {
  state: (): State => ({
    sessions: [],
    analysisSessions: [],
    groups: [],
    sessionGroupId: {},
    sessionPinnedAt: {},
    sessionHistorical: {},
    activeSessionId: null,
    messages: {},
    hasMoreMessages: {} as Record<string, boolean>,
    oldestLoadedSeq: {} as Record<string, number | null>,
    turnsBySession: {} as Record<string, SessionTurn[]>,
    turnsError: {} as Record<string, boolean>,
    streaming: {},
    /** 分叉作业进度：sourceSessionId → {jobId,status,phase}（完成后删除） */
    forkJobs: {} as Record<string, ForkJobState>,
    runningSessions: {},
    reasoning: {},
    thinking: {},
    attachments: {},
    modelBySession: {},
    variantBySession: {} as Record<string, string>,
    agentBySession: {} as Record<string, string>,
    subagents: [] as AgentInfo[],
    subtaskTodoGroups: {} as Record<string, Record<string, SubtaskTodoGroup>>,
    outputs: {},
    uploads: {},
    mentionSearch: {},
    mentionSearchSeq: {},
    mentionChips: {},
    changes: {} as Record<string, ChangedFile[]>,
    toolCalls: {} as Record<string, SessionToolCall[]>,
    toolCallsLoading: {} as Record<string, boolean>,
    paletteItems: {} as Record<string, { commands: PaletteCommand[]; skills: PaletteCommand[] }>,
    streamStatus: {} as Record<string, StreamStatus>,
    uploadingCount: 0,
    pendingQuestion: {},
    pendingPermissions: {},
    autoApproved: {},
    fitSummary: {},
    queuedBySession: {} as Record<string, QueuedMessage[]>,
    usageBySession: {} as Record<string, SessionUsage>,
    turnFailure: {} as Record<string, TurnFailure | null>,
    aborting: {} as Record<string, boolean>,
    sessionOpBusy: {} as Record<string, string | null>,
    revertState: {},
    composerRefill: {},
    _stream: null,
    streamSid: null,
    streamSuspended: false,
  }),

  getters: {
    activeMessages(state): AiMessage[] {
      return state.activeSessionId ? state.messages[state.activeSessionId] ?? [] : []
    },
    isStreaming(state): boolean {
      return state.activeSessionId ? !!state.streaming[state.activeSessionId] : false
    },
    /** 侧边栏「执行中」判定：本标签页在流 ＋ 服务端监听仍活的回合（并集）。 */
    isSessionRunning(state) {
      return (id: string) => !!(state.streaming[id] || state.runningSessions[id])
    },
    activeAttachments(state): PendingAttachment[] {
      return state.activeSessionId ? state.attachments[state.activeSessionId] ?? [] : []
    },
    activeOutputs(state): AiFile[] {
      return state.activeSessionId ? state.outputs[state.activeSessionId] ?? [] : []
    },
    activeUploads(state): AiFile[] {
      return state.activeSessionId ? state.uploads[state.activeSessionId] ?? [] : []
    },
    /** 当前会话的 @ 联想服务端搜索结果（query 匹配由 view 校验）。 */
    activeMentionSearch(state): { query: string; files: AiFile[] } | null {
      return state.activeSessionId ? state.mentionSearch[state.activeSessionId] ?? null : null
    },
    activeMentionChips(state): AiFile[] {
      return state.activeSessionId ? state.mentionChips[state.activeSessionId] ?? [] : []
    },
    activeChanges(state): ChangedFile[] {
      return state.activeSessionId ? state.changes[state.activeSessionId] ?? [] : []
    },
    activeStreamStatus(state): StreamStatus {
      return state.activeSessionId ? state.streamStatus[state.activeSessionId] ?? 'closed' : 'closed'
    },
    uploading(state): boolean {
      return state.uploadingCount > 0
    },
    activePendingQuestion(state): QuestionRequest | null {
      return state.activeSessionId ? state.pendingQuestion[state.activeSessionId] ?? null : null
    },
    activePendingPermission(state): PermissionRequest | null {
      const list = state.activeSessionId
        ? state.pendingPermissions[state.activeSessionId] ?? [] : []
      return list[0] ?? null
    },
    /** 队列里除当前卡片外还剩几条（同回合并发的多个外部目录询问）。 */
    activePendingPermissionExtra(state): number {
      const list = state.activeSessionId
        ? state.pendingPermissions[state.activeSessionId] ?? [] : []
      return Math.max(0, list.length - 1)
    },
    activeUsage(state): SessionUsage {
      return state.activeSessionId
        ? state.usageBySession[state.activeSessionId] ?? { ...EMPTY_USAGE }
        : { ...EMPTY_USAGE }
    },
    activeTurnFailure(state): TurnFailure | null {
      return state.activeSessionId ? state.turnFailure[state.activeSessionId] ?? null : null
    },
    activeAborting(state): boolean {
      return state.activeSessionId ? !!state.aborting[state.activeSessionId] : false
    },
    /** 置顶会话（按置顶时间倒序）；置顶的会话不进未分组/分组列表 */
    pinnedSessions(state) {
      return state.sessions
        .filter(s => state.sessionPinnedAt[s.id])
        .sort((a, b) =>
          (state.sessionPinnedAt[b.id] || '').localeCompare(state.sessionPinnedAt[a.id] || ''))
    },
    /** 历史会话（非置顶且超过闲置阈值）；保持服务端顺序（last_active 倒序） */
    historicalSessions(state) {
      return state.sessions.filter(
        s => state.sessionHistorical[s.id] && !state.sessionPinnedAt[s.id])
    },
  },

  actions: {
    async loadSessions() {
      const { sessions, groups, analysisSessions } = await listSessions()
      this.sessions = sessions.map(s => ({
        id: s.id, title: s.title, status: s.status,
        permissionMode: s.permissionMode,
        parentSessionId: s.parentSessionId ?? null,
        parentTitle: s.parentTitle ?? null,
        forkedFromMessageId: s.forkedFromMessageId ?? null }))
      this.sessionGroupId = Object.fromEntries(
        sessions.map(s => [s.id, s.groupId ?? null]))
      this.sessionPinnedAt = Object.fromEntries(
        sessions.map(s => [s.id, s.pinnedAt ?? null]))
      this.sessionHistorical = Object.fromEntries(
        sessions.map(s => [s.id, !!s.historical]))
      this.groups = groups || []
      this.analysisSessions = (analysisSessions || []).map(s => ({
        id: s.id, title: s.title, status: s.status,
        targetSessionId: s.targetSessionId ?? null,
      }))
    },

    /** 侧边栏状态图标的数据源：整体替换，轮询失败静默（保留旧值，下轮收敛）。
     * 集合未变时跳过赋值——5s 轮询每次都以新对象身份替换会让整个 AiChatView
     * （3100 行单组件）每 5s 全量重渲染一次（e2e 实测每次 ~2.2s 主线程冻结，
     * 实时 UI（错误卡/徽标/SSE 流）被系统性推迟）。 */
    async refreshRunningSessions() {
      try {
        const { runningSessionIds } = await getRunningSessions()
        const next: Record<string, boolean> = {}
        for (const id of runningSessionIds || []) next[id] = true
        const cur = this.runningSessions
        const curIds = Object.keys(cur)
        const nextIds = Object.keys(next)
        if (curIds.length === nextIds.length && nextIds.every(id => cur[id])) return
        this.runningSessions = next
      } catch { /* 指示器尽力而为，不打扰用户 */ }
    },

    // ── 自定义分组 ───────────────────────────────────────────────────────
    // 置顶会话不进未分组/分组列表（它们单独展示在侧栏置顶区）
    groupedSessions(groupId: string | null) {
      return this.sessions.filter(
        s => (this.sessionGroupId[s.id] ?? null) === groupId
          && !this.sessionPinnedAt[s.id]
          && !this.sessionHistorical[s.id])
    },
    async createGroup(name: string, icon?: string) {
      const g = await createSessionGroup(name, icon)
      await this.loadSessions()
      return g
    },
    async renameGroup(gid: string, name: string, icon?: string) {
      await apiRenameSessionGroup(gid, name, icon)
      await this.loadSessions()
    },
    async deleteGroup(gid: string) {
      await apiDeleteSessionGroup(gid)
      await this.loadSessions()
    },
    async moveSession(sid: string, groupId: string | null) {
      await apiMoveSessionToGroup(sid, groupId)
      this.sessionGroupId[sid] = groupId
      await this.loadSessions()
    },
    async pinSession(sid: string, pinned: boolean) {
      await apiPinSession(sid, pinned)
      await this.loadSessions()
    },

    async startNewSession(projectMenuId?: string) {
      // 并发新建去重：view 的「新建会话」与 send() 的 `if (!activeId) newSession()`
      // 可能在同一创建请求未落定时先后触发——共享同一个请求（否则会发两次
      // POST /sessions，后端 `_pending_` 占位曾撞 UNIQUE 500，且 active 会话被
      // 后到响应覆盖）。
      if (_pendingNewSession) return _pendingNewSession
      const pending = (async () => {
        const meta = await createSession(projectMenuId)
        this.sessions.unshift({ id: meta.id, title: meta.title, permissionMode: 'ask' as const })
        this.activeSessionId = meta.id
        this.messages[meta.id] = []
        this.streaming[meta.id] = false
        this.attachments[meta.id] = []
        this._resetStreamState(meta.id)
        const history = await getMessages(meta.id)
        this._adoptHistory(meta.id, history)
        this._recomputeUsage(meta.id)
        this.loadPaletteItems(meta.id)
        this._openStream(meta.id)
        return meta.id
      })()
      _pendingNewSession = pending
      try {
        return await pending
      } finally {
        if (_pendingNewSession === pending) _pendingNewSession = null
      }
    },

    async openSession(id: string, opts: { stream?: boolean } = {}) {
      // Always (re)load palette items so a transient backend hiccup during the
      // first load doesn't leave the "/" dropdown empty forever — earlier path
      // only ran this once and the early-return then masked the failure.
      this.loadPaletteItems(id)
      if (this.activeSessionId === id && this.messages[id]) return
      this.activeSessionId = id
      this.attachments[id] = this.attachments[id] ?? []
      this.streaming[id] = this.streaming[id] ?? false
      this._resetStreamState(id)
      const history = await getMessages(id, { limit: 200 })
      // 打开会话会刷新服务端 last_active_at（_load_session_for_user）——
      // 历史归档按活跃时间动态判定，这里同步清标记，侧栏立即回到常用列表。
      this.sessionHistorical[id] = false
      this._adoptHistory(id, history)
      this._recomputeUsage(id)
      this.loadFiles(id)
      this.loadChanges(id)
      this.loadToolCalls(id)
      this.loadPaletteItems(id)
      this.loadPendingQuestion(id)
      this.loadPendingPermission(id)
      this.loadSessionSkillFit(id)
      void this.loadTurns(id)
      // 批子会话由 worker 驱动、浏览器中途打开：SSE 订阅起点由后端补发
      // 进行中回合的快照爆发（message.updated 带 snapshot 标记 →
      // _adoptStreamTarget 收编流式目标 + 置 streaming），因此轮询守卫
      // （reloadMessages）对它同样有效；轮询只在流未订阅/重连中降级启用。
      if (opts.stream === false) this._closeStream()
      else {
        this._openStream(id)
        // 切回会话（新开流，非重连）同样对账一次：离开期间回合可能已结束
        // 而爆发缺席（最近一条 assistant 已完成 → 后端不发爆发），门禁空转
        // 会把视图冻结在离开前的半截回合——runtime-state 对账收敛到持久化
        // 终态（2026-10-11 子代理区块「切回不刷新」缺陷）。
        void this._syncAfterReconnect(id)
      }
    },

    // Re-fetch the persisted messages for `id` and adopt them. Used to live-poll
    // a batch child whose SSE stream is absent/reconnecting (its work is
    // persisted incrementally server-side by the worker). No-op if the session
    // is no longer active or the SSE stream is live-streaming a turn — the
    // streamed part indices point into the in-memory array, and a wholesale
    // replace would make subsequent live events write through stale indices
    // (blanking tool/subtask bubbles). Degrading (reconnect/no-stream) drops
    // the stream state first: stale events can't corrupt the adopted view, and
    // the subscribe-time snapshot burst re-adopts the target on reconnect.
    async reloadMessages(id: string) {
      if (this.activeSessionId !== id || this._streamLive(id)) return
      try {
        const history = await getMessages(id, { limit: 200 })
        // fetch 期间流可能已恢复并收编流式目标——再次让位，放弃这次降级整替
        if (this.activeSessionId !== id || this._streamLive(id)) return
        if (this.streaming[id]) {
          this.streaming[id] = false
          this.thinking[id] = false
          this._resetStreamState(id)
        }
        // 按窗口合并而非整体替换（大数据量优化 §1.1）：用户"加载更早"前置的
        // 历史消息保留；服务端为空（clear）时以服务端为准。
        this._mergeHistoryWindow(id, history)
        this._recomputeUsage(id)
      } catch { /* non-fatal */ }
    },

    /** 该会话当前是否由 SSE 实时驱动一个进行中的回合（整替消息数组不安全）。 */
    _streamLive(id: string): boolean {
      return !!(this.streaming[id] && this.streamSid === id
        && this.streamStatus[id] !== 'reconnecting')
    },

    /** 加载更早的历史消息（before 游标向前翻页，按 seq 时序）。返回是否真的加载到。 */
    async loadOlderMessages(id: string): Promise<boolean> {
      const before = this.oldestLoadedSeq[id]
      if (!before) return false
      try {
        const history = await getMessages(id, { before: String(before), limit: 200 })
        return this._prependOlderWindow(id, history)
      } catch { return false }
    },

    /** 把一页更早历史前插进消息数组并推进游标（loadOlderMessages /
     *  ensureLoadedUntil 共用；前插保证消息流连续，流式目标按 id 定位不受影响）。 */
    _prependOlderWindow(id: string, history: { messages: AiMessage[]; hasMore?: boolean }): boolean {
      if (!history.messages.length) {
        this.hasMoreMessages[id] = false
        return false
      }
      this.messages[id] = [...history.messages, ...(this.messages[id] ?? [])]
      this.hasMoreMessages[id] = !!history.hasMore
      this.oldestLoadedSeq[id] = history.messages[0]?.seq ?? this.oldestLoadedSeq[id]
      return true
    },

    /** 大纲/搜索定位（spec §5）：把历史窗口向前加载到覆盖 targetSeq 为止
     *  （1000/页）。返回 targetSeq 对应消息是否已在内存窗口中。 */
    async ensureLoadedUntil(id: string, targetSeq: number): Promise<boolean> {
      while ((this.oldestLoadedSeq[id] ?? 0) > targetSeq) {
        const before = this.oldestLoadedSeq[id]
        if (before == null) break
        let history: { messages: AiMessage[]; hasMore?: boolean }
        try {
          history = await getMessages(id, { before: String(before), limit: 1000 })
        } catch { break }
        const ok = this._prependOlderWindow(id, history)
        if (!ok || this.oldestLoadedSeq[id] === before) break  // 游标不动 → 防死循环
        if (this.hasMoreMessages[id] === false) break  // hasMore=false → 历史已到头，不再翻页
      }
      return (this.messages[id] ?? []).some(m => m.seq === targetSeq)
    },

    /** 会话大纲：拉取用户回合投影；失败保留旧列表并标记错误（面板行内重试）。 */
    async loadTurns(id: string) {
      try {
        const { turns } = await getTurns(id)
        this.turnsBySession[id] = turns
        this.turnsError[id] = false
      } catch {
        this.turnsError[id] = true
      }
    },

    /** 尚未发出的排队插话气泡（服务端历史里没有它们——从未发送，id 是
     *  本地 local_*）。任何整替/合并历史窗口的路径都要把它们原样接回尾部，
     *  否则 keep-alive 切页签后的重连对账/切回会话会吞掉排队气泡。 */
    _pendingQueuedBubbles(id: string): AiMessage[] {
      const queue = this.queuedBySession[id]
      if (!queue?.length) return []
      const ids = new Set(queue.map(q => q.localId))
      return (this.messages[id] ?? []).filter(m => ids.has(m.id))
    },

    /** 采用一次服务端拉取作为该会话的完整消息窗口（初始加载/清空后）。 */
    _adoptHistory(id: string, history: { messages: AiMessage[]; hasMore?: boolean }) {
      const pending = this._pendingQueuedBubbles(id)
      this.messages[id] = pending.length
        ? [...history.messages, ...pending]
        : history.messages
      this.hasMoreMessages[id] = !!history.hasMore
      this.oldestLoadedSeq[id] = history.messages[0]?.seq ?? null
      this.revertState[id] = (history as { revert?: RevertState | null }).revert ?? null
    },

    /** 把服务端最新窗口合并进内存：保留窗口之前已加载的更早历史。 */
    _mergeHistoryWindow(id: string, history: { messages: AiMessage[]; hasMore?: boolean }) {
      if (!history.messages.length) {
        this._adoptHistory(id, history)  // 服务端空（clear）→ 以服务端为准
        return
      }
      const windowFirst = history.messages[0]
      const existing = this.messages[id] ?? []
      // 排队气泡没有 seq（从未落库），不能混进「更早历史」前置段——单独
      // 取出接回尾部，与 _adoptHistory 一致。
      const pending = this._pendingQueuedBubbles(id)
      const pendingIds = new Set(pending.map(m => m.id))
      const older = existing.filter(
        m => !pendingIds.has(m.id) && m.seq != null && m.seq < (windowFirst.seq ?? 0))
      if (older.length > 0) {
        // 用户已手动加载过更早历史：保留前置段；分页判定以最近一次加载为准
        this.messages[id] = [...older, ...history.messages, ...pending]
        this.oldestLoadedSeq[id] = older[0]?.seq ?? windowFirst.seq ?? null
      } else {
        this.messages[id] = pending.length
          ? [...history.messages, ...pending]
          : history.messages
        this.hasMoreMessages[id] = !!history.hasMore
        this.oldestLoadedSeq[id] = windowFirst.seq ?? null
      }
    },

    async loadFiles(id: string) {
      try {
        const { files } = await listFiles(id)
        // 产出文件 surfaces everything the agent generated: files written to
        // outputs/ AND files written directly under the workspace root.
        this.outputs[id] = files.filter(f => f.dir !== 'uploads')
        // 用户上传的输入文件（uploads/）单独成组，上传后实时可见。
        this.uploads[id] = files.filter(f => f.dir === 'uploads')
      } catch { /* non-fatal */ }
    },

    /**
     * @ 联想服务端搜索（含克隆仓库文件，listFiles 扫描跳过嵌套仓库）。
     * 结果记 query 落 mentionSearch[sid]；响应返回时若已有更新的请求在途
     * （seq 不匹配）则丢弃，防止慢响应覆盖新 query 的结果。失败非致命——
     * palette 回退本地 filterFileItems。
     */
    async searchMentionFiles(id: string, q: string) {
      const seq = (this.mentionSearchSeq[id] ?? 0) + 1
      this.mentionSearchSeq[id] = seq
      try {
        const { files } = await searchFiles(id, q)
        if (this.mentionSearchSeq[id] !== seq) return   // 过期响应
        this.mentionSearch[id] = { query: q, files }
      } catch { /* non-fatal */ }
    },

    /** 把 @ 采纳的文件（可能来自服务端搜索，不在 loadFiles 全集里）记入
     *  mentionChips（不进 outputs——那是文件抽屉产出分组的数据源，混入会
     *  让抽屉瞬态多出仓库文件）。供气泡 chip（knownPaths）与本地回退解析。 */
    ensureMentionFile(id: string, f: AiFile) {
      const list = this.mentionChips[id] ?? (this.mentionChips[id] = [])
      const dup = list.some(x => x.path === f.path)
        || (this.uploads[id] ?? []).some(x => x.path === f.path)
        || (this.outputs[id] ?? []).some(x => x.path === f.path)
      if (!dup) list.push({ ...f })
    },

    async loadChanges(id: string): Promise<boolean> {
      try {
        const { changes, ok } = await getChanges(id)
        // A failed/incomplete scan returns ok=false with a possibly-empty list.
        // Never let that wipe a panel that already has entries — keep the last
        // good list so a transient git error doesn't make changes "disappear".
        if (ok === false && (this.changes[id]?.length ?? 0) > 0) return false
        this.changes[id] = changes
        return ok !== false
      } catch { /* non-fatal: keep existing list */ return false }
    },

    /** 会话全部工具调用（根 + 子代理，账本时间线；落账时机=批持久化/交互收敛，
     *  进行中回合需手动刷新）。tool 空 = 全部。 */
    async loadToolCalls(id: string, tool?: string): Promise<boolean> {
      this.toolCallsLoading[id] = true
      try {
        const { calls } = await getSessionToolCalls(id, tool)
        this.toolCalls[id] = calls
        return true
      } catch { return false }
      finally { this.toolCallsLoading[id] = false }
    },

    /** 清空会话的本地运行状态（消息/变更/产出/工具调用）——批任务重新执行
     *  后调用：服务端已清空重置，本地内存若不跟上会继续渲染上一轮残留。
     *  之后批子会话的轮询（reloadMessages）按窗口合并语义自动收敛到空/新轮。 */
    resetSessionRunState(id: string) {
      this.messages[id] = []
      this.hasMoreMessages[id] = false
      this.oldestLoadedSeq[id] = null
      this.changes[id] = []
      this.outputs[id] = []
      this.uploads[id] = []
      this.toolCalls[id] = []
      this.revertState[id] = null
      this._resetStreamState(id)
    },

    async loadPaletteItems(id: string) {
      try {
        const { commands, skills } = await getCommands(id)
        this.paletteItems[id] = { commands, skills }
      } catch { /* non-fatal; palette shows builtin only */ }
    },
    isOpencodeCommand(id: string, name: string): boolean {
      const n = name.toLowerCase()
      return (this.paletteItems[id]?.commands ?? []).some((c) => c.name.toLowerCase() === n)
    },
    async runCommand(id: string, name: string, args: string) {
      const shown = '/' + name + (args ? ' ' + args : '')
      ;(this.messages[id] ?? (this.messages[id] = [])).push({
        id: 'local_' + Date.now(), role: 'user', content: [{ type: 'text', text: shown }],
      })
      this.streaming[id] = true
      this.thinking[id] = true
      this._resetStreamState(id)
      await postCommand(id, name, args)
      // 命令提交成功 → 撤销/重做窗口关闭（与发送同一提交点语义）
      this.revertState[id] = null
    },

    async abortStreaming() {
      const sid = this.activeSessionId
      if (!sid || !this.streaming[sid]) return
      // P0 §12.3 防重复：停止请求进行中禁止再次触发（重复 abort 无害但会让
      // 按钮闪烁/产生多余请求）。
      if (this.aborting[sid]) return
      this.aborting[sid] = true
      try { await abortSession(sid) } catch { /* SSE.idle clears state regardless */ }
      finally { this.aborting[sid] = false }
      // optimistic UI: clear locally; session.idle event will re-affirm
      this.streaming[sid] = false
      this.thinking[sid] = false
    },

    async loadPendingQuestion(id: string) {
      try {
        const { data } = await getPendingQuestion(id)
        this.pendingQuestion[id] = data
      } catch { /* best-effort: don't block session open on this */ }
    },

    async loadSessionSkillFit(id: string) {
      try {
        const { data } = await getSessionSkillFit(id)
        this.fitSummary[id] = data
      } catch { /* best-effort */ }
    },

    async loadPendingPermission(id: string) {
      // 服务端真相对账。事件是最新通道，但会漏（断线窗口、旧后端的订阅
      // 细节），所以每次会话打开/重连/idle 都核一遍。
      const before = new Set((this.pendingPermissions[id] ?? []).map((x) => x.id))
      try {
        const { data, items } = await getPendingPermission(id)
        const server = (items && items.length ? items : (data ? [data] : [])) as PermissionRequest[]
        const serverIds = new Set(server.map((x) => x.id))
        const local = this.pendingPermissions[id] ?? []
        // 请求发起前就在本地的、服务端已不再列的 → 已应答/失效，去掉；
        // 请求期间才到的（不在 before）保留，避免与实时事件竞态丢卡。
        const fresh = local.filter((x) => !serverIds.has(x.id) && !before.has(x.id))
        this.pendingPermissions[id] = [...server, ...fresh]
      } catch { /* best-effort: don't block session open on this */ }
    },

    /** 清空挂起授权（批子会话守卫：无人值守会话不允许 ask，OC 侧自动拒绝）。 */
    clearPendingRequests(id: string) {
      this.pendingPermissions[id] = []
    },

    async answerPendingPermission(sid: string, requestId: string,
                                  response: 'once' | 'always' | 'reject') {
      const list = this.pendingPermissions[sid] ?? []
      if (!list.some((p) => p.id === requestId)) return
      // 失败原样上抛（404 已被别处应答/网络错误）：卡片据此复位 busy 并留在
      // 屏幕上，不能悄悄清掉——那会让回合继续挂着而 UI 已无入口。
      await replyPermission(sid, requestId, response)
      // 乐观：清掉已答的这条；permission.replied echo 也会做一次
      this.pendingPermissions[sid] = (this.pendingPermissions[sid] ?? [])
        .filter((p) => p.id !== requestId)
    },

    async answerPendingQuestion(sid: string, answers: string[][]) {
      const q = this.pendingQuestion[sid]
      if (!q) return
      await replyQuestion(sid, q.id, answers)
      // optimistic: don't wait for the question.replied echo (also handles it,
      // for the multi-tab case, but the local answerer sees it clear now).
      this.pendingQuestion[sid] = null
    },

    async rejectPendingQuestion(sid: string) {
      const q = this.pendingQuestion[sid]
      if (!q) return
      await rejectQuestion(sid, q.id)
      this.pendingQuestion[sid] = null
    },

    async showMcpServices() {
      const sid = this.activeSessionId
      if (!sid) return
      let servers: McpServer[] = []
      try {
        const res = await getMcpServices(sid)
        servers = res.error ? [] : res.servers
      } catch { /* leave empty; the block renders 无法获取 */ }
      ;(this.messages[sid] ?? (this.messages[sid] = [])).push({
        id: 'mcp_' + Date.now(),
        role: 'assistant',
        content: [{ type: 'mcp_services', servers }],
      })
    },

    async showLspFormatter() {
      const sid = this.activeSessionId
      if (!sid) return
      let lsp: LspServerStatus[] = []
      let formatters: FormatterStatus[] = []
      let error: string | undefined
      try {
        const res = await getLspFormatter(sid)
        lsp = res.lsp
        formatters = res.formatters
      } catch (e) {
        error = '无法获取（OpenCode 不可用）'
      }
      ;(this.messages[sid] ?? (this.messages[sid] = [])).push({
        id: 'lsp_' + Date.now(),
        role: 'assistant',
        content: [{ type: 'lsp_formatter', lsp, formatters, error }],
      })
    },

    appendMessage(id: string, msg: AiMessage) {
      ;(this.messages[id] ?? (this.messages[id] = [])).push(msg)
    },

    /** 从消息 meta 重算会话用量（上下文水位线/累计 token）。幂等。 */
    _recomputeUsage(sid: string) {
      this.usageBySession[sid] = computeUsage(this.messages[sid])
    },

    async renameSession(id: string, title: string) {
      await apiRenameSession(id, title)
      const s = this.sessions.find(x => x.id === id)
      if (s) s.title = title
    },

    async sendUserMessage(content: string) {
      if (_pendingNewSession) {
        try { await _pendingNewSession } catch { /* 创建失败就用当前会话继续 */ }
      }
      if (!this.activeSessionId) throw new Error('no active session')
      const sid = this.activeSessionId
      // 新回合开始：上一回合的 bypass 自动放行 chip 消散（若会话仍处 bypass，
      // 本回合新的询问会重新记 chip）。
      this.autoApproved[sid] = []
      const pending = this.attachments[sid] ?? []
      const parts: AiContentPart[] = []
      if (content) parts.push({ type: 'text', text: content })
      for (const a of pending) parts.push({ type: 'file', name: a.name, path: a.path })

      const localId = 'local_' + Date.now()
      const paths = pending.map(a => a.path)
      this.attachments[sid] = []
      // 运行中插话（TUI mid-turn queueing）：当前回合没结束就不调发送接口，
      // 挂进队列等 session.idle 后自动发出；气泡先渲染，带「排队中」标记。
      if (this.streaming[sid]) {
        this.messages[sid].push({ id: localId, role: 'user', content: parts, queued: true })
        ;(this.queuedBySession[sid] ?? (this.queuedBySession[sid] = [])).push({ localId, content, paths })
        return
      }
      this.messages[sid].push({ id: localId, role: 'user', content: parts })
      this.turnFailure[sid] = null  // 新回合开始：上一次失败卡随之收起
      this._beginTurn(sid)
      try {
        await this._transmitUserMessage(sid, content, paths, localId)
      } catch (e: unknown) {
        // P0 §8.2：发送失败必须收敛——清除 streaming/thinking（输入区不能
        // 长期显示"正在回复"）、移除未确认的本地气泡、保留原始输入供一键重试。
        // 不自动重复提交。
        this._failTurn(sid, e, content, paths, localId)
      }
    },

    /** 记录发送失败并收敛回合状态（P0 §8.2）。 */
    _failTurn(sid: string, err: unknown, content: string, paths: string[], localId?: string) {
      this.streaming[sid] = false
      this.thinking[sid] = false
      // 移除本地乐观气泡（服务端若已落库，重试时会按 messageId 清理）
      if (localId) {
        const arr = this.messages[sid] ?? []
        const idx = arr.findIndex(m => m.id === localId)
        if (idx >= 0) this.messages[sid].splice(idx, 1)
      }
      const ax = err as { response?: { data?: { error?: { code?: string; message?: string; messageId?: string } | string } }; message?: string }
      const raw = ax?.response?.data?.error
      const message = (typeof raw === 'string' ? raw : raw?.message)
        || ax?.message || '本轮发送失败'
      const messageId = typeof raw === 'object' ? raw?.messageId : undefined
      this.turnFailure[sid] = { messageId, message, content, paths }
    },

    /** 一键重试上一轮失败的发送（P0 §8.2）：先清理服务端已落库的孤儿 user
     *  消息，再按原内容重新发送。不产生重复回合。 */
    async retryFailedTurn() {
      const sid = this.activeSessionId
      const failure = sid ? this.turnFailure[sid] : null
      if (!sid || !failure) return
      this.turnFailure[sid] = null
      if (failure.messageId) {
        // 失败清理同样走 undo 核心（服务端拒绝即保留现场，不本地硬裁）
        try { await this.undoFromMessage(sid, failure.messageId) } catch { /* best-effort */ }
        const arr = this.messages[sid] ?? []
        const idx = arr.findIndex(m => m.id === failure.messageId)
        if (idx >= 0) this.messages[sid] = arr.slice(0, idx)
      }
      await this.sendUserMessage(failure.content)
    },

    _beginTurn(sid: string) {
      _turnEpoch[sid] = (_turnEpoch[sid] ?? 0) + 1
      // 若 SSE 因后台/离页被暂停：发消息即恢复订阅（快照爆发 + runtime-state
      // 对账走既有重连路径），避免新回合的流式事件收不到。
      if (this.streamSuspended && this.activeSessionId === sid) {
        this.streamStatus[sid] = 'reconnecting'
        this._openStream(sid)
      }
      this.streaming[sid] = true
      this.reasoning[sid] = ''
      this.thinking[sid] = true
      this._resetStreamState(sid)
    },

    async _transmitUserMessage(sid: string, content: string, paths: string[], localId: string) {
      // Per-session model preference, persisted in localStorage by AiChatView.
      // Empty string → backend falls back to OPENCODE_MODEL config (which itself
      // may be empty, in which case OpenCode picks its own default).
      const model = this.modelBySession[sid] || ''
      const variant = this.variantBySession[sid] || ''
      const agent = this.agentBySession[sid] || ''
      const known = new Set(this.subagents.map((a) => a.name))
      const agentMentions = parseAgentMentions(content, known)
      const { messageId } = await sendMessage(
        sid, content, paths, model, agent, agentMentions, variant)
      // 会话仍用默认标题时，后端在首条消息落库时已把它改成首条用户输入；
      // 本地同步一次，侧栏无需等下一次列表刷新才显示（用户改过标题则不覆盖）。
      const s = this.sessions.find(x => x.id === sid)
      if (s && (!s.title || s.title === '新会话')) {
        const text = content.replace(/\s+/g, ' ').trim()
          || (paths[0] ? paths[0].split('/').pop() || '' : '')
        if (text) s.title = text.slice(0, 500)
      }
      // 新回合提交成功 → 撤销/重做窗口关闭（服务端已在提交点清撤销态）
      this.revertState[sid] = null
      // adopt the real DB id so Edit/Retry can target this row server-side
      const msg = this.messages[sid].find((m) => m.id === localId)
      if (msg && messageId) msg.id = messageId
    },

    _drainQueue(sid: string) {
      if (this.streaming[sid]) return
      const queue = this.queuedBySession[sid]
      if (!queue?.length) return
      const item = queue.shift()!
      // 排队气泡转为正常发送：去掉标记、复用本地 id（sendMessage 成功后仍会被
      // 替换成真实 DB id，与普通发送一致）。
      const msg = this.messages[sid]?.find((m) => m.id === item.localId)
      if (msg) delete msg.queued
      this._beginTurn(sid)
      this._transmitUserMessage(sid, item.content, item.paths, item.localId)
        .catch((e: unknown) => {
          // P0 §8.2：补发失败同样收敛为可重试失败态，而不是永远"正在回复"。
          this._failTurn(sid, e, item.content, item.paths, item.localId)
        })
    },

    /**
     * 撤回一条尚未发出的运行中插话：从队列和本地消息列表移除，返回被移除项
     * （供 UI 回填输入框/附件）。已被 _drainQueue 取走的消息返回 null。
     */
    cancelQueuedMessage(sid: string, localId: string): QueuedMessage | null {
      const queue = this.queuedBySession[sid]
      const idx = queue ? queue.findIndex((q) => q.localId === localId) : -1
      const item = idx >= 0 ? queue!.splice(idx, 1)[0] : null
      const msgs = this.messages[sid]
      if (msgs) {
        const mi = msgs.findIndex((m) => m.id === localId)
        if (mi >= 0) msgs.splice(mi, 1)
      }
      return item
    },

    /** 把撤回/编辑的排队消息附件放回待发送区（同路径去重）。 */
    restoreAttachments(sid: string, files: { name: string; path: string }[]) {
      const cur = this.attachments[sid] ?? (this.attachments[sid] = [])
      for (const f of files) {
        if (!cur.some((x) => x.path === f.path)) cur.push({ name: f.name, path: f.path })
      }
    },

    /** 真撤销到某条用户消息之前（服务端权威：以响应窗口为准）。失败上抛。
     *  响应载荷顶层即 { deleted, revert, messages }（request 拦截器已解包
     *  axios data，与 sendMessage 的消费形态一致，无 data 包装层）。 */
    async undoFromMessage(id: string, msgId: string) {
      const res = await undoToMessage(id, msgId)
      this.messages[id] = res.messages
      // 整窗替换后同步分页游标（批次 B1，终审 M1）：撤销会搬走整段历史，
      // hasMore/oldestLoadedSeq 必须按服务端权威窗口重算，否则 >limit 条
      // 的会话撤销后「加载更早」游标错位
      this.hasMoreMessages[id] = res.hasMore
      this.oldestLoadedSeq[id] = res.messages[0]?.seq ?? null
      this.revertState[id] = res.revert
      this._recomputeUsage(id)
      this.streaming[id] = false
      this.thinking[id] = false
      void this.loadChanges(id)    // 文件可能已被物理还原
      void this.loadFiles(id)
    },

    /** 兼容名：编辑/重试/失败清理全部走 undo 核心。失败即不裁剪（旧实现
     *  吞错照样裁——服务端拒绝时视图与 DB 分叉，undo-redo 一并修掉）。 */
    async deleteFromMessage(id: string, msgId: string) {
      await this.undoFromMessage(id, msgId)
    },

    async redoSession(id: string) {
      const res = await apiRedoSession(id)
      this.messages[id] = res.messages
      // 重做恢复同理：stash 搬回会改变窗口两端，游标按响应重算（批次 B1）
      this.hasMoreMessages[id] = res.hasMore
      this.oldestLoadedSeq[id] = res.messages[0]?.seq ?? null
      this.revertState[id] = null
      this._recomputeUsage(id)
      void this.loadChanges(id)
      void this.loadFiles(id)
    },

    /** 从某条消息分叉（2026-12-01 fork design）：POST 起异步作业后每 1s
     *  轮询，完成后刷新会话列表并自动打开新会话。同源并发调用共享同一
     *  promise（双击/多入口不重复起作业——服务端也有 running 唯一索引兜底）。
     *  失败上抛（结构化错误 message/code 透传；网络抖动容忍 5 次）。 */
    forkSession(sourceId: string, msgId: string, opts: {
      maxWaitMs?: number
    } = {}): Promise<{ sessionId: string; title: string | null; mode: string | null }> {
      const existing = _forkPromises.get(sourceId)
      if (existing) return existing
      const run = (async () => {
        const start = await apiForkSession(sourceId, msgId)
        this.forkJobs[sourceId] = {
          jobId: start.jobId, status: 'running', phase: start.phase ?? null,
        }
        const deadline = Date.now() + (opts.maxWaitMs ?? 15 * 60 * 1000)
        let networkErrors = 0
        for (;;) {
          await _sleep(1000)
          if (Date.now() > deadline) {
            delete this.forkJobs[sourceId]
            throw new Error('分叉任务超时，请稍后在会话列表查看结果')
          }
          let job: ForkJobStatus
          try {
            job = await getForkJob(sourceId, start.jobId)
          } catch (e: any) {
            if (e?.response?.status === 404) {
              delete this.forkJobs[sourceId]
              throw new Error('分叉任务状态丢失（服务可能已重启），请重试')
            }
            networkErrors += 1
            if (networkErrors >= 5) {
              delete this.forkJobs[sourceId]
              throw e
            }
            continue
          }
          networkErrors = 0
          if (job.status === 'running') {
            this.forkJobs[sourceId] = {
              jobId: start.jobId, status: 'running', phase: job.phase ?? null,
            }
            continue
          }
          delete this.forkJobs[sourceId]
          if (job.status === 'failed') {
            const err = new Error(job.error?.message || '分叉失败') as Error & {
              code?: string
            }
            err.code = job.error?.code
            throw err
          }
          await this.loadSessions()
          if (job.newSessionId) await this.openSession(job.newSessionId)
          return {
            sessionId: job.newSessionId || '',
            title: job.title ?? null,
            mode: job.mode ?? null,
          }
        }
      })().finally(() => { _forkPromises.delete(sourceId) })
      _forkPromises.set(sourceId, run)
      return run
    },

    /** /undo：撤销最后一个用户轮，文本装回输入框（对齐 OC TUI）。 */
    async undoLastTurn(): Promise<string | null> {
      const sid = this.activeSessionId
      if (!sid) return null
      const arr = this.messages[sid] ?? []
      for (let i = arr.length - 1; i >= 0; i--) {
        const m = arr[i]
        if (m.role === 'user' && !m.id.startsWith('local_')) {
          const text = m.content.find((p) => p.type === 'text')?.text ?? ''
          await this.undoFromMessage(sid, m.id)
          this.composerRefill[sid] = text
          return text
        }
      }
      return null
    },

    /** 其他标签页发来的 session.revert：防抖后强一致重载。
     *  专用路径绕过 _reloadPersisted 的「拒收变短列表」守卫——列表变短
     *  正是撤销的正常形态（undo-redo spec §2.6）。 */
    _applyRemoteRevert(sid: string) {
      const t = _revertReloadTimers[sid]
      if (t) clearTimeout(t)
      _revertReloadTimers[sid] = setTimeout(async () => {
        delete _revertReloadTimers[sid]
        try {
          const history = await getMessages(sid, { limit: 200 })
          if (!this.streaming[sid]) {
            this._adoptHistory(sid, history)
            this._recomputeUsage(sid)
            void this.loadChanges(sid)
            void this.loadFiles(sid)
          }
        } catch { /* keep current */ }
      }, 300)
    },

    async retryUserMessage(msgId: string) {
      const sid = this.activeSessionId
      if (!sid) return
      const target = (this.messages[sid] ?? []).find((m) => m.id === msgId)
      if (!target) return
      const text = target.content.find((p) => p.type === 'text')?.text ?? ''
      await this.deleteFromMessage(sid, msgId)
      if (text) await this.sendUserMessage(text)
    },

    /** 消息点赞/点踩（rating: 1|-1，0=清除）：乐观更新，失败回滚并上抛。 */
    async setFeedback(sessionId: string, messageId: string, rating: 1 | -1 | 0) {
      const target = this.messages[sessionId]?.find(m => m.id === messageId)
      if (!target) return
      const prev = target.rating ?? null
      target.rating = rating === 0 ? null : rating
      try {
        await setMessageFeedback(sessionId, messageId, rating)
      } catch (e) {
        target.rating = prev
        throw e
      }
    },

    /** 切换会话权限模式：乐观翻转，bypass 顺带清空挂起授权卡（服务端在翻到
     *  bypass 时已放行存量挂起，前端不跟上会出现永远答不出的死卡）；请求失败
     *  回滚模式并上抛，同时按服务端实况对账挂起卡——失败前被清掉的卡可能
     *  仍挂着（含纯网络失败：服务端根本没收到切换），不能留着死卡。 */
    async setPermissionMode(sessionId: string, mode: 'ask' | 'bypass') {
      const target = this.sessions.find((s) => s.id === sessionId)
      const prev = target?.permissionMode
      if (target) target.permissionMode = mode
      if (mode === 'bypass') this.pendingPermissions[sessionId] = []
      try {
        await setPermissionMode(sessionId, mode)
      } catch (e) {
        if (target) target.permissionMode = prev
        void this.loadPendingPermission(sessionId)   // 失败即对账：被清的卡按服务端实况恢复
        throw e
      }
    },

    /** 清空 bypass 自动放行 chip（视图的「知道了」入口）。 */
    clearAutoApproved(sessionId: string) {
      this.autoApproved[sessionId] = []
    },

    async uploadAttachment(file: File) {
      if (!this.activeSessionId) throw new Error('no active session')
      const sid = this.activeSessionId
      this.uploadingCount++
      try {
        const res = await uploadFile(sid, file)
        ;(this.attachments[sid] ?? (this.attachments[sid] = [])).push({ name: res.name, path: res.path })
        // 实时刷新文件抽屉：新上传的文件立即出现在「上传文件」分组里。
        await this.loadFiles(sid)
      } finally {
        this.uploadingCount--
      }
    },

    async uploadSkill(file: File): Promise<{ name: string; path: string }> {
      const sid = this.activeSessionId
      if (!sid) throw new Error('no active session')
      this.uploadingCount++
      try {
        const res = await uploadSkill(sid, file)
        await this.loadPaletteItems(sid)
        return res
      } finally { this.uploadingCount-- }
    },

    removeAttachment(path: string) {
      const sid = this.activeSessionId
      if (!sid) return
      this.attachments[sid] = (this.attachments[sid] ?? []).filter(a => a.path !== path)
    },

    async jumpToSession(sessionId: string): Promise<boolean> {
      if (!this.sessions.find(s => s.id === sessionId)) {
        await this.loadSessions()
      }
      const target = this.sessions.find(s => s.id === sessionId)
      if (!target) return false
      await this.openSession(target.id)
      return true
    },

    /**
     * Update the composer's selected model for a session and persist to
     * localStorage so it survives reloads / device switches.
     */
    setSessionModel(sessionId: string, model: string) {
      this.modelBySession[sessionId] = model
      try {
        const key = `check-manage:ai-chat:model:${sessionId}`
        if (model) localStorage.setItem(key, model)
        else localStorage.removeItem(key)
      } catch { /* private mode etc. */ }
    },

    /**
     * Hydrate `modelBySession[id]` from localStorage. Called when a session
     * is opened so the composer dropdown reflects the previously-chosen
     * model on reload.
     */
    hydrateSessionModel(sessionId: string) {
      if (this.modelBySession[sessionId] !== undefined) return
      try {
        const stored = localStorage.getItem(`check-manage:ai-chat:model:${sessionId}`)
        if (stored) this.modelBySession[sessionId] = stored
      } catch { /* ignore */ }
    },

    /**
     * Update the composer's reasoning-effort variant for a session and persist
     * to localStorage (same lifetime/semantics as the model selection).
     */
    setSessionVariant(sessionId: string, variant: string) {
      this.variantBySession[sessionId] = variant
      try {
        const key = `check-manage:ai-chat:variant:${sessionId}`
        if (variant) localStorage.setItem(key, variant)
        else localStorage.removeItem(key)
      } catch { /* private mode etc. */ }
    },

    /** Hydrate `variantBySession[id]` from localStorage when a session is opened. */
    hydrateSessionVariant(sessionId: string) {
      if (this.variantBySession[sessionId] !== undefined) return
      try {
        const stored = localStorage.getItem(`check-manage:ai-chat:variant:${sessionId}`)
        if (stored) this.variantBySession[sessionId] = stored
      } catch { /* ignore */ }
    },

    /** Update the composer's selected agent for a session; persist to localStorage. */
    setSessionAgent(sessionId: string, agent: string) {
      this.agentBySession[sessionId] = agent
      try {
        const key = `check-manage:ai-chat:agent:${sessionId}`
        if (agent) localStorage.setItem(key, agent)
        else localStorage.removeItem(key)
      } catch { /* private mode etc. */ }
    },

    /** Hydrate `agentBySession[id]` from localStorage when a session is opened. */
    hydrateSessionAgent(sessionId: string) {
      if (this.agentBySession[sessionId] !== undefined) return
      try {
        const stored = localStorage.getItem(`check-manage:ai-chat:agent:${sessionId}`)
        if (stored) this.agentBySession[sessionId] = stored
      } catch { /* ignore */ }
    },

    async closeSession(id: string) {
      // P0 §12.3 防重复：关闭请求进行中忽略重复触发。
      if (this.sessionOpBusy[id]) return
      this.sessionOpBusy[id] = 'close'
      try {
        await apiCloseSession(id)
      } finally { this.sessionOpBusy[id] = null }
      if (this.activeSessionId === id) {
        this._closeStream()
        this.activeSessionId = null
      }
      const s = this.sessions.find(x => x.id === id)
      if (s) s.status = 'closed'
      this.streaming[id] = false
      this.thinking[id] = false
    },

    async reopenSession(id: string) {
      await apiReopenSession(id)
      const s = this.sessions.find(x => x.id === id)
      if (s) s.status = 'active'
      this.streaming[id] = false
    },

    async deleteSession(id: string) {
      // P0 §12.3 防重复：删除请求进行中忽略重复触发。
      if (this.sessionOpBusy[id]) return
      this.sessionOpBusy[id] = 'delete'
      try {
        await apiDeleteSession(id)
      } finally { this.sessionOpBusy[id] = null }
      if (this.activeSessionId === id) {
        this._closeStream()
        this.activeSessionId = null
      }
      this.sessions = this.sessions.filter(x => x.id !== id)
      delete this.messages[id]
      delete this.streaming[id]
      delete this.queuedBySession[id]
      delete this.usageBySession[id]
      delete this.turnFailure[id]
      delete _ocSidBySession[id]
      delete _childSids[id]
    },

    async clearSession(id: string) {
      // 清空会话：后端删历史 + 清空并重建工作区 + 新建 OpenCode 会话（重置上下文），
      // 会话仍留在列表里且可立即继续。重置本地缓存的全部 per-session 状态。
      await apiClearSession(id)
      this.messages[id] = []
      this.outputs[id] = []
      this.uploads[id] = []
      this.changes[id] = []
      this.attachments[id] = []
      this.mentionChips[id] = []      // 工作区已重建，@ 联想 chip/搜索缓存一并作废
      this.mentionSearch[id] = null
      this.mentionSearchSeq[id] = 0
      this.streaming[id] = false
      this.thinking[id] = false
      this.usageBySession[id] = { ...EMPTY_USAGE }  // 上下文重置，用量归零
      this.queuedBySession[id] = []  // 上下文已整体重置，排队的插话一并作废
      const s = this.sessions.find(x => x.id === id)
      if (s) s.status = 'active'
      // 旧 SSE 绑定的是已删的 OpenCode 会话，活跃会话需重连到新上下文。
      if (this.activeSessionId === id) {
        this._resetStreamState(id)
        this._openStream(id)
      }
    },

    async compactSession(id: string, model?: string) {
      // 上下文压缩（TUI 的 /compact）：后端在后台线程调 OpenCode summarize，
      // 请求立即返回；压缩 agent 的总结作为普通 assistant 回合经 SSE 流式到达，
      // 结束时 session.idle 走既有收尾（loadFiles/_reloadPersisted/_drainQueue）。
      const res = await apiCompactSession(id, model)
      // 压缩提交成功 → 撤销/重做窗口关闭
      this.revertState[id] = null
      this._beginTurn(id)
      return res
    },

    _openStream(sid: string) {
      this.streamSuspended = false
      this._closeStream()
      this.streamSid = sid
      this._stream = createEventStream(sid, {
        onEvent: ({ event, data }) => this._handleEvent(sid, event, data as any),
        onError: () => { /* api layer handles reconnect */ },
        onStatus: (s) => {
          const wasReconnecting = this.streamStatus[sid] === 'reconnecting'
          this.streamStatus[sid] = s
          if (s === 'open') {
            // P0 §9.2：重连成功（而非首次连接）后先向服务端要回合状态，
            // 再决定是收敛到完成态还是继续等流。先发起对账（捕获回合代号）
            // 再 drain：否则本地 streaming 已为 false 而队列有残留时，drain
            // 先开了新回合，随后的陈旧 idle 对账会把新回合误清。
            if (wasReconnecting) void this._syncAfterReconnect(sid)
            // 断线期间可能错过 session.idle；SSE（重）连上时补一发 drain，
            // 否则运行中排的队会一直挂着不发送。
            this._drainQueue(sid)
          }
        },
      })
    },

    /** P0 §9.2：SSE 断线重连后的服务端状态同步。回合仍在跑 → 保留 streaming
     *  等实时流续传；服务端已收敛（错过 idle）→ 清掉本地"正在回复"并按持久化
     *  消息收敛；状态接口失败 → 不阻塞（下一条事件/再次重连仍会收敛）。 */
    async _syncAfterReconnect(sid: string) {
      const epoch = _turnEpoch[sid] ?? 0
      try {
        const st = await getRuntimeState(sid)
        // 查询期间已开了新回合（本地发送/补发）：这份 runtime-state 是旧的，
        // 直接丢弃，免得把新回合的 streaming 清掉或错发队列。
        if ((_turnEpoch[sid] ?? 0) !== epoch) return
        // 事件归属路由的兜底锚点：session.hello 缺席（旧后端）时从
        // runtime-state 补取父会话的 OC sessionID。
        if (st?.opencodeSessionId) _ocSidBySession[sid] = st.opencodeSessionId
        // 断线窗口内到达的询问/授权只有 REST 能补回来（SSE 事件不回放，
        // 订阅起点的快照爆发只含消息与 part）——不补的话回合会静默挂死。
        void this.loadPendingQuestion(sid)
        void this.loadPendingPermission(sid)
        if (st.turnStatus !== 'running' && this.streaming[sid]) {
          this.streaming[sid] = false
          this.thinking[sid] = false
          this._resetStreamState(sid)
        }
        if (st.turnStatus !== 'running') {
          this.loadFiles(sid)
          this.loadChanges(sid)
          // 指纹判据：内存窗口的最新消息 id 已等于服务端最新消息 → 刚 openSession
          // 拉过的窗口就是当前持久化终态，不再整替一遍（否则打开 idle 会话 =
          // 两次 200 条拉取 + 两次全量重渲染，重度会话卡顿大头之一）。lastMessageId
          // 不一致（离开期间/订阅间隙有新落库）或两侧皆空才照旧收敛——不会误吞
          // 「拉取后、订阅前」回合恰好完成的窗口（此时 id 必不一致）。
          const msgs = this.messages[sid] ?? []
          const newest = msgs[msgs.length - 1]
          if (st.lastMessageId !== (newest?.id ?? null)) {
            await this._reloadPersisted(sid)
          }
          // 重连对账发现回合已结束：离开页签/断线期间可能错过 session.idle，
          // 而流 open 时的 `_drainQueue` 又被本地仍为 true 的 streaming 拦下。
          // 收敛到 idle 后在这里补发排队插话；_beginTurn 会重新置 streaming，
          // 后续若再有一次异步 reload 也会被其 streaming 守卫让位。
          this._drainQueue(sid)
        }
      } catch { /* non-fatal */ }
    },

    /**
     * 子代理 todo 轮询:对父会话消息流中 status==='running' 的委托气泡,
     * 每 3s 拉一次子会话消息并提取最新 todowrite 快照。子代理的 SSE 事件
     * 不流经前端(实测),这是保持父面板实时可见的唯一通道。
     * 全部委托结束(无 running)后停止;父回合 idle 后由 idle 分支再收尾一轮。
     */
    async pollSubtaskTodos(sid: string) {
      if (_subTodoPolling[sid]) return
      _subTodoPolling[sid] = true
      try {
        for (let round = 0; round < 400; round++) {
          const list = this.messages[sid] ?? []
          // 1) 从父消息流重建子代理分组(保留委托元数据与定位锚点)
          const groups: Record<string, SubtaskTodoGroup> = {}
          for (let mi = 0; mi < list.length; mi++) {
            const m = list[mi]
            for (const p of (m.content ?? [])) {
              if (p.type === 'subtask_use' && p.subtaskId) {
                groups[p.subtaskId] = {
                  childSid: p.subtaskId,
                  agent: p.agent ?? null,
                  description: p.description ?? null,
                  status: p.status ?? 'running',
                  delegateMsgIdx: mi,
                  todos: this.subtaskTodoGroups[sid]?.[p.subtaskId]?.todos ?? null,
                }
              }
            }
          }
          const active = Object.values(groups).filter(g => g.status === 'running')
          // 2) 拉每个(含刚完成的)子代理的最新 todo 快照
          for (const g of Object.values(groups)) {
            try {
              const res = await getSubtaskMessages(sid, g.childSid)
              const todos = latestTodosFromMessages(res.messages ?? [])
              if (todos) g.todos = todos
            } catch { /* 子会话消息暂不可得,下轮再试 */ }
          }
          this.subtaskTodoGroups[sid] = groups
          // 3) 没有运行中的委托即停止
          if (!active.length || round >= 399) break
          await new Promise(r => setTimeout(r, 3000))
        }
      } finally {
        _subTodoPolling[sid] = false
      }
    },

    _closeStream() {
      this._stream?.close()
      this._stream = null
      this.streamSid = null
    },

    /** 页面后台/keep-alive 失活：关闭 SSE 释放 waitress 线程；保留待恢复标记。
     *  不能在页面常驻时无限占线程——keep-alive 下路由缓存组件不会 unmount，
     *  旧实现离开 AI 页后 SSE 一直挂着，生产累积 >64 条即打满 waitress 线程池。 */
    suspendStream() {
      if (!this.streamSid) return
      this._closeStream()
      this.streamSuspended = true
    },

    /** 恢复 suspendStream 后的订阅：置 reconnecting 让 onStatus('open') 走
     *  _drainQueue + _syncAfterReconnect（补回暂停期间错过的 idle/消息）。 */
    resumeStream() {
      if (!this.streamSuspended) return
      const sid = this.activeSessionId
      if (!sid) { this.streamSuspended = false; return }
      this.streamStatus[sid] = 'reconnecting'
      this._openStream(sid)
    },

    _handleEvent(sid: string, event: string, data: any) {
      // 事件归属路由（2026-10-11 子代理区块缺陷修复）：后端代理会把已发现
      // 子代理的全部事件原样转发给浏览器，旧实现一律当父会话事件处理——
      // 子代理的 message/part 事件写进主消息流（本该在子代理区块里的内容
      // 跑到区块外，reasoning 串进全局思考面板），子代理的 session.idle/
      // session.error 还会重置父会话流式门禁（切回会话/多段委托后区块
      // 冻结到回合结束或中断）。子代理内容统一走 REST 轮询（SubtaskBubble
      // 展开自取 / pollSubtaskTodos），外部会话事件一律不触碰父流式状态。
      //
      // 例外一：session.hello 就是订阅锚点本身，必须无条件采纳。clearSession
      // 会重建 OpenCode 会话（新 id），旧锚点会把新 hello 判成「外部事件」丢
      // 掉 → 锚点停留在旧 id，随后整条流的事件全被判为外部 → 会话看似卡死，
      // 直到刷新页面。
      // 例外二：permission.* 不按归属过滤——后端只转发本会话图谱内的事件
      // （父 + 已发现的子代理），而**子代理的授权询问阻塞的是父回合**（父的
      // task 工具在等子代理返回），父会话 UI 是唯一能答的地方，丢掉它父回合
      // 就静默挂死（2026-10-14 实测）。它只写 pendingPermissions 队列，不触碰
      // 流式状态，对本段注释守的那些坑无影响。
      if (event !== 'session.hello' && !event.startsWith('permission.')
          && _isForeignEvent(sid, _eventSessionId(data))) return
      switch (event) {
        case 'session.hello': {
          // 订阅锚点：本流父会话的 OC sessionID（后端在爆发/实时事件之前
          // 发送，先于任何子代理事件消除判别竞态）。
          if (typeof data?.sessionID === 'string' && data.sessionID) {
            _ocSidBySession[sid] = data.sessionID
          }
          break
        }
        case 'session.revert': {
          // 平台侧权威变更：撤销/重做/提交（properties 含 sessionId/revert）
          if (_isForeignEvent(sid, _eventSessionId(data))) break
          this._applyRemoteRevert(sid)
          break
        }
        case 'message.updated': {
          const info = data?.info
          if (info?.role === 'assistant' && info?.id) {
            ;(_assistantMsgIds[sid] ?? (_assistantMsgIds[sid] = new Set())).add(info.id)
            if (data?.snapshot) {
              // 挂流快照（批子会话中途打开/断线重连，后端在订阅起点按 REST
              // 快照补发）：本回合在订阅前已在跑，不收编的话门禁会把它后续
              // 全部 part 事件丢弃——委托区块/文本一个都不渲染。把同名行
              // 收编为流式目标（清空重建，爆发 parts 随后就到）并置
              // streaming，让轮询守卫按「回合进行中」让位。
              this.streaming[sid] = true
              this.thinking[sid] = true
              this._adoptStreamTarget(sid, info.id)
            }
            // 已完成的消息快照自带 token —— 回合还在流式进行时就地刷新
            // 「当前上下文占用」，让水位线随每步推进实时变化；累计口径等
            // idle 落库后由 _reloadPersisted → _recomputeUsage 统一重算。
            const tok = info.tokens
            if (info.time?.completed && tok && (tok.input != null || tok.output != null)) {
              const cur = this.usageBySession[sid] ?? { ...EMPTY_USAGE }
              this.usageBySession[sid] = {
                ...cur,
                contextTokens: (tok.input ?? 0) + (tok.output ?? 0),
              }
            }
          }
          break
        }
        case 'message.part.updated': {
          const part = data?.part
          if (!part || !_assistantMsgIds[sid]?.has(part?.messageID)) break
          if (part.type === 'text') {
            this._upsertAssistantPart(sid, part.id, { type: 'text', text: part.text ?? '' })
          } else if (part.type === 'reasoning') {
            this.thinking[sid] = true
            this._upsertReasoning(sid, part.id, part.text ?? '')
          } else if (part.type === 'tool') {
            const st = part.state || {}
            // 委托子代理的 task 工具：metadata 里一有真实子会话 id 就渲染成
            // subtask_use 气泡（自然语言委托只有这个 part，没有 subtask part）。
            const childSid = st.metadata?.sessionId
            if (part.tool === 'task' && childSid) {
              // 委托发生/状态推进:启动(或继续)子代理 todo 轮询
              void this.pollSubtaskTodos(sid)
              ;(_childSids[sid] ?? (_childSids[sid] = new Set())).add(childSid)
              ;(_childAgentBySid[sid] ?? (_childAgentBySid[sid] = {}))[childSid] =
                st.input?.subagent_type ?? ''
              ;(_toolChildByMsg[sid] ?? (_toolChildByMsg[sid] = {}))[part.messageID] = childSid
              const subPartId = _subtaskPartByMsg[sid]?.[part.messageID]
              if (subPartId) {
                // /command 路径已经有 subtask part 气泡了——只修正它的子会话 id
                //（subtask part 自己的 sessionID 是父会话），不再加第二个气泡。
                const list = this.messages[sid] ?? []
                const msg = list.length ? list[list.length - 1] : undefined
                const idx = _partIndexById[sid]?.[subPartId]
                const cur = msg && idx !== undefined ? msg.content[idx] : null
                if (cur && cur.type === 'subtask_use') {
                  this._upsertAssistantPart(sid, subPartId, { ...cur, subtaskId: childSid })
                }
              } else {
                const inp = st.input || {}
                this._upsertAssistantPart(sid, part.id, {
                  type: 'subtask_use',
                  subtaskId: childSid,
                  agent: inp.subagent_type ?? null,
                  description: inp.description ?? null,
                  status: st.status === 'completed' ? 'completed'
                    : st.status === 'error' ? 'failed' : 'running',
                })
              }
              break
            }
            // MCP / built-in tool call — render inline as a collapsible card.
            const tt = st.time || {}
            this._upsertAssistantPart(sid, part.id, {
              type: 'tool_use',
              name: part.tool || 'tool',
              title: st.title,
              status: st.status,
              input: st.input,
              result: st.output ?? st.result,
              durationMs: (tt.start && tt.end) ? Math.max(0, tt.end - tt.start) : undefined,
            })
          } else if (part.type === 'subtask') {
            // 委托子代理——先渲染一个占位气泡（agent + description），状态给
            // 默认值 'running' 即可：这只是"让用户立刻看到委托发生了"，真正的
            // 状态与内容由 SubtaskBubble 展开时向 REST 端点现取现查（跟顶层
            // 消息持久化后 status 会被刷新是同一个道理——SSE 这里只负责"存在
            // 性"的实时提示，不负责权威状态）。注意 part.sessionID 是父会话，
            // 真实子会话 id 优先用同消息 tool:'task' part 已给出的值。
            ;(_subtaskPartByMsg[sid] ?? (_subtaskPartByMsg[sid] = {}))[part.messageID] = part.id
            this._upsertAssistantPart(sid, part.id, {
              type: 'subtask_use',
              subtaskId: _toolChildByMsg[sid]?.[part.messageID] ?? part.sessionID,
              agent: part.agent ?? null,
              description: part.description ?? null,
              status: 'running',
            })
          }
          break
        }
        case 'message.part.delta': {
          // OpenCode ≥1.15 的流式协议:part 创建时发一次 part.updated(带类型),
          // 之后内容追加只发 part.delta 增量片段({field, delta})。只处理
          // field==='text'(text 与 reasoning part 的正文都在 text 字段,类型
          // 已由创建时的 updated 快照定好);state/time 等结构性字段无法按
          // 字符串增量拼装,留到 idle 的 _reloadPersisted 全量校正。
          const { messageID, partID, field, delta } = data ?? {}
          if (!partID || field !== 'text' || typeof delta !== 'string' || !delta) break
          if (!_assistantMsgIds[sid]?.has(messageID)) break
          const list = this.messages[sid] ?? []
          // 目标行按 messageID 定位（与 _upsertAssistantPart 同一纪律）——
          // 读「最后一行」会把增量拼到末尾的排队插话气泡等别的行上
          const msg = list.find((m) => m.id === messageID)
          const idx = _partIndexById[sid]?.[partID]
          const cur = msg && idx !== undefined ? msg.content[idx] : null
          if (cur?.type === 'reasoning') {
            // _upsertReasoning 语义是"该 part 的完整文本"——旧值 + 增量
            const prev = _reasoningByPart[sid]?.[partID] ?? ''
            this._upsertReasoning(sid, partID, prev + delta)
          } else if (cur?.type === 'text') {
            this._upsertAssistantPart(sid, partID, { ...cur, text: (cur.text ?? '') + delta })
          } else {
            // part 创建快照丢失时按 text 兜底(idle 后全量校正)
            this._upsertAssistantPart(sid, partID, { type: 'text', text: delta })
          }
          break
        }
        case 'session.idle':
          this.streaming[sid] = false
          this.thinking[sid] = false
          void this.pollSubtaskTodos(sid)  // 收尾:拉取子代理的最终 todo 快照
          this._resetStreamState(sid)
          // 挂起的询问/授权**不与服务端硬碰**：中止生成并不解除 OpenCode 侧
          // 的挂起请求（2026-10-14 实测：abort 后 /permission 仍在，切回会话
          // 就会以「迟到气泡」冒出来），无条件清空会让仍可应答的卡片消失。
          // 核一遍服务端真相再决定去留。
          void this.loadPendingQuestion(sid)
          void this.loadPendingPermission(sid)
          this.loadFiles(sid)  // surface any files the agent wrote to outputs/
          this.loadChanges(sid)
          this._reloadPersisted(sid)  // converge on server-persisted turn (incl. tool calls)
          // 回合真正结束，补发运行期间排队的插话（若有）。
          this._drainQueue(sid)
          break
        case 'session.error': {
          // 回合失败（provider 超时/鉴权错误等）。data = {sessionID?, error}，
          // error 与 assistant 消息的 info.error 同构。子代理自己的失败不带
          // 顶层失败语义（父回合还在继续处理），不渲染成顶层的错误条。
          const errSid = data?.sessionID as string | undefined
          const childIds = Object.values(_toolChildByMsg[sid] ?? {})
          if (!errSid || !childIds.includes(errSid)) {
            const err = data?.error
            if (err) {
              const detail = err?.data?.message || err?.name || '未知错误'
              this._upsertAssistantPart(sid, `turn_error_${Date.now()}`, {
                type: 'error', text: `本轮执行失败：${detail}`,
              })
            }
          }
          this.streaming[sid] = false
          this.thinking[sid] = false
          break
        }
        // OpenCode's built-in interactive multi-choice tool ("question").
        // Verified live (2026-08-21): the turn stays non-idle (streaming/
        // thinking) while a question is pending — the underlying tool call
        // sits in 'running' state via the normal message.part.updated stream
        // in parallel; we don't special-case that part here (kept generic,
        // matching whatever the answered-tool card ends up showing).
        case 'question.asked':
          this.pendingQuestion[sid] = data as QuestionRequest
          break
        case 'question.replied':
        case 'question.rejected':
          if (this.pendingQuestion[sid]?.id === data?.requestID) {
            this.pendingQuestion[sid] = null
          }
          break
        // 权限门询问（如 external_directory=ask 下读工作区外的文件）：
        // 前端渲染 PermissionCard 由用户选择放行方式；无人应答会一直挂起
        case 'permission.asked': {
          const req = data as PermissionRequest
          if (!req?.id) break
          const list = this.pendingPermissions[sid] ?? (this.pendingPermissions[sid] = [])
          // bypass 会话分流：后端监听器已在事件时查库自动放行（Task 3 钩子），
          // 前端不弹授权卡，记成「已自动放行」chip（Task 5 渲染）。同一请求
          // 可能被爆发/重连重放，而 bypass 路径不写 pending（下方按 id 去重
          // 看不到旧 chip）——须对 autoApproved 亦按 id 查重，防重复堆 chip。
          const meta = this.sessions.find((s) => s.id === sid)
          if (meta?.permissionMode === 'bypass') {
            if (list.some((x) => x.id === req.id)
              || (this.autoApproved[sid] ?? []).some((c) => c.id === req.id)) break
            const chips = this.autoApproved[sid] ?? (this.autoApproved[sid] = [])
            chips.push({ id: req.id, permission: req.permission, at: Date.now() })
            break
          }
          // 同一请求可能被爆发/重连补发两次，按 id 去重
          if (list.some((x) => x.id === req.id)) break
          // 子代理发起的询问：标注来源（重水化路径由后端标注，这里补实时路径）
          const oc = _ocSidBySession[sid]
          const fromChild = !!oc && !!req.sessionID && req.sessionID !== oc
          list.push(fromChild && req.subtaskAgent === undefined
            ? { ...req, subtaskAgent: _childAgentBySid[sid]?.[req.sessionID] ?? '' }
            : req)
          break
        }
        case 'permission.replied':
        case 'permission.rejected': {
          const rid = data?.requestID
          if (!rid) break
          this.pendingPermissions[sid] = (this.pendingPermissions[sid] ?? [])
            .filter((x) => x.id !== rid)
          break
        }
      }
    },

    async _reloadPersisted(sid: string) {
      // After a turn finishes, replace the in-memory (streamed) messages with the
      // server-persisted version so a session that was switched away-and-back
      // mid-stream ends up with the full answer incl. tool calls. Guards:
      //  - skip if a new turn already started (don't clobber a live stream)
      //  - only adopt if it has at least as many messages (a persistence race
      //    could briefly lag behind; never drop the complete in-memory turn)
      try {
        const history = await getMessages(sid, { limit: 200 })
        // 排队气泡不在服务端历史里，比较条数时扣除——否则「服务端已落最终
        // 回复 + 本地多一条排队气泡」会让 length 永远差一，持久化终态永远
        // 收敛不进来（_adoptHistory 会把排队气泡原样接回尾部）。
        const current = (this.messages[sid]?.length ?? 0)
          - this._pendingQueuedBubbles(sid).length
        if (!this.streaming[sid] && history.messages.length >= current) {
          this._adoptHistory(sid, history)
          this._recomputeUsage(sid)  // 本回合 meta 已落库 → 状态条数值刷新
        }
      } catch { /* non-fatal: keep the in-memory copy */ }
      void this.loadTurns(sid)  // 回合结束：新输入进大纲
    },

    _resetStreamState(sid: string) {
      _streamingAssistantMsgId[sid] = null
      _assistantMsgIds[sid] = new Set()
      _partIndexById[sid] = {}
      _reasoningByPart[sid] = {}
      _toolChildByMsg[sid] = {}
      _subtaskPartByMsg[sid] = {}
    },

    _upsertReasoning(sid: string, partId: string, text: string) {
      // OpenCode 有时把一段连续推理拆成很多个短小的 reasoning part（各自
      // 独立 id，每个只有一两个 token），不是复用同一个 id 增量续写这段话。
      // 按 partId 分开存、值直接拼接展示——用 '\n' 分隔会把一句连续的话拆成
      // 一大堆换行（"思考过程一个 token 一行"），这些 part 本就是同一段话
      // 被拆碎的片段，拼接顺序靠 Object.values 天然保留插入序即可。
      const map = _reasoningByPart[sid] ?? (_reasoningByPart[sid] = {})
      map[partId] = text
      this.reasoning[sid] = Object.values(map).join('')
    },

    /** 把一条消息收编为流式目标（挂流快照路径）：同名行存在则清空其 content
     *  重建——爆发 parts 随后就到，按 part id 就地重建，不与旧的扁平化持久化
     *  内容叠加出重复区块；不存在（持久化尚未落库）则用真实消息 id 新建，
     *  与持久化收敛（_adoptHistory/_reloadPersisted）的行 id 天然对齐。 */
    _adoptStreamTarget(sid: string, msgId: string) {
      const list = this.messages[sid] ?? (this.messages[sid] = [])
      const existing = list.find((m) => m.id === msgId)
      if (!existing) {
        list.push({ id: msgId, role: 'assistant', content: [] })
      } else if (existing.role !== 'assistant') {
        return  // 同 id 却不是 assistant 行：理论不可达，防炸不动它
      } else {
        existing.content = []
      }
      _streamingAssistantMsgId[sid] = msgId
      _partIndexById[sid] = {}
      _reasoningByPart[sid] = {}
    },

    _upsertAssistantPart(sid: string, partId: string, partData: AiContentPart) {
      // Upsert a part by its OpenCode part id so text/tool parts render in
      // arrival order and snapshots replace (not append) in place. The target
      // message is located BY ID, never list[length-1] — after a poll adopt or
      // external clear the last row may be a user bubble (old defect: live
      // subtask parts landed there and clobbered the user's prompt text).
      const list = this.messages[sid] ?? (this.messages[sid] = [])
      let msgId = _streamingAssistantMsgId[sid]
      let msg = msgId ? list.find((m) => m.id === msgId) : undefined
      if (!msg) {
        // 目标行不在数组里（外部整替/清空过）——按原 id 重建；重建时 part
        // 索引一并重置（旧索引指向已丢弃的数组）。
        msgId = msgId ?? 'streaming_' + Date.now()
        _streamingAssistantMsgId[sid] = msgId
        _partIndexById[sid] = {}
        _reasoningByPart[sid] = {}
        msg = { id: msgId, role: 'assistant', content: [] }
        list.push(msg)
      }
      const idxMap = _partIndexById[sid] ?? (_partIndexById[sid] = {})
      const existing = idxMap[partId]
      if (existing === undefined) {
        idxMap[partId] = msg.content.length
        msg.content.push(partData)
      } else {
        msg.content[existing] = partData
      }
    },
  },
})

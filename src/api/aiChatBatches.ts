import { get, post, del, patch } from '@/utils/request'
import type {
  AiChatBatch, AiChatBatchDetail, StagedFile,
} from '@/types/aiChatBatch'

/** 路径 id 兜底校验：上游传 null/undefined 时就地抛错（带调用栈可定位
 * 上游），而不是把字面 "null"/"undefined" 拼进 URL 发出脏请求——生产曾
 * 观测到 GET /ai/chat/batches/null（2026-09-29，上游未定位，此闸兜底）。 */
function requireId(id: unknown, name = 'id'): string {
  if (id === null || id === undefined || id === '' || id === 'null') {
    throw new Error(`[aiChatBatches] ${name} is ${String(id)} — refusing to request /ai/chat/batches/${String(id)}`)
  }
  return encodeURIComponent(String(id))
}

export function listBatches(page = 1, pageSize = 20) {
  return get<{ items: AiChatBatch[]; total: number; maxSessions?: number }>(
    '/ai/chat/batches', { page, pageSize })
}

export function getBatch(id: string) {
  return get<AiChatBatchDetail>(`/ai/chat/batches/${requireId(id)}`)
}

export interface ActionCheck {
  name: string
  tool: string
  args_pattern: string
  min_count?: number
  scope?: 'session' | 'tree'
  check_type?: 'tool' | 'file' | 'db_record'
  effect_spec?: Record<string, unknown>
  /** 子代理定向:只考察这些名称的子代理的工具调用(设计 §5.2) */
  subagents?: string[] | null
  /** 子任务级定向:仅对匹配的子任务登记(设计 §5.2 apply_to) */
  apply_to?: {
    batch_seq?: number[]
    input_file_glob?: string
  }
}

export function createBatch(body: {
  name: string
  prompt: string
  template_id?: string | null
  agent?: string | null
  model?: string | null
  provision_repo?: string | null
  provision_ref?: string | null
  /** 动作门禁期望(设计 §5.2 入口 A):子任务终态逐条核对账本,不过门落 failed */
  action_checks?: ActionCheck[] | null
  /** 门禁不过时自动修正(原会话继续执行,补齐缺失动作后重新核对,设计 §5.4) */
  gate_retry?: boolean
  /** 子代理会话复用名单(2026-09-24):这些 agent 在本任务内跨轮次强制续跑
   *  同一子会话(OC 插件注入 task_id + 派发指令双保险);空/未传 = 不启用 */
  subagent_reuse?: string[] | null
  /** 批任务调度优先级(2026-12-22):0-100,越大越优先;省略=0 */
  priority?: number
  /** 批并发上限(2026-10-27):本批同时执行的子任务数;null/未传=不限 */
  max_concurrency?: number | null
  /** 多模型列表(2026-10-27):≥2 个时子会话轮询分配;null/未传=单模型(用 model) */
  models?: string[] | null
  /** 完成 Webhook（可选）：进入终态时 POST 该 URL；secret 用于 HMAC-SHA256 签名 */
  callback_url?: string | null
  callback_secret?: string | null
  files: StagedFile[]
}) {
  return post<AiChatBatchDetail>('/ai/chat/batches', body)
}

/** P0 §10.4：非终态（pending/running/paused）批次不允许直接删除——stop=true
 *  走「停止并删除」：先取消全部子任务并等待运行中的落地，再清理删除。 */
export function deleteBatch(id: string, stop = false) {
  return del<void>(`/ai/chat/batches/${requireId(id)}${stop ? '?stop=1' : ''}`)
}

export function retryFailedSessions(id: string) {
  return post<{ retried: number }>(`/ai/chat/batches/${requireId(id)}/retry-failed`)
}

/** M1.5(设计 §5.2):AI 提炼动作门禁期望建议——只产出建议,登记仍走人工确认 */
export function extractActionChecks(body: {
  task_text: string
  agent?: string | null
  skills?: string[]
}) {
  return post<{ checks: ActionCheck[] }>(
    '/ai/chat/batches/action-checks/extract', body)
}

/** 中断整个批次：排队中的直接取消，运行中的协作式中断，已暂停的落成取消。
 *  之后可 resumeBatch 在原工作上继续。 */
export function stopBatch(id: string) {
  return post<AiChatBatchDetail>(`/ai/chat/batches/${requireId(id)}/cancel`, {})
}

/** 暂停整批排队/运行中的子任务：落在非终态 paused（不占 failed 计数），可续跑。 */
export function pauseBatch(id: string) {
  return post<AiChatBatchDetail>(`/ai/chat/batches/${requireId(id)}/pause`, {})
}

/** 继续执行已暂停（paused）/已中断（cancelled）的子任务：已开跑过的在原
 *  OpenCode 会话/工作区续跑，保留历史。 */
export function resumeBatch(id: string) {
  return post<AiChatBatchDetail>(`/ai/chat/batches/${requireId(id)}/resume`, {})
}

export function appendBatch(id: string, files: StagedFile[]) {
  return post<AiChatBatchDetail>(`/ai/chat/batches/${requireId(id)}/append`, { files })
}

export function reexecuteChild(batchId: string, sessionId: string) {
  return post<AiChatBatchDetail>(`/ai/chat/batches/${requireId(batchId, 'batchId')}/sessions/${requireId(sessionId, 'sessionId')}/reexecute`, {})
}

export function cancelChild(batchId: string, sessionId: string) {
  return post<{ id: string; status: string }>(`/ai/chat/batches/${requireId(batchId, 'batchId')}/sessions/${requireId(sessionId, 'sessionId')}/cancel`, {})
}

/** 单独继续一个已暂停（paused）的子任务：已开跑过的在原 OpenCode 会话/工作区
 *  从中断处续跑；其余已暂停/已中断的子任务保持不动。 */
export function resumeChild(batchId: string, sessionId: string) {
  return post<AiChatBatchDetail>(`/ai/chat/batches/${requireId(batchId, 'batchId')}/sessions/${requireId(sessionId, 'sessionId')}/resume`, {})
}

/** 人工 continuation（P0 §7.1）：在终态（completed/failed/cancelled）批子会话上
 *  追加一轮对话。非终态 409（worker 独家驱动）；成功 202。前端对终态批子会话
 *  的发送经由此端点，而不是普通聊天发送接口。 */
export function continueChild(batchId: string, sessionId: string, prompt: string) {
  return post<AiChatBatchDetail>(
    `/ai/chat/batches/${requireId(batchId, 'batchId')}/sessions/${requireId(sessionId, 'sessionId')}/continue`, { prompt })
}

export function updateBatchConfig(id: string, body: {
  agent: string | null
  model: string | null
  provision_repo?: string | null
  provision_ref?: string | null
  /** 动作门禁期望(编辑入口,设计 §5.2):显式传入才更新,未终态子任务同步 */
  action_checks?: ActionCheck[] | null
  /** 门禁自动修正(2026-09-30 编辑对话框):不过门时带明细续跑修复 */
  gate_retry?: boolean
  /** 子代理会话复用名单:显式传入才更新(2026-09-24) */
  subagent_reuse?: string[] | null
  /** 批任务名称(编辑对话框,2026-09-29):非空,≤200 字符 */
  name?: string
  /** 提示词(编辑对话框,2026-09-29):对待运行/重试/重执行子任务生效 */
  prompt?: string
  /** 批任务调度优先级(2026-12-22):显式键哨兵——传了才更新,null=归 0 */
  priority?: number | null
  /** 批并发上限(2026-10-27):显式键哨兵——传了才更新,null=清除上限 */
  max_concurrency?: number | null
  /** 多模型列表(2026-10-27):显式键哨兵——传了才更新,null=回到单模型 */
  models?: string[] | null
  /** 完成 Webhook URL：显式传了才更新，null/空=清空回调（同时清密钥） */
  callback_url?: string | null
  /** 签名密钥：显式传了才更新；留空/不传保持已有密钥 */
  callback_secret?: string | null
}) {
  return patch<AiChatBatchDetail>(`/ai/chat/batches/${requireId(id)}`, body)
}

export function stagingUpload(file: File, uploadSessionId: string) {
  const form = new FormData()
  form.append('file', file)
  form.append('upload_session_id', uploadSessionId)
  return post<StagedFile>('/ai/chat/batches/staging/upload', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
}

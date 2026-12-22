export type BatchStatus = 'pending' | 'running' | 'paused' | 'completed' | 'partial' | 'failed'
// 'cancelled' 只会出现在对外 API 触发的取消（POST .../cancel，见
// docs/user-guide/integration/ai-batch-api.md）——UI 目前没有取消入口，但外部
// 调用方取消后，这条子会话状态会经同一个 batch worker 落回这张表，UI 侧的批
// 任务详情/管理页也会看到它，所以类型和展示分支都要能处理它。
// 'paused' 是批任务「暂停」落的非终态（不占 failed 计数），可被 resume 续跑。
export type BatchSessionStatus = 'pending' | 'running' | 'paused' | 'completed' | 'failed' | 'cancelled'

export interface AiChatBatch {
  id: string
  user_id: string
  name: string
  prompt: string
  template_id: string | null
  agent: string | null
  model: string | null
  provision_repo?: string | null
  provision_ref?: string | null
  /** Set when this batch was created by a 定时任务 scan run
   *  (ai_scan_engine.run_task), not a user via 新建批任务/对外 API.
   *  Drives the "定时任务" sidebar section in AiChatView.vue. */
  scan_task_id?: string | null
  /** 动作门禁期望(创建/编辑时保存,设计 §5.2 入口 A/B) */
  action_checks?: Array<Record<string, unknown>> | null
  /** 门禁不过时自动修正开关(设计 §5.4) */
  gate_retry?: boolean | null
  /** 批任务调度优先级(2026-12-22):0-100,越大越优先;同优先级按创建时间 FIFO */
  priority?: number
  /** 批并发上限(2026-10-27,新建/编辑对话框):本批同时执行的子任务数;
   *  null/缺省=不限(跟随全局并发)。落 ai_execution_budgets,调度 claim 前现读 */
  max_concurrency?: number | null
  /** 多模型列表(2026-10-27):≥2 个时子会话按 batch_seq 轮询分配(session.model),
   *  派发子会话快照优先、批级回退;model 列保留首模型兼容旧读者 */
  models?: string[] | null
  /** 完成 Webhook 回调 URL（可选；批任务进入 completed/partial/failed 时 POST 通知）。
   *  签名密钥 callback_secret 只写不读，接口不回显。 */
  callback_url?: string | null
  status: BatchStatus
  total: number
  done: number
  failed: number
  /** status='cancelled' 的子任务数（计入 failed 聚合计数内）。中断产生的
   *  子任务处于该状态，可通过「继续运行」在原工作上恢复 —— 与 failed
   *  （重试失败，从头重跑）是两个互不重叠的恢复入口。 */
  cancelled?: number
  /** status='paused' 的子任务数（非终态，不占 failed 计数）。暂停产生的
   *  子任务处于该状态，同样可通过「继续运行」续跑。 */
  paused?: number
  created_at: string
  completed_at: string | null
}

export interface AiChatBatchSession {
  id: string
  status: BatchSessionStatus
  batch_seq: number
  batch_input_file: string
  opencode_session_id: string | null
  error_message: string | null
  last_message_preview: string | null
  /** 多模型批(2026-10-27):本子会话轮询分配到的生效模型;null=跟随批级 */
  model?: string | null
  /** 动作门禁(设计 §5.4):最近一次终态核对的结果计数 */
  gate_failed?: number
  gate_passed?: number
}

export interface AiChatBatchDetail {
  batch: AiChatBatch
  sessions: AiChatBatchSession[]
}

export interface AiChatPromptTemplate {
  id: string
  user_id: string
  name: string
  content: string
  action_checks?: Array<{
    name: string
    tool: string
    args_pattern: string
    min_count?: number
    scope?: 'session' | 'tree'
    check_type?: 'tool' | 'file' | 'db_record'
    effect_spec?: Record<string, unknown>
  }> | null
  created_at: string
  updated_at: string
}

export interface StagedFile {
  name: string
  path: string
}

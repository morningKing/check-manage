/**
 * 服务端大文件导入（设置中心 → 大文件导入）的类型定义。
 *
 * 与后端 routes/import_jobs.py 的响应形状一一对应；与旧链路
 * （src/utils/importPageRecords.ts）没有共用类型，两条链路互不依赖。
 */

export type ImportJobStatus =
  | 'uploading'
  | 'grouped'
  | 'pending'
  | 'parsing'
  | 'importing'
  | 'finalizing'
  | 'completed'
  | 'partial'
  | 'failed'
  | 'cancelled'

export interface ImportJobProgress {
  totalFiles: number
  totalRows: number
  parsedRows: number
  importedRows: number
  createdCount: number
  updatedCount: number
  failedCount: number
}

export interface ImportJob extends ImportJobProgress {
  id: string
  pageId: string
  collection: string
  branchId: string
  status: ImportJobStatus
  options: { skipValidation?: boolean; fireWebhooks?: boolean; lockScope?: 'collection' | 'system' }
  error: string | null
  cancelRequested: boolean
  importRunId: string | null
  createdBy: string | null
  createdAt: string | null
  startedAt: string | null
  finishedAt: string | null
  heartbeatAt: string | null
}

export interface ImportJobFile {
  id: string
  seq: number
  fileName: string
  fileBytes: number
  chunksTotal: number
  receivedChunks: number
  status: 'uploading' | 'ready' | 'parsing' | 'parsed' | 'failed'
  totalRows: number
  importedRows: number
  createdCount: number
  updatedCount: number
  failedCount: number
  error: string | null
}

export interface ImportJobDetail {
  job: ImportJob
  files: ImportJobFile[]
}

export interface ImportFailureRow {
  seq: number
  recordId: string
  payload: Record<string, unknown>
  reason: string | null
}

export interface CreateImportJobFileInput {
  name: string
  bytes: number
  chunks: number
}

export interface CreateImportJobInput {
  pageId: string
  branchId?: string
  files: CreateImportJobFileInput[]
  options?: { skipValidation?: boolean; fireWebhooks?: boolean; lockScope?: 'collection' | 'system' }
}

export interface ImportJobListResult {
  jobs: ImportJob[]
  total: number
  page: number
  pageSize: number
}

export const ACTIVE_IMPORT_STATUSES: ImportJobStatus[] = [
  'uploading',
  'pending',
  'parsing',
  'importing',
  'finalizing',
]

export function isImportJobActive(status: ImportJobStatus): boolean {
  return ACTIVE_IMPORT_STATUSES.includes(status)
}

// ---------------------------------------------------------------------------
// 多页导入组（M2）
// ---------------------------------------------------------------------------

export type ImportGroupStatus =
  | 'uploading'
  | 'pending'
  | 'running'
  | 'completed'
  | 'partial'
  | 'failed'
  | 'cancelled'

export interface ImportGroup {
  id: string
  status: ImportGroupStatus
  totalJobs: number
  doneJobs: number
  cancelRequested: boolean
  error: string | null
  createdBy: string | null
  createdAt: string | null
  startedAt: string | null
  finishedAt: string | null
  heartbeatAt: string | null
}

/** 组内子任务：普通 ImportJob + 自己的文件清单 */
export interface ImportGroupJob extends ImportJob {
  files: ImportJobFile[]
}

export interface ImportGroupDetail {
  group: ImportGroup
  jobs: ImportGroupJob[]
}

export interface ImportGroupListResult {
  groups: ImportGroup[]
  total: number
  page: number
  pageSize: number
}

export interface CreateImportGroupFileInput extends CreateImportJobFileInput {
  pageId: string
}

export interface CreateImportGroupInput {
  branchId?: string
  files: CreateImportGroupFileInput[]
  options?: { skipValidation?: boolean; fireWebhooks?: boolean; lockScope?: 'collection' | 'system' }
}

export const ACTIVE_GROUP_STATUSES: ImportGroupStatus[] = ['uploading', 'pending', 'running']

export function isImportGroupActive(status: ImportGroupStatus): boolean {
  return ACTIVE_GROUP_STATUSES.includes(status)
}

// ---------------------------------------------------------------------------
// 导入锁状态（M3：数据页只读提示 / 全局独占横幅）
// ---------------------------------------------------------------------------

export interface ImportLockInfo {
  jobId: string
  collection: string
  branchId: string
  status: ImportJobStatus
  scope: 'collection' | 'system'
  groupId: string | null
  progress: { parsedRows: number; totalRows: number; importedRows: number }
}

export interface ImportLocksResult {
  locks: ImportLockInfo[]
  systemLocked: boolean
}

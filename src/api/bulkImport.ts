/**
 * 服务端大文件导入 API（设置中心 → 大文件导入）。
 *
 * 分片上传刻意用 `application/octet-stream` + 原始 Blob：multipart 会给每片
 * 额外套一层 boundary/头，且服务端还要解析表单；原始字节更省内存，也让
 * proxy.py 的请求体上限检查能按精确字节数生效。
 */
import { del, get, post, put } from '@/utils/request'
import { authParam } from '@/utils/request'
import type {
  CreateImportGroupInput,
  CreateImportJobInput,
  ImportFailureRow,
  ImportGroup,
  ImportGroupDetail,
  ImportGroupListResult,
  ImportJob,
  ImportJobDetail,
  ImportJobListResult,
  ImportLocksResult,
} from '@/types/bulkImport'

export const IMPORT_CHUNK_SIZE = 8 * 1024 * 1024

export function createImportJob(input: CreateImportJobInput) {
  return post<{ job: ImportJob; files: Array<{ id: string; fileName: string }> }>(
    '/importJobs', input,
  )
}

export function uploadImportChunk(
  jobId: string,
  fileId: string,
  index: number,
  chunk: Blob,
) {
  return put<{ received: number }>(
    `/importJobs/${jobId}/files/${fileId}/chunks/${index}`,
    chunk,
    {
      headers: { 'Content-Type': 'application/octet-stream' },
      // 8MB 分片在慢网络/生产代理下可能超过全局 30s；分片失败可重传
      timeout: 180000,
    },
  )
}

export function startImportJob(jobId: string) {
  return post<{ job: ImportJob }>(`/importJobs/${jobId}/start`)
}

export function listImportJobs(params: {
  page?: number
  pageSize?: number
  status?: string
  collection?: string
}) {
  return get<ImportJobListResult>('/importJobs', params)
}

export function getImportJob(jobId: string) {
  return get<ImportJobDetail>(`/importJobs/${jobId}`)
}

export function cancelImportJob(jobId: string) {
  return post<{ job: ImportJob }>(`/importJobs/${jobId}/cancel`)
}

export function retryImportJob(jobId: string) {
  return post<{ job: ImportJob }>(`/importJobs/${jobId}/retry`)
}

export function deleteImportJob(jobId: string) {
  return del<{ ok: boolean }>(`/importJobs/${jobId}`)
}

export function listImportFailures(jobId: string, offset = 0, limit = 50) {
  return get<{ total: number; failures: ImportFailureRow[] }>(
    `/importJobs/${jobId}/failures`, { offset, limit },
  )
}

/** 失败明细 CSV 下载地址（浏览器 <a download> 带不了 Authorization，走 access_token）。 */
export function importFailuresExportUrl(jobId: string): string {
  return `/api/importJobs/${jobId}/failures/export${authParam('?')}`
}

// ---------------------------------------------------------------------------
// 多页导入组（M2）
// ---------------------------------------------------------------------------

/** 当前活动的导入锁（只读，任何登录用户可见；数据页据此展示只读横幅）。 */
export function getImportLocks() {
  return get<ImportLocksResult>('/importLocks')
}

export function createImportGroup(input: CreateImportGroupInput) {
  return post<{
    group: ImportGroup
    jobs: Array<{ job: ImportJob; files: Array<{ id: string; fileName: string }> }>
  }>('/importGroups', input)
}

export function startImportGroup(groupId: string) {
  return post<{ group: ImportGroup }>(`/importGroups/${groupId}/start`)
}

export function listImportGroups(params: { page?: number; pageSize?: number; status?: string }) {
  return get<ImportGroupListResult>('/importGroups', params)
}

export function getImportGroup(groupId: string) {
  return get<ImportGroupDetail>(`/importGroups/${groupId}`)
}

export function cancelImportGroup(groupId: string) {
  return post<{ group: ImportGroup }>(`/importGroups/${groupId}/cancel`)
}

export function retryImportGroup(groupId: string) {
  return post<{ group: ImportGroup; resetJobs: number }>(`/importGroups/${groupId}/retry`)
}

export function deleteImportGroup(groupId: string) {
  return del<{ ok: boolean }>(`/importGroups/${groupId}`)
}

/**
 * 运行日志查看（2026-10-14 spec §4）：GET /ai/logs/tail 增量跟尾。
 * 文件白名单与后端 routes/ai_logs.py 的 LOG_FILES 键一一对应。
 */
import { get } from '@/utils/request'

export interface LogTailResponse {
  file: string
  offset: number
  size: number
  rotated: boolean
  truncated: boolean
  missing: boolean
  lines: string[]
}

/** 可用日志清单项（GET /ai/logs/files） */
export interface AdminLogFileInfo {
  name: AdminLogFile
  label: string
  exists: boolean
  size: number
}

/**
 * 后端 LOG_FILES 白名单的逻辑名（前后端两侧同步维护）。
 * 只列有真实写侧的日志：2026-12-05 移除从未有代码写入的 flask_stdout/
 * flask_stderr/server.log/proxy-run.log 与停用的 proxy-opencode.log。
 */
export type AdminLogFile =
  | 'chat' | 'serve' | 'proxy-backend' | 'proxy-mcp' | 'proxy-se'
  | 'proxy-openapi'

/** 查看器切换钮的静态清单（value=逻辑名，label=落盘文件名）。
 *  实际渲染以前端拉取的 /ai/logs/files（只保留 exists && size>0）为准。 */
export const ADMIN_LOG_OPTIONS: { value: AdminLogFile; label: string }[] = [
  { value: 'chat', label: 'ai-chat.log' },
  { value: 'serve', label: 'oc-serve.log' },
  { value: 'proxy-backend', label: 'proxy-backend.log' },
  { value: 'proxy-mcp', label: 'proxy-mcp.log' },
  { value: 'proxy-se', label: 'proxy-se.log' },
  { value: 'proxy-openapi', label: 'proxy-openapi.log' },
]

export function fetchLogTail(
  file: AdminLogFile,
  offset: number,
  limit = 300,
): Promise<LogTailResponse> {
  // 1.5s 后台轮询：失败由调用方转「连接中断」并继续重试，不能让全局拦截器
  // 弹 toast（后端重启/502 会变成循环 toast）或 401 时整页跳 /login（spec §5）。
  return get<LogTailResponse>('/ai/logs/tail', { file, offset, limit }, { silent: true })
}

/** 可用日志清单：前端据此只渲染有内容的页签（避免"永远等待产生"的死页签）。 */
export function fetchLogFiles(): Promise<{ files: AdminLogFileInfo[] }> {
  return get<{ files: AdminLogFileInfo[] }>(
    '/ai/logs/files', undefined, { silent: true },
  )
}

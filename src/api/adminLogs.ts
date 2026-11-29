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

/** 后端 LOG_FILES 白名单的逻辑名（前后端两侧同步维护） */
export type AdminLogFile =
  | 'chat' | 'serve' | 'flask-stdout' | 'flask-stderr' | 'server'
  | 'proxy-run' | 'proxy-backend' | 'proxy-mcp' | 'proxy-opencode'

/** 查看器切换钮的展示清单（value=逻辑名，label=落盘文件名） */
export const ADMIN_LOG_OPTIONS: { value: AdminLogFile; label: string }[] = [
  { value: 'chat', label: 'ai-chat.log' },
  { value: 'serve', label: 'oc-serve.log' },
  { value: 'flask-stdout', label: 'flask_stdout.log' },
  { value: 'flask-stderr', label: 'flask_stderr.log' },
  { value: 'server', label: 'server.log' },
  { value: 'proxy-run', label: 'proxy-run.log' },
  { value: 'proxy-backend', label: 'proxy-backend.log' },
  { value: 'proxy-mcp', label: 'proxy-mcp.log' },
  { value: 'proxy-opencode', label: 'proxy-opencode.log' },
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

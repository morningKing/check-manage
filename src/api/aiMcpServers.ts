import service, { get } from '@/utils/request'

/** 刷新脚本：argv 直接执行（不经 shell），stdout 即新的请求头值。 */
export interface McpCredentialRefresh {
  type: 'command'
  command: string[]
  cwd?: string
  timeoutSec: number
  /** trim（整段）/ last_line（最后一行）/ json:<字段路径> */
  extract: string
}

export interface McpCredentialAutoRefresh {
  enabled: boolean
  intervalMinutes: number
  leadMinutes: number
}

/** 外部 MCP 服务的请求头凭据托管配置。expiresAt 起为平台维护的运行态（只读）。 */
export interface McpCredential {
  /** headers 里哪个键是会过期的凭据（大小写不敏感） */
  header: string
  /** 写入请求头时的前缀；脚本只输出裸值 */
  prefix?: string
  refresh: McpCredentialRefresh
  /** probe：探测到失效才刷新；expire：临期刷新（需 ttlMinutes）；always：每次检查都刷新 */
  trigger: 'probe' | 'expire' | 'always'
  ttlMinutes?: number
  autoRefresh: McpCredentialAutoRefresh
  expiresAt: string | null
  version: number
  lastRefreshAt: string | null
  lastRefreshBy: string | null
  lastStatus: 'ok' | 'failed' | null
  lastError: string | null
  lastCheckAt: string | null
}

/** 表单提交的凭据配置：只含配置键（运行态由平台维护，后端按 header 合并）。 */
export type McpCredentialConfig = Omit<
  McpCredential,
  'expiresAt' | 'version' | 'lastRefreshAt' | 'lastRefreshBy' | 'lastStatus' | 'lastError' | 'lastCheckAt'
>
/** 提交给保存接口的凭据：带运行态的存量对象、纯配置，或 {}（= 未托管/取消托管）。 */
export type McpCredentialInput = McpCredential | McpCredentialConfig | Record<string, never>

export interface McpServer {
  id: string
  name: string
  type: 'remote' | 'local'
  url: string
  command: string[]
  headers: Record<string, string>
  environment: Record<string, string>
  enabled: boolean
  /** {} = 未启用凭据托管 */
  credential?: McpCredential | Record<string, never>
}

export type McpServerInput = Omit<McpServer, 'id' | 'credential'> & {
  credential?: McpCredentialInput
}

/** credential 是否启用（后端对未启用的服务存的是空对象）。 */
export function credentialOf(server: McpServer): McpCredential | null {
  const cred = server.credential as McpCredential | undefined
  return cred && Object.keys(cred).length ? cred : null
}

export type McpCredentialRefreshStatus = 'refreshed' | 'unchanged' | 'cooldown' | 'dry-run'

export interface McpCredentialRefreshResult {
  id: string
  name: string
  status: McpCredentialRefreshStatus
  header: string
  /** 脱敏值（只留末 4 位） */
  headerValue: string
  version: number
  expiresAt: string | null
  lastRefreshAt: string | null
  lastRefreshBy: string | null
}

/** 跑刷新脚本并把新值写回请求头。dryRun=只试跑脚本不落库；force=跳过冷却窗口。 */
export async function refreshMcpCredential(
  id: string, body: { dryRun?: boolean; force?: boolean } = {},
): Promise<McpCredentialRefreshResult> {
  return await service.post(`/ai/mcp-servers/${id}/credential/refresh`, body)
}

export async function listMcpServers(): Promise<{ servers: McpServer[]; internal: InternalMcp }> {
  const r = await get<{ servers: McpServer[]; internal: InternalMcp }>('/ai/mcp-servers')
  return r
}

export async function createMcpServer(body: McpServerInput): Promise<McpServer> {
  // request.ts 响应拦截器已解包 response.data —— 直接返回，勿再解构 .data
  return await service.post('/ai/mcp-servers', body)
}

export async function updateMcpServer(id: string, body: McpServerInput): Promise<McpServer> {
  return await service.put(`/ai/mcp-servers/${id}`, body)
}

export async function deleteMcpServer(id: string): Promise<void> {
  await service.delete(`/ai/mcp-servers/${id}`)
}

/** 平台内置 MCP（check-manage）的管理视图：AI 设置页与外部服务同卡片管理。 */
export interface InternalMcp {
  name: string
  url: string
  enabled: boolean
}

export interface InternalMcpHealth {
  ok: boolean
  latencyMs?: number
  error?: string
  url: string
}

/** 探测内置 MCP 服务器 /health（含延迟；服务器进程未启动时 ok=false）。 */
export function getInternalMcpHealth(): Promise<InternalMcpHealth> {
  return get<InternalMcpHealth>('/ai/mcp-servers/internal/health')
}

/** 切换内置 MCP 开关：仅影响之后新建/清空的会话工作区。 */
export async function setInternalMcpEnabled(enabled: boolean): Promise<InternalMcp> {
  return await service.put('/ai/mcp-servers/internal', { enabled })
}

/** 工具治理（内置 MCP 工具的角色×矩阵）。 */
export interface McpToolRuleInput { role: string; tool_name: string; allowed: boolean }

export interface McpGovernanceTool {
  name: string
  description: string
  access: 'read' | 'write'
  rules: Record<string, boolean>
}

export interface McpGovernanceGroup {
  id: string
  name: string
  order: number
  tools: McpGovernanceTool[]
}

export interface McpGovernance {
  groups: McpGovernanceGroup[]
  roles: { role: string; label: string }[]
}

export function getMcpTools(): Promise<McpGovernance> {
  return get<McpGovernance>('/ai/mcp-tools')
}

export async function putMcpToolRules(
  rules: McpToolRuleInput[],
): Promise<{ updated: number; diff: string }> {
  // request.ts 响应拦截器已解包 response.data —— 直接返回，勿再解构 .data
  return await service.put('/ai/mcp-tool-rules', { rules })
}

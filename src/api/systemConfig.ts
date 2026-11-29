/**
 * 系统配置 API 接口
 */
import { get, put, post, del } from '@/utils/request'
import type {
  SystemConfig,
  SystemConfigUpdate,
  WidgetConfig,
  WidgetLayout,
  WidgetLayoutUpdateItem,
  CreatableWidgetType
} from '@/types'

/** 获取系统配置 */
export function getSystemConfig() {
  return get<SystemConfig>('/system-config')
}

/** 更新系统配置 */
export function updateSystemConfig(data: SystemConfigUpdate) {
  return put<SystemConfig>('/system-config', data)
}

/** 上传全站主题背景图（管理员；multipart，上传即替换） */
export function uploadBackground(file: File) {
  const form = new FormData()
  form.append('file', file)
  return post<{ backgroundUrl: string }>('/system-config/background', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
}

/** 清除主题背景图（回到默认纯色） */
export function deleteBackground() {
  return del<{ ok: boolean }>('/system-config/background')
}

/**
 * 拉取背景图二进制（登录态；404=未设置）。
 * 返回 Blob 供 store 生成 objectURL 铺在全站背景层——不走 CSS url，
 * 避免把 access_token 暴露在样式表里。
 */
export async function fetchBackgroundBlob(): Promise<Blob | null> {
  try {
    const resp = await get<any>('/system-config/background', undefined,
      { responseType: 'blob', silent: true })
    const blob: Blob = resp?.data
    return blob && blob.size > 0 ? blob : null
  } catch {
    return null   // 404（未设置）或瞬时失败——静默回落默认纯色
  }
}

// ==================== 彩蛋音乐（隐藏面板播放） ====================

export interface MusicTrack {
  /** 磁盘上的存储名（唯一 id，也是播放/删除的路径参数） */
  name: string
  /** 字节数 */
  size: number
  /** 上传时间戳（ms），列表即按此排序 = 顺序播放顺序 */
  mtime: number
}

/** 彩蛋音乐列表（登录可见） */
export function listEasterEggMusic() {
  return get<{ tracks: MusicTrack[]; maxMb: number }>('/system-config/music')
}

/** 上传彩蛋音乐（管理员，multipart） */
export function uploadEasterEggMusic(file: File) {
  const form = new FormData()
  form.append('file', file)
  return post<{ track: MusicTrack }>('/system-config/music', form, {
    headers: { 'Content-Type': 'multipart/form-data' },
  })
}

/** 删除彩蛋音乐（管理员） */
export function deleteEasterEggMusic(name: string) {
  return del<{ ok: boolean }>(`/system-config/music/${encodeURIComponent(name)}`)
}

/**
 * 拉取音频二进制（登录态）。播放器按需取 blob 再生成 objectURL——
 * 与背景图同思路，避免把 access_token 拼进 <audio src>。
 */
export async function fetchEasterEggMusicBlob(name: string): Promise<Blob> {
  const resp = await get<any>(`/system-config/music/${encodeURIComponent(name)}`,
    undefined, { responseType: 'blob' })
  const blob: Blob = resp?.data
  if (!blob || blob.size === 0) throw new Error('音频为空')
  return blob
}

/** 获取首页区块列表。all=true 时返回全部区块（含未启用，需 admin.home_widgets 权限），供配置页使用 */
export function getHomeWidgets(all = false) {
  return get<WidgetConfig[]>('/home-widgets', all ? { all: true } : undefined)
}

/** 批量更新区块配置 */
export function batchUpdateHomeWidgets(widgets: Partial<WidgetConfig>[]) {
  return put<WidgetConfig[]>('/home-widgets', { widgets })
}

/** 创建自定义区块。传 layout 时按指定网格坐标创建（区块面板拖拽新增用），不传则追加到底部 */
export function createHomeWidget(data: {
  widgetType: CreatableWidgetType
  title?: string
  content: Record<string, any>
  visibleRoles?: string[]
  layout?: WidgetLayout
}) {
  return post<WidgetConfig>('/home-widgets', data)
}

/** 删除区块 */
export function deleteHomeWidget(id: string) {
  return del<{ success: boolean }>(`/home-widgets/${id}`)
}

/** 批量保存区块网格布局（x/y/w/h），后端会按新阅读顺序重算 order */
export function updateWidgetsLayout(layout: WidgetLayoutUpdateItem[]) {
  return put<WidgetConfig[]>('/home-widgets/layout', { layout })
}
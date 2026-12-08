/**
 * 数据页 Excel 视图格式状态 API（2026-12-03）。
 *
 * 按 (用户, 页面) 存「格式叠加层」（样式/列宽行高/冻结/合并/筛选），
 * 不含数据值；数据页每次用最新数据重建 workbook 后叠加。
 * silent: 辅助功能失败不弹全局 toast；返回失败时前端静默回退本地缓存。
 */
import { get, put } from '@/utils/request'
import type { ExcelFormatState } from '@/utils/univerHelper'

export interface ExcelViewStateResponse {
  state: ExcelFormatState | null
  updatedAt: string | null
}

export interface SaveExcelViewStateResponse {
  success: boolean
  updatedAt: string
}

export function getExcelViewState(pageId: string) {
  return get<ExcelViewStateResponse>(
    `/excel-view-states/${encodeURIComponent(pageId)}`,
    undefined,
    // 5s 超时：格式恢复是辅助能力，不能长时间挡住 Excel 视图首屏
    { silent: true, timeout: 5000 }
  )
}

export function saveExcelViewState(pageId: string, state: ExcelFormatState) {
  return put<SaveExcelViewStateResponse>(
    `/excel-view-states/${encodeURIComponent(pageId)}`,
    { state },
    { silent: true }
  )
}

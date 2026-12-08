/**
 * echarts-gl 2.0.9 无类型声明（peer 也只声明到 echarts ^5，项目为 echarts 6）。
 * 2.0.9 的 lib/export 采用 install() 函数导出（`export { install as Bar3DChart }`），
 * 直接传给 echarts.use() 作为 extension installer；
 * 类型安全由 ChartRenderer 内部对 option/series 的使用保证。
 */
declare module 'echarts-gl/charts' {
  export function Bar3DChart(registers: any): void
  export function Line3DChart(registers: any): void
  export function Scatter3DChart(registers: any): void
  export function Lines3DChart(registers: any): void
  export function SurfaceChart(registers: any): void
}

declare module 'echarts-gl/components' {
  export function Grid3DComponent(registers: any): void
}

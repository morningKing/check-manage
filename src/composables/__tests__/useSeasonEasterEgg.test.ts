/** 四季彩蛋 composable：Konami 序列判定 + 输入控件守卫 + 持久化。 */
import { describe, it, expect, beforeEach, afterEach } from 'vitest'
import { defineComponent } from 'vue'
import { mount } from '@vue/test-utils'

import {
  matchSeasonSequence, SEASON_SEQUENCE, useSeasonEasterEgg,
} from '../useSeasonEasterEgg'

// ---------------------------------------------------------------------------
// 纯函数：序列判定
// ---------------------------------------------------------------------------

describe('matchSeasonSequence', () => {
  it('完整序列命中', () => {
    expect(matchSeasonSequence([...SEASON_SEQUENCE])).toBe(true)
  })

  it('前面有无关按键时命中尾部滑窗', () => {
    expect(matchSeasonSequence(['ArrowLeft', ...SEASON_SEQUENCE])).toBe(true)
  })

  it('长度不足不命中', () => {
    expect(matchSeasonSequence(SEASON_SEQUENCE.slice(1))).toBe(false)
  })

  it('顺序错不命中', () => {
    expect(matchSeasonSequence(['ArrowUp', 'ArrowDown', 'ArrowUp', 'ArrowDown'])).toBe(false)
  })
})

// ---------------------------------------------------------------------------
// composable：keydown 流 → 面板开合 / 输入控件守卫 / 持久化
// ---------------------------------------------------------------------------

function key(key: string): KeyboardEvent {
  return new KeyboardEvent('keydown', { key, bubbles: true })
}

/** 挂一个使用该 composable 的宿主组件，并把内部状态暴露出来供断言 */
function mountHost() {
  let exposed!: ReturnType<typeof useSeasonEasterEgg>
  const Host = defineComponent({
    template: '<div />',
    setup() {
      exposed = useSeasonEasterEgg()
      return { panelOpen: exposed.panelOpen, settings: exposed.settings }
    },
  })
  const w = mount(Host)
  return { w, exposed }
}

describe('useSeasonEasterEgg', () => {
  beforeEach(() => localStorage.clear())
  afterEach(() => localStorage.clear())

  it('键入完整序列 → 面板打开；再来一遍 → 关闭（对称开合）', () => {
    const { exposed } = mountHost()
    expect(exposed.panelOpen.value).toBe(false)
    for (const k of SEASON_SEQUENCE) window.dispatchEvent(key(k))
    expect(exposed.panelOpen.value).toBe(true)
    for (const k of SEASON_SEQUENCE) window.dispatchEvent(key(k))
    expect(exposed.panelOpen.value).toBe(false)
    for (const k of SEASON_SEQUENCE) window.dispatchEvent(key(k))
    expect(exposed.panelOpen.value).toBe(true)
  })

  it('输入框内的方向键不计数（守卫）', () => {
    const { exposed } = mountHost()
    const input = document.createElement('input')
    document.body.appendChild(input)
    for (const k of SEASON_SEQUENCE) input.dispatchEvent(key(k))
    expect(exposed.panelOpen.value).toBe(false)
    // textarea 同样守卫
    const ta = document.createElement('textarea')
    document.body.appendChild(ta)
    for (const k of SEASON_SEQUENCE) ta.dispatchEvent(key(k))
    expect(exposed.panelOpen.value).toBe(false)
    input.remove()
    ta.remove()
  })

  it('混入无关按键后仍按滑窗尾部命中', () => {
    const { exposed } = mountHost()
    window.dispatchEvent(key('ArrowLeft'))
    for (const k of SEASON_SEQUENCE) window.dispatchEvent(key(k))
    expect(exposed.panelOpen.value).toBe(true)
  })

  it('改设置后写入 localStorage；重启组件读回（持久化）', async () => {
    const { exposed, w } = mountHost()
    exposed.settings.season = 'winter'
    exposed.settings.color = '#aabbcc'
    exposed.settings.opacity = 0.5
    exposed.settings.density = 1.8
    await w.vm.$nextTick()   // deep watch 异步 flush，落盘在微任务之后
    expect(JSON.parse(localStorage.getItem('check-manage:seasonEffects')!))
      .toEqual({ season: 'winter', color: '#aabbcc', opacity: 0.5, density: 1.8 })
    w.unmount()
    // 重新挂载 → 读回持久化值
    const { exposed: again, w: w2 } = mountHost()
    expect(again.settings.season).toBe('winter')
    expect(again.settings.color).toBe('#aabbcc')
    expect(again.settings.opacity).toBe(0.5)
    expect(again.settings.density).toBe(1.8)
    w2.unmount()
  })
})

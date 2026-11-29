/**
 * 四季彩蛋（Konami ↑↑↓↓ 唤出季节面板）。
 *
 * 序列判定拆成纯函数 matchSeasonSequence 便于单测；输入控件（input/textarea/
 * select/contenteditable）内的方向键是移动光标，不计数——否则在表单里按方向
 * 键会误触发彩蛋面板。设置持久化到 localStorage（STORAGE_KEYS.SEASON_EFFECTS）。
 */
import { onMounted, onUnmounted, reactive, ref, watch } from 'vue'
import { getStorage, setStorage, STORAGE_KEYS } from '@/utils/storage'

export type SeasonKind = 'off' | 'spring' | 'summer' | 'autumn' | 'winter'

export interface SeasonSettings {
  season: SeasonKind
  /** 自定义颜色（空串 = 按季节默认配色） */
  color: string
  /** 整体透明度 0.1-1 */
  opacity: number
  /** 粒子密度倍率（0.2-3，1=季节基准数量） */
  density: number
}

/** 触发序列（Konami 前四步）：↑ ↑ ↓ ↓ */
export const SEASON_SEQUENCE = ['ArrowUp', 'ArrowUp', 'ArrowDown', 'ArrowDown']

/** 滑窗尾部是否命中序列（buffer 是最近的按键流） */
export function matchSeasonSequence(buffer: string[]): boolean {
  if (buffer.length < SEASON_SEQUENCE.length) return false
  const tail = buffer.slice(-SEASON_SEQUENCE.length)
  return SEASON_SEQUENCE.every((k, i) => tail[i] === k)
}

function isEditableTarget(t: EventTarget | null): boolean {
  const el = t as HTMLElement | null
  if (!el) return false
  const tag = (el.tagName || '').toUpperCase()
  return tag === 'INPUT' || tag === 'TEXTAREA' || tag === 'SELECT'
    || el.isContentEditable === true
}

const DEFAULTS: SeasonSettings = { season: 'off', color: '', opacity: 0.9, density: 1 }

export function useSeasonEasterEgg() {
  const settings = reactive<SeasonSettings>({
    ...DEFAULTS,
    ...getStorage<Partial<SeasonSettings>>(STORAGE_KEYS.SEASON_EFFECTS, {}),
  })
  const panelOpen = ref(false)
  let buffer: string[] = []

  watch(settings, () => {
    setStorage(STORAGE_KEYS.SEASON_EFFECTS, {
      season: settings.season, color: settings.color,
      opacity: settings.opacity, density: settings.density,
    })
  }, { deep: true })

  function onKeydown(e: KeyboardEvent) {
    if (isEditableTarget(e.target)) return
    if (!e.key.startsWith('Arrow')) return
    buffer.push(e.key)
    if (buffer.length > SEASON_SEQUENCE.length) {
      buffer = buffer.slice(-SEASON_SEQUENCE.length)
    }
    if (matchSeasonSequence(buffer)) {
      buffer = []
      panelOpen.value = !panelOpen.value
    }
  }

  onMounted(() => window.addEventListener('keydown', onKeydown))
  onUnmounted(() => window.removeEventListener('keydown', onKeydown))

  function closePanel() {
    panelOpen.value = false
  }

  return { settings, panelOpen, closePanel }
}

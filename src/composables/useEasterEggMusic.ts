/**
 * 彩蛋音乐播放器（隐藏彩蛋面板的「音乐」页签）。
 *
 * 设计要点：
 * - **模块级单例**：audio 元素与曲目状态挂在模块作用域，面板关闭后音乐继续
 *   播放；重新唤出面板时状态原样恢复。
 * - **登录态拉流**：音频走 axios blob（带 JWT）→ objectURL 喂给 <audio>，
 *   不把 token 拼进 src；同一曲目缓存 objectURL，切歌不重复下载。
 * - **顺序 / 随机**：顺序=列表（上传时间）循环；随机=每次随机且不与当前
 *   重复（>1 首时）。`computeNextIndex` 拆成纯函数便于单测。
 * - 播放模式与音量持久化到 localStorage（STORAGE_KEYS.EASTER_EGG_MUSIC）。
 */
import { computed, ref, watch } from 'vue'
import { getStorage, setStorage, STORAGE_KEYS } from '@/utils/storage'
import {
  fetchEasterEggMusicBlob, listEasterEggMusic, type MusicTrack,
} from '@/api/systemConfig'

export type MusicPlayMode = 'sequence' | 'random'

const SAVED = getStorage<Partial<{ mode: MusicPlayMode; volume: number }>>(
  STORAGE_KEYS.EASTER_EGG_MUSIC, {})

export const tracks = ref<MusicTrack[]>([])
export const loading = ref(false)
export const loadError = ref('')
export const currentIndex = ref(-1)
export const playing = ref(false)
export const playError = ref('')
export const mode = ref<MusicPlayMode>(SAVED.mode === 'random' ? 'random' : 'sequence')
export const volume = ref(
  typeof SAVED.volume === 'number' ? Math.min(1, Math.max(0, SAVED.volume)) : 0.7)

export const currentTrack = computed<MusicTrack | null>(
  () => tracks.value[currentIndex.value] || null)

watch([mode, volume], () => {
  setStorage(STORAGE_KEYS.EASTER_EGG_MUSIC, { mode: mode.value, volume: volume.value })
})

/**
 * 下一首索引（纯函数）。顺序模式循环；随机模式在 total>1 时跳过当前曲目，
 * 保证「随机」不会原地重复。random 参数可注入便于测试。
 */
export function computeNextIndex(
  current: number, total: number, m: MusicPlayMode,
  random: () => number = Math.random,
): number {
  if (total <= 0) return -1
  if (m === 'sequence') return (current + 1) % total
  if (total === 1) return 0
  let idx = Math.floor(random() * (total - 1))
  if (current >= 0 && idx >= current) idx += 1
  return Math.min(idx, total - 1)
}

let audio: HTMLAudioElement | null = null
const urlCache = new Map<string, string>()
let playSeq = 0

function ensureAudio(): HTMLAudioElement {
  if (!audio) {
    audio = new Audio()
    audio.preload = 'auto'
    audio.volume = volume.value
    audio.addEventListener('ended', () => { void playNext() })
    audio.addEventListener('error', () => {
      playing.value = false
      playError.value = '音频加载失败，可尝试重新播放或换一首'
    })
  }
  return audio
}

watch(volume, (v) => { if (audio) audio.volume = v })

async function resolveUrl(track: MusicTrack): Promise<string> {
  const cached = urlCache.get(track.name)
  if (cached) return cached
  const blob = await fetchEasterEggMusicBlob(track.name)
  const url = URL.createObjectURL(blob)
  urlCache.set(track.name, url)
  return url
}

function describeError(e: unknown): string {
  const name = (e as { name?: string } | null)?.name
  if (name === 'NotAllowedError') return '浏览器拦截了自动播放，请再点一次播放按钮'
  if (name === 'AbortError') return ''
  return '播放失败，请稍后重试'
}

/** 播放指定曲目（索引越界忽略） */
export async function playAt(index: number): Promise<void> {
  if (index < 0 || index >= tracks.value.length) return
  const seq = ++playSeq
  playError.value = ''
  currentIndex.value = index
  const track = tracks.value[index]
  try {
    const url = await resolveUrl(track)
    if (seq !== playSeq) return   // 拉流期间用户已切歌：丢弃这次结果
    const a = ensureAudio()
    if (a.src !== url) a.src = url
    await a.play()
    playing.value = true
  } catch (e) {
    if (seq !== playSeq) return
    playing.value = false
    playError.value = describeError(e)
  }
}

/** 播放/暂停切换；未选曲时从第一首开始 */
export async function togglePlay(): Promise<void> {
  if (playing.value && audio) {
    audio.pause()
    playing.value = false
    return
  }
  playError.value = ''
  if (currentIndex.value < 0) {
    await playAt(0)
    return
  }
  if (audio && audio.src) {
    try {
      await audio.play()
      playing.value = true
    } catch (e) {
      playing.value = false
      playError.value = describeError(e)
    }
    return
  }
  await playAt(currentIndex.value)
}

/** 下一首（顺序循环 / 随机不重复） */
export async function playNext(): Promise<void> {
  const idx = computeNextIndex(currentIndex.value, tracks.value.length, mode.value)
  if (idx >= 0) await playAt(idx)
}

/** 上一首（顺序回绕；随机模式同样回绕到列表末尾——「上一首」保持确定性） */
export async function playPrev(): Promise<void> {
  const n = tracks.value.length
  if (!n) return
  await playAt(currentIndex.value <= 0 ? n - 1 : currentIndex.value - 1)
}

export function pause(): void {
  if (audio) audio.pause()
  playing.value = false
}

/** 拉取曲目列表（面板打开 / 管理页刷新时调用） */
export async function loadTracks(): Promise<void> {
  if (loading.value) return
  loading.value = true
  loadError.value = ''
  try {
    const resp = await listEasterEggMusic()
    tracks.value = resp.tracks || []
    if (currentIndex.value >= tracks.value.length) {
      pause()
      currentIndex.value = -1
    }
  } catch {
    loadError.value = '音乐列表加载失败，请稍后重试'
  } finally {
    loading.value = false
  }
}

/** 释放全部 objectURL（登出/测试清理用；播放器单例一般不需要调用） */
export function clearMusicCache(): void {
  for (const url of urlCache.values()) URL.revokeObjectURL(url)
  urlCache.clear()
}

export function useEasterEggMusic() {
  return {
    tracks, loading, loadError, currentIndex, playing, playError,
    mode, volume, currentTrack,
    loadTracks, playAt, togglePlay, playNext, playPrev, pause, clearMusicCache,
  }
}

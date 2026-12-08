/** 彩蛋音乐播放器：nextIndex 序列算法 + 列表加载 + 播放/切歌/持久化。 */
import { describe, it, expect, beforeEach, afterEach, vi } from 'vitest'
import { nextTick } from 'vue'

vi.mock('@/api/systemConfig', () => ({
  listEasterEggMusic: vi.fn(async () => ({
    tracks: [
      { name: 'a.mp3', size: 10, mtime: 1 },
      { name: 'b.mp3', size: 20, mtime: 2 },
      { name: 'c.mp3', size: 30, mtime: 3 },
    ],
    maxMb: 50,
  })),
  fetchEasterEggMusicBlob: vi.fn(async () => new Blob(['fake-audio'])),
}))

import {
  clearMusicCache, computeNextIndex, currentIndex, currentTrack, loadError,
  loadTracks, mode, pause, playAt, playError, playNext, playPrev, playing,
  tracks, togglePlay, volume,
} from '../useEasterEggMusic'
import { fetchEasterEggMusicBlob } from '@/api/systemConfig'

// ---------------------------------------------------------------------------
// 纯函数：下一首索引
// ---------------------------------------------------------------------------

describe('computeNextIndex', () => {
  it('顺序模式循环推进', () => {
    expect(computeNextIndex(-1, 3, 'sequence')).toBe(0)
    expect(computeNextIndex(0, 3, 'sequence')).toBe(1)
    expect(computeNextIndex(2, 3, 'sequence')).toBe(0)
  })

  it('空列表返回 -1', () => {
    expect(computeNextIndex(0, 0, 'sequence')).toBe(-1)
    expect(computeNextIndex(0, 0, 'random')).toBe(-1)
  })

  it('随机模式单曲恒为 0', () => {
    expect(computeNextIndex(0, 1, 'random')).toBe(0)
  })

  it('随机模式跳过当前曲目（不原地重复）', () => {
    // random()=0 → 候选 0；当前为 0 时顺延到 1
    expect(computeNextIndex(0, 3, 'random', () => 0)).toBe(1)
    // random()≈0.99 → 候选 1；当前为 0 时顺延到 2
    expect(computeNextIndex(0, 3, 'random', () => 0.99)).toBe(2)
    // 当前为 1，候选 0 < 1 → 保持 0
    expect(computeNextIndex(1, 3, 'random', () => 0)).toBe(0)
  })

  it('随机模式结果始终在范围内且不等于当前', () => {
    for (let cur = 0; cur < 3; cur++) {
      for (const r of [0, 0.2, 0.5, 0.8, 0.999]) {
        const idx = computeNextIndex(cur, 3, 'random', () => r)
        expect(idx).toBeGreaterThanOrEqual(0)
        expect(idx).toBeLessThan(3)
        expect(idx).not.toBe(cur)
      }
    }
  })
})

// ---------------------------------------------------------------------------
// 播放器状态机
// ---------------------------------------------------------------------------

describe('useEasterEggMusic 播放器', () => {
  beforeEach(() => {
    localStorage.clear()
    clearMusicCache()   // objectURL 缓存是模块级单例，跨用例必须清
    pause()
    tracks.value = []
    currentIndex.value = -1
    playError.value = ''
    loadError.value = ''
    vi.clearAllMocks()
    // jsdom 不实现媒体播放/对象 URL，打桩到可断言状态
    vi.spyOn(window.HTMLMediaElement.prototype, 'play')
      .mockImplementation(() => Promise.resolve())
    vi.spyOn(window.HTMLMediaElement.prototype, 'pause')
      .mockImplementation(() => {})
    ;(URL as any).createObjectURL = vi.fn(() => 'blob:mock-audio')
    ;(URL as any).revokeObjectURL = vi.fn()
  })

  afterEach(() => {
    pause()
    vi.restoreAllMocks()
  })

  it('loadTracks 拉取列表', async () => {
    await loadTracks()
    expect(tracks.value.map(t => t.name)).toEqual(['a.mp3', 'b.mp3', 'c.mp3'])
    expect(currentTrack.value).toBeNull()
  })

  it('playAt 播放指定曲目：index/playing/audio.src', async () => {
    await loadTracks()
    await playAt(1)
    expect(currentIndex.value).toBe(1)
    expect(playing.value).toBe(true)
    expect(currentTrack.value?.name).toBe('b.mp3')
    expect(fetchEasterEggMusicBlob).toHaveBeenCalledWith('b.mp3')
    expect(URL.createObjectURL).toHaveBeenCalled()
  })

  it('切歌复用 objectURL 缓存（同一曲目不重复拉流）', async () => {
    await loadTracks()
    await playAt(0)
    await playAt(1)
    await playAt(0)
    expect(fetchEasterEggMusicBlob).toHaveBeenCalledTimes(2)
  })

  it('togglePlay 暂停 / 恢复', async () => {
    await loadTracks()
    await playAt(0)
    await togglePlay()
    expect(playing.value).toBe(false)
    await togglePlay()
    expect(playing.value).toBe(true)
  })

  it('顺序模式 playNext 循环，playPrev 回绕', async () => {
    await loadTracks()
    mode.value = 'sequence'
    await playAt(2)
    await playNext()
    expect(currentIndex.value).toBe(0)   // 2 → 0
    await playPrev()
    expect(currentIndex.value).toBe(2)   // 0 → 2（回绕）
  })

  it('随机模式 next 与当前曲目不同', async () => {
    await loadTracks()
    mode.value = 'random'
    for (let i = 0; i < 8; i++) {
      const before = currentIndex.value
      await playNext()
      expect(currentIndex.value).toBeGreaterThanOrEqual(0)
      expect(currentIndex.value).not.toBe(before)
    }
  })

  it('播放失败给出提示且不卡在 playing', async () => {
    await loadTracks()
    vi.mocked(fetchEasterEggMusicBlob).mockRejectedValueOnce(new Error('boom'))
    await playAt(0)
    expect(playing.value).toBe(false)
    expect(playError.value).toContain('播放失败')
  })

  it('mode/volume 变更写入 localStorage（持久化）', async () => {
    mode.value = 'random'
    volume.value = 0.35
    await nextTick()
    expect(JSON.parse(localStorage.getItem('check-manage:easterEggMusic')!))
      .toEqual({ mode: 'random', volume: 0.35 })
  })
})

<template>
  <div class="season-panel" data-test="season-panel">
    <div class="season-panel__title">
      <span>🎉 彩蛋面板</span>
      <el-button text size="small" data-test="season-close" @click="$emit('close')">
        <el-icon><Close /></el-icon>
      </el-button>
    </div>

    <el-tabs v-model="tab" class="season-panel__tabs" data-test="egg-tabs">
      <el-tab-pane label="🌸 季节" name="season">
        <div class="season-panel__row">
          <el-radio-group v-model="settings.season" size="small" data-test="season-radio">
            <el-radio-button value="spring">🌸 春</el-radio-button>
            <el-radio-button value="summer">🍃 夏</el-radio-button>
            <el-radio-button value="autumn">🍂 秋</el-radio-button>
            <el-radio-button value="winter">❄️ 冬</el-radio-button>
            <el-radio-button value="off">关闭</el-radio-button>
          </el-radio-group>
        </div>

        <div class="season-panel__row">
          <span class="season-panel__label">颜色</span>
          <el-color-picker v-model="colorModel" size="small" data-test="season-color" />
          <el-button v-if="settings.color" text size="small" @click="settings.color = ''">跟随季节</el-button>
        </div>

        <div class="season-panel__row">
          <span class="season-panel__label">透明度</span>
          <el-slider v-model="settings.opacity" :min="0.1" :max="1" :step="0.05"
                     data-test="season-opacity" style="flex: 1" />
          <span class="season-panel__val">{{ Math.round(settings.opacity * 100) }}%</span>
        </div>

        <div class="season-panel__row">
          <span class="season-panel__label">密度</span>
          <el-slider v-model="settings.density" :min="0.2" :max="3" :step="0.1"
                     data-test="season-density" style="flex: 1" />
          <span class="season-panel__val">×{{ settings.density.toFixed(1) }}</span>
        </div>

        <div class="season-panel__hint">春=花雨 · 夏=绿叶 · 秋=枫叶 · 冬=雪花；再次按 ↑↑↓↓ 关闭本面板，设置自动保存</div>
      </el-tab-pane>

      <el-tab-pane label="🎵 音乐" name="music">
        <div class="music-now" data-test="music-now">
          <el-icon><Headset /></el-icon>
          <span class="music-now__name" :title="currentTrack?.name">
            {{ currentTrack ? currentTrack.name : '未在播放' }}
          </span>
        </div>

        <div class="season-panel__row">
          <el-button circle size="small" :disabled="!tracks.length"
                     title="上一首" data-test="music-prev" @click="playPrev">
            <el-icon><DArrowLeft /></el-icon>
          </el-button>
          <el-button circle type="primary" size="small" :disabled="!tracks.length"
                     data-test="music-toggle" @click="togglePlay">
            <el-icon><component :is="playing ? VideoPause : VideoPlay" /></el-icon>
          </el-button>
          <el-button circle size="small" :disabled="!tracks.length"
                     title="下一首" data-test="music-next" @click="playNext">
            <el-icon><DArrowRight /></el-icon>
          </el-button>
          <el-radio-group v-model="musicMode" size="small" data-test="music-mode">
            <el-radio-button value="sequence">顺序</el-radio-button>
            <el-radio-button value="random">随机</el-radio-button>
          </el-radio-group>
        </div>

        <div class="season-panel__row">
          <span class="season-panel__label">音量</span>
          <el-slider v-model="musicVolume" :min="0" :max="1" :step="0.05"
                     data-test="music-volume" style="flex: 1" />
          <span class="season-panel__val">{{ Math.round(volume * 100) }}%</span>
        </div>

        <div v-if="tracks.length" class="music-list" data-test="music-list">
          <div v-for="(t, i) in tracks" :key="t.name" class="music-list__item"
               :class="{ 'is-active': i === currentIndex }"
               :title="t.name" data-test="music-track" @click="playAt(i)">
            <span class="music-list__idx">{{ i === currentIndex && playing ? '♪' : i + 1 }}</span>
            <span class="music-list__name">{{ t.name }}</span>
          </div>
        </div>
        <div v-else-if="loading" class="season-panel__hint">音乐列表加载中…</div>
        <div v-else class="season-panel__hint">
          {{ loadError || '还没有音乐。管理员可在「设置中心 → 系统设置 → 彩蛋音乐」上传。' }}
        </div>

        <div v-if="playError" class="music-error" data-test="music-error">{{ playError }}</div>
        <div class="season-panel__hint">关闭面板后音乐继续播放；回复面板可暂停或切歌。</div>
      </el-tab-pane>
    </el-tabs>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { Close, DArrowLeft, DArrowRight, Headset, VideoPause, VideoPlay } from '@element-plus/icons-vue'
import {
  ElButton, ElColorPicker, ElIcon, ElRadioButton, ElRadioGroup, ElSlider,
  ElTabPane, ElTabs,
} from 'element-plus'
import type { SeasonSettings } from '@/composables/useSeasonEasterEgg'
import {
  loadTracks, playing, playNext, playPrev, playAt, togglePlay, loadError, loading,
  currentIndex, currentTrack, mode, tracks, volume, playError,
  type MusicPlayMode,
} from '@/composables/useEasterEggMusic'

const props = defineProps<{ settings: SeasonSettings }>()
defineEmits<{ (e: 'close'): void }>()

// 首次唤出默认看季节页；「音乐」页签独立记忆（面板是 v-if 挂载，仅会话内有效）
const tab = ref<'season' | 'music'>('season')

/** el-color-picker 的空值语义是 null；配置里用 '' 表示「跟随季节默认配色」 */
const colorModel = computed({
  get: () => props.settings.color || null,
  set: (v: string | null) => { props.settings.color = v || '' },
})

// 播放模式/音量是模块级单例 ref，v-model 经本地 computed 代理写入，
// 避免模板对导入绑定直接赋值
const musicMode = computed({
  get: () => mode.value,
  set: (v: MusicPlayMode) => { mode.value = v },
})
const musicVolume = computed({
  get: () => volume.value,
  set: (v: number) => { volume.value = v },
})

onMounted(() => { void loadTracks() })
</script>

<style scoped>
.season-panel {
  position: fixed;
  top: 68px;
  right: 20px;
  z-index: 2100;
  width: 330px;
  padding: 12px 14px;
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 10px;
  box-shadow: 0 6px 24px rgba(15, 23, 42, 0.14);
}

.season-panel__title {
  display: flex;
  align-items: center;
  justify-content: space-between;
  font-size: 14px;
  font-weight: 600;
  color: var(--el-text-color-primary);
  margin-bottom: 4px;
}

/* 页签头压缩高度，面板保持紧凑 */
.season-panel__tabs :deep(.el-tabs__header) {
  margin-bottom: 10px;
}

.season-panel__tabs :deep(.el-tabs__item) {
  height: 30px;
  line-height: 30px;
  font-size: 13px;
}

.season-panel__row {
  display: flex;
  align-items: center;
  gap: 8px;
  margin-bottom: 10px;
}

.season-panel__label {
  font-size: 13px;
  color: var(--el-text-color-regular);
  width: 40px;
  flex-shrink: 0;
}

.season-panel__val {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  width: 38px;
  text-align: right;
}

.season-panel__hint {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  line-height: 1.5;
  margin-top: 6px;
}

/* ==================== 音乐页签 ==================== */

.music-now {
  display: flex;
  align-items: center;
  gap: 6px;
  margin-bottom: 10px;
  padding: 6px 8px;
  border-radius: 6px;
  background: var(--el-fill-color-light);
  color: var(--el-text-color-primary);
  font-size: 13px;
}

.music-now__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.music-list {
  max-height: 180px;
  overflow-y: auto;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  margin-top: 2px;
}

.music-list__item {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 8px;
  font-size: 13px;
  color: var(--el-text-color-regular);
  cursor: pointer;
}

.music-list__item:hover {
  background: var(--el-fill-color-light);
}

.music-list__item.is-active {
  color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
}

.music-list__idx {
  width: 16px;
  flex-shrink: 0;
  text-align: center;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.music-list__item.is-active .music-list__idx {
  color: var(--el-color-primary);
}

.music-list__name {
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.music-error {
  margin-top: 6px;
  font-size: 12px;
  color: var(--el-color-danger);
}
</style>

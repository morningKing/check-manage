<template>
  <div class="season-panel" data-test="season-panel">
    <div class="season-panel__title">
      <span>🌸 季节彩蛋</span>
      <el-button text size="small" data-test="season-close" @click="$emit('close')">
        <el-icon><Close /></el-icon>
      </el-button>
    </div>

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
  </div>
</template>

<script setup lang="ts">
import { computed } from 'vue'
import { Close } from '@element-plus/icons-vue'
import { ElButton, ElColorPicker, ElIcon, ElRadioButton, ElRadioGroup, ElSlider } from 'element-plus'
import type { SeasonSettings } from '@/composables/useSeasonEasterEgg'

const props = defineProps<{ settings: SeasonSettings }>()
defineEmits<{ (e: 'close'): void }>()

/** el-color-picker 的空值语义是 null；配置里用 '' 表示「跟随季节默认配色」 */
const colorModel = computed({
  get: () => props.settings.color || null,
  set: (v: string | null) => { props.settings.color = v || '' },
})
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
  margin-bottom: 10px;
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
}
</style>

<script setup lang="ts">
/**
 * 模型 + 推理档位合并选择器（参考 ZCode 的 composer 形态）。
 *
 * - 一个触发器：`模型 label · 档位`；
 * - 弹层：搜索框 + 按 provider 分组的模型列表 + 当前模型的档位 chips；
 * - 选模型不关闭弹层，方便继续选档位；选档位后关闭；
 * - 切到不支持当前档位的模型时自动清空档位，避免把无效 variant 发给后端。
 */
import { computed, nextTick, ref } from 'vue'
import { ElInput, ElPopover } from 'element-plus'
import { ArrowDown, Check, Search } from '@element-plus/icons-vue'
import type { ModelInfo } from '@/api/aiChat'

const props = withDefaults(defineProps<{
  /** 选中的模型 id，'' = 跟随服务端默认 */
  modelValue: string
  /** 推理档位，'' = 模型默认 */
  variant: string
  models: ModelInfo[]
  /** 服务端默认模型 id */
  defaultModel: string
  loading?: boolean
  disabled?: boolean
}>(), {
  loading: false,
  disabled: false,
})

const emit = defineEmits<{
  (e: 'update:modelValue', v: string): void
  (e: 'update:variant', v: string): void
  (e: 'open'): void
}>()

const open = ref(false)
const query = ref('')
const searchRef = ref<{ focus: () => void } | null>(null)

function modelFor(id: string): ModelInfo | undefined {
  const target = id || props.defaultModel
  return target ? props.models.find((m) => m.id === target) : undefined
}

const selectedModel = computed(() => modelFor(props.modelValue))
const defaultModelInfo = computed(() => modelFor(''))
const variants = computed(() => selectedModel.value?.variants ?? [])

/** 触发器主标签：显式选择显示模型名；未选择显示服务端默认模型名 */
const modelLabel = computed(() => {
  if (props.modelValue) return selectedModel.value?.label || props.modelValue
  return defaultModelInfo.value?.label || '默认模型'
})

const showDefault = computed(() => {
  const q = query.value.trim().toLowerCase()
  if (!q) return true
  return '默认模型'.includes(q)
    || (defaultModelInfo.value?.label || '').toLowerCase().includes(q)
})

const groups = computed(() => {
  const q = query.value.trim().toLowerCase()
  const map = new Map<string, ModelInfo[]>()
  for (const m of props.models) {
    if (q && !`${m.label} ${m.id} ${m.modelID}`.toLowerCase().includes(q)) {
      continue
    }
    const key = m.providerID || '其他'
    const arr = map.get(key)
    if (arr) arr.push(m)
    else map.set(key, [m])
  }
  return [...map.entries()]
    .sort(([a], [b]) => a.localeCompare(b))
    .map(([provider, models]) => ({
      provider,
      models: [...models].sort((a, b) => a.label.localeCompare(b.label)),
    }))
})

function chooseModel(id: string) {
  emit('update:modelValue', id)
  const m = modelFor(id)
  if (props.variant && !(m?.variants || []).includes(props.variant)) {
    emit('update:variant', '')
  }
}

function chooseVariant(v: string) {
  emit('update:variant', v)
  open.value = false
}

function onShow() {
  query.value = ''
  emit('open')
  nextTick(() => searchRef.value?.focus())
}
</script>

<template>
  <ElPopover
    v-model:visible="open"
    trigger="click"
    placement="top-end"
    :width="360"
    :show-arrow="false"
    popper-class="model-picker__popper"
    @show="onShow"
  >
    <template #reference>
      <button
        type="button"
        class="model-picker__trigger"
        :class="{ 'is-open': open }"
        :disabled="disabled"
        data-test="composer-model-picker"
        title="选择模型与推理档位"
        aria-label="选择模型与推理档位"
      >
        <span class="model-picker__name">{{ modelLabel }}</span>
        <span v-if="!modelValue && defaultModelInfo" class="model-picker__badge">默认</span>
        <span v-if="variant" class="model-picker__variant">{{ variant }}</span>
        <ArrowDown class="model-picker__caret" />
      </button>
    </template>

    <div class="model-picker" role="dialog" aria-label="选择模型与推理档位"
         @keydown.esc="open = false">
      <div class="model-picker__search">
        <ElInput
          ref="searchRef"
          v-model="query"
          size="small"
          clearable
          placeholder="搜索模型"
          :prefix-icon="Search"
        />
      </div>

      <div class="model-picker__list">
        <div v-if="loading && !models.length" class="model-picker__hint">加载中…</div>
        <template v-else>
          <button
            v-if="showDefault"
            type="button"
            class="model-picker__item"
            :class="{ 'is-active': !modelValue }"
            data-test="model-picker-default"
            @click="chooseModel('')"
          >
            <span class="model-picker__item-main">
              <span class="model-picker__item-name">默认模型</span>
              <span class="model-picker__item-sub">
                {{ defaultModelInfo?.label || defaultModel || '由服务端选择' }}
              </span>
            </span>
            <Check v-if="!modelValue" class="model-picker__check" />
          </button>

          <div v-for="g in groups" :key="g.provider" class="model-picker__group">
            <div class="model-picker__group-title">{{ g.provider }}</div>
            <button
              v-for="m in g.models"
              :key="m.id"
              type="button"
              class="model-picker__item"
              :class="{ 'is-active': m.id === modelValue }"
              data-test="model-picker-model"
              @click="chooseModel(m.id)"
            >
              <span class="model-picker__item-main">
                <span class="model-picker__item-name">{{ m.label }}</span>
                <span class="model-picker__item-sub">{{ m.id }}</span>
              </span>
              <Check v-if="m.id === modelValue" class="model-picker__check" />
            </button>
          </div>

          <div v-if="!showDefault && !groups.length" class="model-picker__hint">
            没有匹配的模型
          </div>
          <div v-else-if="!models.length" class="model-picker__hint">
            暂无可用模型
          </div>
        </template>
      </div>

      <div v-if="variants.length" class="model-picker__variants">
        <div class="model-picker__variants-title">推理档位</div>
        <div class="model-picker__chips">
          <button
            type="button"
            class="model-picker__chip"
            :class="{ 'is-active': !variant }"
            data-test="model-picker-variant"
            @click="chooseVariant('')"
          >默认</button>
          <button
            v-for="v in variants"
            :key="v"
            type="button"
            class="model-picker__chip"
            :class="{ 'is-active': variant === v }"
            data-test="model-picker-variant"
            @click="chooseVariant(v)"
          >{{ v }}</button>
        </div>
      </div>
    </div>
  </ElPopover>
</template>

<style scoped>
.model-picker__trigger {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  max-width: 240px;
  padding: 3px 5px;
  border: 0;
  border-radius: 5px;
  background: transparent;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  line-height: 18px;
  cursor: pointer;
}
.model-picker__trigger:hover,
.model-picker__trigger.is-open {
  background: var(--el-fill-color-light);
  color: var(--el-text-color-primary);
}
.model-picker__trigger:disabled {
  cursor: not-allowed;
  opacity: 0.6;
}
.model-picker__name {
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.model-picker__badge {
  flex: none;
  padding: 0 5px;
  border-radius: 8px;
  background: var(--el-fill-color);
  color: var(--el-text-color-secondary);
  font-size: 10px;
}
.model-picker__variant {
  flex: none;
  padding: 0 6px;
  border-radius: 8px;
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
  font-size: 10px;
}
.model-picker__caret {
  flex: none;
  width: 10px;
  height: 10px;
  transition: transform 0.15s;
}
.model-picker__trigger.is-open .model-picker__caret {
  transform: rotate(180deg);
}
</style>

<style>
/* 弹层被 teleport 到 body，样式必须非 scoped；类名前缀保证不泄漏。 */
.model-picker__popper.el-popover {
  padding: 0;
  border-radius: 10px;
}
.model-picker__popper .model-picker {
  display: flex;
  flex-direction: column;
}
.model-picker__popper .model-picker__search {
  padding: 8px 10px 6px;
}
.model-picker__popper .model-picker__list {
  max-height: 270px;
  overflow-y: auto;
  padding: 0 6px 6px;
}
.model-picker__popper .model-picker__group-title {
  position: sticky;
  top: 0;
  z-index: 1;
  padding: 6px 8px 4px;
  background: var(--el-bg-color-overlay);
  color: var(--el-text-color-secondary);
  font-size: 10.5px;
  letter-spacing: 0.04em;
  text-transform: uppercase;
}
.model-picker__popper .model-picker__item {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  width: 100%;
  padding: 6px 8px;
  border: 0;
  border-radius: 6px;
  background: transparent;
  text-align: left;
  cursor: pointer;
}
.model-picker__popper .model-picker__item:hover {
  background: var(--el-fill-color-light);
}
.model-picker__popper .model-picker__item.is-active {
  background: var(--el-color-primary-light-9);
}
.model-picker__popper .model-picker__item-main {
  display: flex;
  flex-direction: column;
  gap: 1px;
  min-width: 0;
}
.model-picker__popper .model-picker__item-name {
  overflow: hidden;
  color: var(--el-text-color-primary);
  font-size: 12.5px;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.model-picker__popper .model-picker__item-sub {
  overflow: hidden;
  color: var(--el-text-color-secondary);
  font-size: 10.5px;
  text-overflow: ellipsis;
  white-space: nowrap;
}
.model-picker__popper .model-picker__check {
  flex: none;
  width: 14px;
  height: 14px;
  color: var(--el-color-primary);
}
.model-picker__popper .model-picker__hint {
  padding: 12px 8px;
  color: var(--el-text-color-secondary);
  font-size: 12px;
  text-align: center;
}
.model-picker__popper .model-picker__variants {
  padding: 8px 10px 10px;
  border-top: 1px solid var(--el-border-color-lighter);
}
.model-picker__popper .model-picker__variants-title {
  margin-bottom: 6px;
  color: var(--el-text-color-secondary);
  font-size: 11px;
}
.model-picker__popper .model-picker__chips {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}
.model-picker__popper .model-picker__chip {
  padding: 2px 10px;
  border: 1px solid var(--el-border-color);
  border-radius: 999px;
  background: var(--el-fill-color-blank);
  color: var(--el-text-color-regular);
  font-size: 11.5px;
  cursor: pointer;
}
.model-picker__popper .model-picker__chip:hover {
  border-color: var(--el-color-primary-light-5);
  color: var(--el-color-primary);
}
.model-picker__popper .model-picker__chip.is-active {
  border-color: var(--el-color-primary);
  background: var(--el-color-primary-light-9);
  color: var(--el-color-primary);
}
</style>

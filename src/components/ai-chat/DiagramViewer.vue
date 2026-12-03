<!--
 * 图表全屏查看器：AI 会话里的 mermaid / ```svg``` / PlantUML 图点击后放大。
 *
 * 复用 Element Plus 的 ElImageViewer（和图片附件预览同一套组件）——缩放、
 * 滚轮缩放、拖拽平移、旋转都是现成能力，不自建 canvas 查看器。
 * teleported 必须有：会话气泡/抽屉的祖先上可能有 transform，position: fixed
 * 会被困在祖先里；挂到 body 才能覆盖整个视口。
-->
<script setup lang="ts">
import { computed } from 'vue'
import { ElImageViewer } from 'element-plus'

const props = defineProps<{ modelValue: boolean; src: string }>()
const emit = defineEmits<{ 'update:modelValue': [v: boolean] }>()

const visible = computed({
  get: () => props.modelValue,
  set: (v) => emit('update:modelValue', v),
})
</script>

<template>
  <ElImageViewer
    v-if="visible && src"
    :url-list="[src]"
    :z-index="3000"
    :infinite="false"
    teleported
    hide-on-click-modal
    @close="visible = false"
  />
</template>

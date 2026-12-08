<template>
  <span
    ref="wrapRef"
    class="session-title"
    :aria-label="text"
    @mouseenter="onEnter"
    @mouseleave="onLeave"
  >
    <span ref="textRef" class="session-title__text">{{ text }}</span>
  </span>
</template>

<script setup lang="ts">
/**
 * 会话标题（ZCode 式悬停滚动）。
 *
 * 平时单行省略；悬停时若文本宽度超出容器，用 Web Animations API 做
 * 「来回滚动」展示完整标题（即首条用户输入），移出即复位。
 * 文本未溢出（或运行环境不支持 animate，如 jsdom）时不产生任何动画。
 */
import { onBeforeUnmount, ref, watch } from 'vue'

const props = withDefaults(defineProps<{ text?: string }>(), { text: '' })

const wrapRef = ref<HTMLElement | null>(null)
const textRef = ref<HTMLElement | null>(null)
let animation: Animation | null = null

function stop() {
  if (animation) {
    animation.cancel()
    animation = null
  }
  if (textRef.value) textRef.value.style.transform = ''
  wrapRef.value?.classList.remove('is-scrolling')
}

function onLeave() {
  stop()
}

function onEnter() {
  const wrap = wrapRef.value
  const inner = textRef.value
  if (!wrap || !inner) return
  // 先展开内层到全文宽度，再量「全文 - 可视宽」的滚动距离
  wrap.classList.add('is-scrolling')
  const distance = Math.max(0, inner.scrollWidth - wrap.clientWidth)
  if (distance <= 2 || typeof inner.animate !== 'function') {
    wrap.classList.remove('is-scrolling')
    return
  }
  animation?.cancel()
  // 速度约 28px/秒，限制在 2.4~12 秒，避免超长标题滚太久
  const duration = Math.min(12000, Math.max(2400, distance * 28))
  animation = inner.animate(
    [{ transform: 'translateX(0)' }, { transform: `translateX(-${distance}px)` }],
    {
      duration,
      iterations: Infinity,
      direction: 'alternate',
      easing: 'linear',
      delay: 240,
    },
  )
}

watch(() => props.text, () => { stop() })
onBeforeUnmount(stop)
</script>

<style scoped>
.session-title {
  display: block;
  flex: 1;
  min-width: 0;
  overflow: hidden;
  white-space: nowrap;
}

.session-title__text {
  display: inline-block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  vertical-align: bottom;
}

/* 悬停滚动时解除宽度钳制，让内层按全文宽度布局 */
.session-title.is-scrolling .session-title__text {
  max-width: none;
  overflow: visible;
  text-overflow: clip;
}
</style>

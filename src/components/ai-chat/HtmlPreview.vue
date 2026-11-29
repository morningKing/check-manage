<template>
  <div class="html-preview" data-test="html-preview">
    <div class="html-preview__bar">
      <span class="html-preview__tag">HTML 预览</span>
      <span class="html-preview__modes">
        <button class="html-preview__mode" :class="{ 'is-active': mode === 'run' }"
                type="button" data-test="html-mode-run" @click="mode = 'run'">运行</button>
        <button class="html-preview__mode" :class="{ 'is-active': mode === 'source' }"
                type="button" data-test="html-mode-source" @click="mode = 'source'">源码</button>
      </span>
      <span class="html-preview__spacer" />
      <button v-if="mode === 'run'" class="html-preview__btn" type="button"
              :title="running ? '重新运行' : '运行'"
              data-test="html-run" @click="rerun">
        {{ running ? '↻ 重新运行' : '▶ 运行' }}
      </button>
      <button class="html-preview__btn" type="button" title="在新窗口打开"
              @click="openInNewTab">⧉ 新窗口</button>
    </div>
    <!-- 源码视图：纯 HTML 文本（等宽、保留缩进） -->
    <pre v-if="mode === 'source'" class="html-preview__source" data-test="html-source"><code>{{ code }}</code></pre>
    <!-- 运行视图：sandbox 不含 allow-same-origin——游戏 JS 与应用完全隔离，
         拿不到 cookie/localStorage/token，也不触碰父页面 DOM -->
    <template v-else>
      <iframe
        v-if="running"
        :key="runTick"
        class="html-preview__frame"
        :srcdoc="code"
        sandbox="allow-scripts allow-modals allow-pointer-lock"
        referrerpolicy="no-referrer"
      />
      <div v-else class="html-preview__idle">已停止 — 点击「▶ 运行」在沙箱中预览</div>
    </template>
  </div>
</template>

<script setup lang="ts">
/**
 * 会话内 HTML 沙箱预览：把 agent 输出的 ```html 代码块（小游戏/页面 demo）
 * 放进 sandbox iframe 里真正运行。
 *
 * 安全边界：sandbox 只给 allow-scripts/allow-modals/allow-pointer-lock，
 * 刻意不给 allow-same-origin——iframe 处于 opaque origin，游戏代码拿不到
 * 应用的 localStorage（token）/cookie，也无法触碰父页面 DOM。
 */
import { ref } from 'vue'

const props = defineProps<{ code: string }>()

const running = ref(true)   // 自动运行：agent 给出的就是成型的可运行产物
const runTick = ref(0)
/** 运行（沙箱 iframe）/ 源码（纯 HTML 文本）视图切换 */
const mode = ref<'run' | 'source'>('run')

function rerun() {
  running.value = false
  requestAnimationFrame(() => {
    running.value = true
    runTick.value++
  })
}

function openInNewTab() {
  const blob = new Blob([props.code], { type: 'text/html' })
  const url = URL.createObjectURL(blob)
  window.open(url, '_blank', 'noopener')
  setTimeout(() => URL.revokeObjectURL(url), 60_000)
}
</script>

<style scoped>
.html-preview {
  margin: 8px 0;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 8px;
  overflow: hidden;
  background: var(--el-bg-color);
}

.html-preview__bar {
  display: flex;
  align-items: center;
  gap: 8px;
  padding: 6px 10px;
  background: var(--el-fill-color-light);
  border-bottom: 1px solid var(--el-border-color-lighter);
}

.html-preview__tag {
  font-size: 12px;
  font-weight: 600;
  color: var(--el-text-color-secondary);
}

.html-preview__spacer {
  flex: 1;
}

/* 运行 / 源码 视图切换 */
.html-preview__modes {
  display: inline-flex;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  overflow: hidden;
}

.html-preview__mode {
  border: none;
  background: transparent;
  font-size: 12px;
  padding: 3px 10px;
  cursor: pointer;
  color: var(--el-text-color-secondary);
}

.html-preview__mode.is-active {
  background: var(--el-color-primary);
  color: #fff;
}

/* 源码视图：等宽深色代码面板（保留缩进与换行） */
.html-preview__source {
  margin: 0;
  max-height: 380px;
  overflow: auto;
  padding: 12px 14px;
  background: #282c34;
  color: #d4d4d4;
  font-family: Consolas, 'Courier New', monospace;
  font-size: 12px;
  line-height: 1.55;
  white-space: pre;
  tab-size: 2;
}

.html-preview__btn {
  border: none;
  background: transparent;
  color: var(--el-color-primary);
  font-size: 12px;
  cursor: pointer;
  padding: 2px 6px;
  border-radius: 4px;
}

.html-preview__btn:hover {
  background: var(--el-fill-color);
}

.html-preview__frame {
  display: block;
  width: 100%;
  height: 380px;
  border: none;
  background: #fff;
}

.html-preview__idle {
  padding: 28px;
  text-align: center;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}
</style>

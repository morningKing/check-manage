<script setup lang="ts">
/**
 * /mcps 命令结果块。
 *
 * 展示原则（2026-12-04 用户反馈「文字太多、分类很杂」后调整）：
 * - 默认只显示「服务 + 状态 + 分组 chips（带工具数）」，不铺工具清单；
 * - 点分组才展开该组工具名（紧凑 chips），点工具才显示它的完整描述；
 * - 工具描述是写给人看的 agent 指令，默认收起，避免一屏几百行；
 * - 分组按服务端返回的首现顺序（即 group_order），「其他」固定排最后。
 */
import { computed, reactive, ref } from 'vue'
import type { McpServer, McpTool } from '@/api/aiChat'

const props = defineProps<{ servers: McpServer[] }>()

interface ToolGroup {
  title: string
  tools: McpTool[]
}

/** 工具带 group_name 时按组分区（首现顺序）；缺组归「其他」，固定排最后。 */
function groupTools(tools: McpTool[]): ToolGroup[] {
  const map = new Map<string, ToolGroup>()
  for (const t of tools) {
    const title = (t.group_name || '').trim() || '其他'
    if (!map.has(title)) map.set(title, { title, tools: [] })
    map.get(title)!.tools.push(t)
  }
  return [...map.values()].sort(
    (a, b) => Number(a.title === '其他') - Number(b.title === '其他'),
  )
}

const groupsByServer = computed(() => {
  const map = new Map<string, ToolGroup[]>()
  for (const s of props.servers) map.set(s.name, groupTools(s.tools))
  return map
})

const totalTools = computed(() =>
  props.servers.reduce((sum, s) => sum + s.tools.length, 0))

// 展开的分组 key：`<server>::<group>`
const openGroups = reactive(new Set<string>())
// 当前展开描述的工具：{ key, name, description }；同时只开一个
const activeTool = ref<{ groupKey: string; name: string; description: string } | null>(null)

const groupKey = (server: string, group: string) => `${server}::${group}`

function isGroupOpen(server: string, group: string): boolean {
  return openGroups.has(groupKey(server, group))
}

function toggleGroup(server: string, group: string) {
  const key = groupKey(server, group)
  if (openGroups.has(key)) {
    openGroups.delete(key)
    if (activeTool.value?.groupKey === key) activeTool.value = null
  } else {
    openGroups.add(key)
  }
}

function isToolOpen(gKey: string, name: string): boolean {
  return activeTool.value?.groupKey === gKey && activeTool.value.name === name
}

function toggleTool(gKey: string, tool: McpTool) {
  if (isToolOpen(gKey, tool.name)) {
    activeTool.value = null
    return
  }
  activeTool.value = {
    groupKey: gKey,
    name: tool.name,
    description: tool.description || '（该工具未提供描述）',
  }
}

const STATUS_LABELS: Record<string, string> = {
  connected: '已连接',
  connecting: '连接中',
  disconnected: '未连接',
  disabled: '已禁用',
  error: '异常',
  failed: '异常',
}

function statusLabel(status: string): string {
  return STATUS_LABELS[status] || status || '未知'
}
</script>

<template>
  <div class="mcp-services">
    <template v-if="servers.length">
      <div class="mcp-services__title">
        <span>MCP 服务 ({{ servers.length }})</span>
        <span v-if="totalTools" class="mcp-services__meta">
          {{ totalTools }} 个工具 · 点分组查看
        </span>
      </div>

      <div v-for="s in servers" :key="s.name" class="mcp-server">
        <div class="mcp-server__head">
          <span class="mcp-dot" :class="{ on: s.status === 'connected' }" />
          <span class="mcp-server__name">{{ s.name }}</span>
          <span class="mcp-server__status">{{ statusLabel(s.status) }}</span>
          <span v-if="s.tools.length" class="mcp-server__count">{{ s.tools.length }} 个工具</span>
          <span
            v-else
            class="mcp-server__external"
            title="外部服务：工具随会话注入，清单不在此展示"
          >外部服务</span>
        </div>

        <template v-if="s.tools.length">
          <div class="mcp-groups">
            <button
              v-for="g in groupsByServer.get(s.name) || []"
              :key="g.title"
              type="button"
              class="mcp-group"
              :class="{ active: isGroupOpen(s.name, g.title) }"
              :aria-expanded="isGroupOpen(s.name, g.title)"
              @click="toggleGroup(s.name, g.title)"
            >
              {{ g.title }}<span class="mcp-group__count">{{ g.tools.length }}</span>
            </button>
          </div>

          <template v-for="g in groupsByServer.get(s.name) || []" :key="'body-' + g.title">
            <div v-if="isGroupOpen(s.name, g.title)" class="mcp-group__body">
              <div class="mcp-tools">
                <button
                  v-for="t in g.tools"
                  :key="t.name"
                  type="button"
                  class="mcp-tool"
                  :class="{ active: isToolOpen(groupKey(s.name, g.title), t.name) }"
                  :title="t.description || t.name"
                  :aria-expanded="isToolOpen(groupKey(s.name, g.title), t.name)"
                  @click="toggleTool(groupKey(s.name, g.title), t)"
                >
                  {{ t.name }}
                </button>
              </div>
              <div
                v-if="activeTool && activeTool.groupKey === groupKey(s.name, g.title)"
                class="mcp-tool-desc"
              >
                <div class="mcp-tool-desc__head">
                  <code>{{ activeTool.name }}</code>
                  <button
                    type="button"
                    class="mcp-tool-desc__close"
                    aria-label="收起描述"
                    @click="activeTool = null"
                  >×</button>
                </div>
                <p>{{ activeTool.description }}</p>
              </div>
            </div>
          </template>
        </template>
      </div>
    </template>

    <div v-else class="mcp-services__empty">
      未获取到 MCP 服务（OpenCode 不可用，或尚未配置任何服务）
    </div>
  </div>
</template>

<style scoped lang="scss">
.mcp-services {
  border: 1px solid var(--el-border-color);
  border-radius: 8px;
  padding: 10px 12px;
  background: var(--el-fill-color-light);
  font-size: 13px;
}

.mcp-services__title {
  display: flex;
  align-items: baseline;
  gap: 8px;
  font-weight: 600;
  margin-bottom: 8px;
}

.mcp-services__meta {
  font-weight: 400;
  font-size: 12px;
  color: var(--el-text-color-secondary);
}

.mcp-server + .mcp-server {
  margin-top: 10px;
  padding-top: 10px;
  border-top: 1px dashed var(--el-border-color-lighter);
}

.mcp-server__head {
  display: flex;
  align-items: center;
  gap: 6px;
  flex-wrap: wrap;
}

.mcp-dot {
  width: 8px;
  height: 8px;
  border-radius: 50%;
  background: var(--el-color-info);
  flex: none;
}

.mcp-dot.on { background: var(--el-color-success); }

.mcp-server__name { font-weight: 600; }

.mcp-server__status,
.mcp-server__count {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}

.mcp-server__external {
  font-size: 12px;
  color: var(--el-text-color-secondary);
  border: 1px solid var(--el-border-color);
  border-radius: 999px;
  padding: 0 6px;
  line-height: 18px;
}

.mcp-groups {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
  margin-top: 7px;
}

.mcp-group {
  display: inline-flex;
  align-items: center;
  gap: 4px;
  max-width: 100%;
  padding: 0 8px;
  height: 22px;
  font-size: 12px;
  color: var(--el-text-color-regular);
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color);
  border-radius: 999px;
  cursor: pointer;
  transition: color .15s, border-color .15s, background-color .15s;

  &:hover {
    color: var(--el-color-primary);
    border-color: var(--el-color-primary-light-5);
  }

  &.active {
    color: var(--el-color-primary);
    border-color: var(--el-color-primary-light-3);
    background: var(--el-color-primary-light-9);
  }
}

.mcp-group__count {
  font-family: var(--el-font-family-mono, monospace);
  color: var(--el-text-color-secondary);
  font-size: 11px;
}

.mcp-group__body { margin-top: 6px; }

.mcp-tools {
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
}

.mcp-tool {
  padding: 0 6px;
  height: 21px;
  font-family: var(--el-font-family-mono, monospace);
  font-size: 11.5px;
  color: var(--el-text-color-regular);
  background: var(--el-fill-color-blank);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 5px;
  cursor: pointer;
  transition: color .15s, border-color .15s;

  &:hover {
    color: var(--el-color-primary);
    border-color: var(--el-color-primary-light-5);
  }

  &.active {
    color: var(--el-color-primary);
    border-color: var(--el-color-primary-light-3);
  }
}

.mcp-tool-desc {
  margin-top: 6px;
  padding: 7px 9px;
  background: var(--el-bg-color);
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 6px;
  max-height: 132px;
  overflow: auto;
}

.mcp-tool-desc__head {
  display: flex;
  align-items: center;
  justify-content: space-between;
  gap: 8px;
  margin-bottom: 4px;
}

.mcp-tool-desc__head code {
  font-family: var(--el-font-family-mono, monospace);
  font-weight: 600;
  font-size: 12px;
}

.mcp-tool-desc__close {
  border: none;
  background: transparent;
  color: var(--el-text-color-secondary);
  font-size: 15px;
  line-height: 1;
  cursor: pointer;
  padding: 0 2px;
}

.mcp-tool-desc p {
  margin: 0;
  font-size: 12px;
  line-height: 1.6;
  color: var(--el-text-color-regular);
  white-space: pre-wrap;
  word-break: break-word;
}

.mcp-services__empty {
  color: var(--el-text-color-secondary);
  font-size: 12px;
}
</style>

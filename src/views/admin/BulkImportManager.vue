<template>
  <div class="bulk-import">
    <el-alert
      type="info"
      :closable="false"
      show-icon
      class="intro"
      title="服务端大文件导入"
    >
      <p>
        文件上传到服务端后由后台任务解析并写入，<strong>可以关闭本页或浏览器</strong>，进度不丢失；
        任务运行期间目标数据页自动进入只读（写入返回 423），避免与导入互相踩踏。
        本功能与数据页上的「导入数据」互不影响，旧导入方式仍然可用。
      </p>
    </el-alert>

    <el-card class="panel">
      <template #header>
        <div class="panel-header">
          <span>新建导入任务</span>
          <el-tag v-if="pendingJob" type="warning" size="small">
            有未完成的上传，可继续
          </el-tag>
        </div>
      </template>

      <el-form :inline="true" class="pick-form">
        <el-form-item label="项目">
          <el-tree-select
            v-model="selectedProjectId"
            :data="menuTree"
            :props="treeProps"
            node-key="id"
            check-strictly
            placeholder="选择项目"
            style="width: 240px"
            @change="onProjectChange"
          />
        </el-form-item>
        <el-form-item label="分支">
          <el-select v-model="branchId" style="width: 180px">
            <el-option v-for="b in branchOptions" :key="b.id" :label="b.name" :value="b.id" />
          </el-select>
        </el-form-item>
        <el-form-item label="数据页">
          <el-select
            v-model="selectedPageId"
            placeholder="选择要导入的数据页"
            style="width: 260px"
            :loading="pagesLoading"
            filterable
          >
            <el-option
              v-for="p in pages"
              :key="p.pageId"
              :label="`${p.name}（${p.collection} · ${p.recordCount} 条）`"
              :value="p.pageId"
            />
          </el-select>
        </el-form-item>
        <el-form-item label="选项">
          <el-checkbox v-model="options.skipValidation">跳过校验脚本</el-checkbox>
          <el-checkbox v-model="options.fireWebhooks">逐条触发 Webhook</el-checkbox>
          <el-checkbox v-model="options.lockScope" :true-value="'system'" :false-value="'collection'">
            独占模式（全系统只读）
          </el-checkbox>
        </el-form-item>
      </el-form>

      <el-upload
        class="file-picker"
        drag
        multiple
        :auto-upload="false"
        :show-file-list="false"
        accept=".xlsx,.xls,.json"
        :on-change="onFilePicked"
      >
        <el-icon class="el-icon--upload"><UploadFilled /></el-icon>
        <div class="el-upload__text">拖入文件，或<em>点击选择</em>（xlsx / xls / json，可多选）</div>
        <template #tip>
          <div class="el-upload__tip">
            单文件最大 2GB；大文件按 8MB 分片上传，中断后可续传。表头按字段名称或字段标签匹配。
          </div>
        </template>
      </el-upload>

      <div v-if="stagedFiles.length" class="staged">
        <div v-for="(f, idx) in stagedFiles" :key="`${f.name}-${idx}`" class="staged-row">
          <span class="staged-name">{{ f.name }}</span>
          <span class="staged-size">{{ formatSize(f.size) }}</span>
          <el-button link type="danger" :disabled="uploading" @click="removeFile(idx)">移除</el-button>
        </div>
      </div>

      <div class="actions">
        <el-button
          type="primary"
          :loading="uploading"
          :disabled="!canStart"
          @click="handleStart"
        >
          {{ pendingJob ? '继续上传并开始' : '开始导入' }}
        </el-button>
        <el-button v-if="pendingJob" :disabled="uploading" @click="abandonPending">
          放弃未完成的上传
        </el-button>
        <span v-if="uploading" class="upload-progress">
          上传中 {{ uploadedChunks }} / {{ totalChunks }} 片
        </span>
      </div>
      <el-progress
        v-if="uploading && totalChunks > 0"
        :percentage="Math.round((uploadedChunks / totalChunks) * 100)"
        :stroke-width="8"
      />
    </el-card>

    <el-card class="panel">
      <template #header>
        <div class="panel-header">
          <span>多页依赖导入</span>
          <el-tag v-if="pendingGroup" type="warning" size="small">有未完成的上传，可继续</el-tag>
        </div>
      </template>

      <el-alert type="info" :closable="false" class="multi-hint">
        一次选多个文件并为每个文件指定目标数据页。服务端会按
        <strong>reference / quoteSelect</strong> 的跨页依赖自动排序（被引用的页先导入），
        再逐页执行导入；组内同一数据页的多个文件会合并成一个子任务。勾选「独占模式」时整个组执行期间全系统数据写入只读。
      </el-alert>

      <el-upload
        class="file-picker"
        drag
        multiple
        :auto-upload="false"
        :show-file-list="false"
        accept=".xlsx,.xls,.json"
        :on-change="onGroupFilePicked"
      >
        <el-icon class="el-icon--upload"><UploadFilled /></el-icon>
        <div class="el-upload__text">拖入多个文件，或<em>点击选择</em>（按文件名自动匹配数据页）</div>
      </el-upload>

      <el-table v-if="groupFiles.length" :data="groupFiles" border size="small">
        <el-table-column label="文件" min-width="240">
          <template #default="{ row }">{{ row.file.name }}</template>
        </el-table-column>
        <el-table-column label="大小" width="100">
          <template #default="{ row }">{{ formatSize(row.file.size) }}</template>
        </el-table-column>
        <el-table-column label="目标数据页" min-width="260">
          <template #default="{ row, $index }">
            <el-select
              v-model="row.pageId"
              placeholder="请选择数据页"
              size="small"
              filterable
              style="width: 100%"
              :disabled="groupUploading"
              @change="(v: string) => setGroupFilePage($index, v)"
            >
              <el-option
                v-for="p in pages"
                :key="p.pageId"
                :label="`${p.name}（${p.collection}）`"
                :value="p.pageId"
              />
            </el-select>
          </template>
        </el-table-column>
        <el-table-column label="操作" width="80">
          <template #default="{ $index }">
            <el-button link type="danger" :disabled="groupUploading" @click="removeGroupFile($index)">
              移除
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <div class="actions">
        <el-button
          type="primary"
          :loading="groupUploading"
          :disabled="!groupFiles.length && !pendingGroup"
          @click="handleStartGroup"
        >
          {{ pendingGroup ? '继续上传并开始' : '开始多页导入' }}
        </el-button>
        <el-button v-if="pendingGroup" :disabled="groupUploading" @click="abandonPendingGroup">
          放弃未完成的上传
        </el-button>
        <span v-if="groupUploading" class="upload-progress">
          上传中 {{ groupUploadedChunks }} / {{ groupTotalChunks }} 片
        </span>
      </div>
      <el-progress
        v-if="groupUploading && groupTotalChunks > 0"
        :percentage="Math.round((groupUploadedChunks / groupTotalChunks) * 100)"
        :stroke-width="8"
      />
    </el-card>

    <el-card class="panel">
      <template #header>
        <div class="panel-header">
          <span>导入任务</span>
          <el-button size="small" :icon="Refresh" @click="refreshJobs">刷新</el-button>
        </div>
      </template>

      <el-table
        v-loading="jobsLoading"
        :data="jobs"
        row-key="id"
        border
        @expand-change="onExpand"
      >
        <el-table-column type="expand">
          <template #default="{ row }">
            <div class="file-detail">
              <el-table :data="detailCache[row.id]?.files || []" size="small" border>
                <el-table-column prop="fileName" label="文件" min-width="240" />
                <el-table-column label="上传" width="100">
                  <template #default="{ row: f }">
                    {{ f.receivedChunks }} / {{ f.chunksTotal }}
                  </template>
                </el-table-column>
                <el-table-column label="状态" width="110">
                  <template #default="{ row: f }">{{ fileStatusLabel(f.status) }}</template>
                </el-table-column>
                <el-table-column prop="totalRows" label="行数" width="90" align="right" />
                <el-table-column prop="createdCount" label="新增" width="90" align="right" />
                <el-table-column prop="updatedCount" label="更新" width="90" align="right" />
                <el-table-column prop="failedCount" label="失败" width="90" align="right" />
                <el-table-column prop="error" label="错误" min-width="200">
                  <template #default="{ row: f }">{{ f.error || '—' }}</template>
                </el-table-column>
              </el-table>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ formatTime(row.createdAt) }}</template>
        </el-table-column>
        <el-table-column label="数据页" min-width="180">
          <template #default="{ row }">
            <div class="cell-title">{{ row.collection }}</div>
            <div class="cell-sub">{{ row.branchId === 'main' ? '主分支' : row.branchId }}</div>
          </template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">
            <el-tag :type="statusTagType(row.status)" size="small">{{ statusLabel(row.status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="进度" min-width="220">
          <template #default="{ row }">
            <el-progress
              :percentage="progressPercent(row)"
              :status="progressStatus(row)"
              :stroke-width="8"
            />
            <div class="cell-sub">{{ progressText(row) }}</div>
          </template>
        </el-table-column>
        <el-table-column label="新增 / 更新 / 失败" width="150" align="center">
          <template #default="{ row }">
            {{ row.createdCount }} / {{ row.updatedCount }} / {{ row.failedCount }}
          </template>
        </el-table-column>
        <el-table-column prop="createdBy" label="操作人" width="100" />
        <el-table-column label="操作" width="230" fixed="right">
          <template #default="{ row }">
            <el-button
              v-if="isActive(row.status)"
              link
              type="danger"
              @click="handleCancel(row)"
            >取消</el-button>
            <el-button
              v-if="row.failedCount > 0"
              link
              type="primary"
              @click="openFailures(row)"
            >失败明细</el-button>
            <el-button
              v-if="isTerminal(row.status) && (row.failedCount > 0 || row.status === 'cancelled')"
              link
              type="warning"
              @click="handleRetry(row)"
            >重试</el-button>
            <el-button
              v-if="isTerminal(row.status)"
              link
              type="danger"
              @click="handleDelete(row)"
            >删除</el-button>
          </template>
        </el-table-column>
      </el-table>

      <el-pagination
        v-if="jobsTotal > pageSize"
        class="pager"
        layout="total, prev, pager, next"
        :total="jobsTotal"
        :page-size="pageSize"
        :current-page="page"
        @current-change="(p: number) => { page = p; refreshJobs() }"
      />
    </el-card>

    <el-card class="panel">
      <template #header>
        <div class="panel-header">
          <span>多页导入任务</span>
          <el-button size="small" :icon="Refresh" @click="refreshGroups">刷新</el-button>
        </div>
      </template>

      <el-table
        v-loading="groupsLoading"
        :data="groups"
        row-key="id"
        border
        @expand-change="onGroupExpand"
      >
        <el-table-column type="expand">
          <template #default="{ row }">
            <div class="file-detail">
              <el-table :data="groupDetailCache[row.id]?.jobs || []" size="small" border>
                <el-table-column label="数据页" min-width="180">
                  <template #default="{ row: j }">
                    <div class="cell-title">{{ j.collection }}</div>
                    <div class="cell-sub">{{ j.branchId === 'main' ? '主分支' : j.branchId }}</div>
                  </template>
                </el-table-column>
                <el-table-column label="状态" width="110">
                  <template #default="{ row: j }">
                    <el-tag :type="statusTagType(j.status)" size="small">{{ statusLabel(j.status) }}</el-tag>
                  </template>
                </el-table-column>
                <el-table-column label="进度" min-width="200">
                  <template #default="{ row: j }">
                    <el-progress :percentage="progressPercent(j)" :status="progressStatus(j)" :stroke-width="8" />
                    <div class="cell-sub">{{ progressText(j) }}</div>
                  </template>
                </el-table-column>
                <el-table-column label="新增 / 更新 / 失败" width="150" align="center">
                  <template #default="{ row: j }">
                    {{ j.createdCount }} / {{ j.updatedCount }} / {{ j.failedCount }}
                  </template>
                </el-table-column>
                <el-table-column label="文件" min-width="200">
                  <template #default="{ row: j }">
                    {{ (j.files || []).map((f: ImportJobFile) => f.fileName).join('、') || '—' }}
                  </template>
                </el-table-column>
                <el-table-column label="操作" width="110" fixed="right">
                  <template #default="{ row: j }">
                    <el-button
                      v-if="j.failedCount > 0"
                      link
                      type="primary"
                      @click="openFailures(j)"
                    >失败明细</el-button>
                  </template>
                </el-table-column>
              </el-table>
            </div>
          </template>
        </el-table-column>
        <el-table-column label="创建时间" width="170">
          <template #default="{ row }">{{ formatTime(row.createdAt) }}</template>
        </el-table-column>
        <el-table-column label="状态" width="110">
          <template #default="{ row }">
            <el-tag :type="groupTagType(row.status)" size="small">{{ groupStatusLabel(row.status) }}</el-tag>
          </template>
        </el-table-column>
        <el-table-column label="页数" width="110" align="center">
          <template #default="{ row }">{{ row.doneJobs }} / {{ row.totalJobs }}</template>
        </el-table-column>
        <el-table-column label="进度" min-width="200">
          <template #default="{ row }">
            <el-progress
              :percentage="row.totalJobs ? Math.round((row.doneJobs / row.totalJobs) * 100) : 0"
              :status="groupProgressStatus(row.status)"
              :stroke-width="8"
            />
          </template>
        </el-table-column>
        <el-table-column prop="createdBy" label="操作人" width="100" />
        <el-table-column label="操作" width="210" fixed="right">
          <template #default="{ row }">
            <el-button v-if="isGroupActive(row.status)" link type="danger" @click="handleCancelGroup(row)">
              取消
            </el-button>
            <el-button
              v-if="isGroupTerminal(row.status) && row.status !== 'completed'"
              link
              type="warning"
              @click="handleRetryGroup(row)"
            >重试</el-button>
            <el-button v-if="isGroupTerminal(row.status)" link type="danger" @click="handleDeleteGroup(row)">
              删除
            </el-button>
          </template>
        </el-table-column>
      </el-table>

      <el-pagination
        v-if="groupsTotal > pageSize"
        class="pager"
        layout="total, prev, pager, next"
        :total="groupsTotal"
        :page-size="pageSize"
        :current-page="groupPage"
        @current-change="(p: number) => { groupPage = p; refreshGroups() }"
      />
    </el-card>

    <el-dialog v-model="failureVisible" title="失败明细" width="920">
      <p class="failure-summary">
        任务 {{ failureJob?.id }} 共 {{ failuresTotal }} 条失败记录（最多展示 500 条/页）
      </p>
      <el-table :data="failures" border size="small" max-height="420">
        <el-table-column prop="seq" label="序号" width="80" />
        <el-table-column prop="recordId" label="记录 ID" width="220" />
        <el-table-column prop="reason" label="失败原因" min-width="240" />
        <el-table-column label="原始数据" min-width="320">
          <template #default="{ row }">
            <code class="payload">{{ JSON.stringify(row.payload) }}</code>
          </template>
        </el-table-column>
      </el-table>
      <el-pagination
        class="pager"
        layout="total, prev, pager, next"
        :total="failuresTotal"
        :page-size="failurePageSize"
        :current-page="failurePage"
        @current-change="loadFailures"
      />
      <template #footer>
        <a
          v-if="failureJob"
          :href="exportUrl(failureJob.id)"
          class="export-link"
          download
        >导出 CSV</a>
        <el-button @click="failureVisible = false">关闭</el-button>
      </template>
    </el-dialog>
  </div>
</template>

<script setup lang="ts">
/**
 * 设置中心 → 大文件导入（admin.bulk_import）。
 *
 * 与数据页的「导入数据」完全独立：本页只对接 /importJobs/*，不上传记录数组、
 * 不调用 /<collection>/batch-create。核心体验是「传完就可以走」——服务端任务
 * 负责解析、依赖解析与写入，页面只轮询状态。
 */
import { computed, onBeforeUnmount, onMounted, reactive, ref } from 'vue'
import { useRoute } from 'vue-router'
import { ElMessage, ElMessageBox, type UploadFile } from 'element-plus'
import { Refresh, UploadFilled } from '@element-plus/icons-vue'
import { getAvailableExportMenus, previewMenuExport } from '@/api/menu'
import { useProjectBranches } from '@/composables/useProjectBranches'
import {
  IMPORT_CHUNK_SIZE,
  cancelImportGroup,
  cancelImportJob,
  createImportGroup,
  createImportJob,
  deleteImportGroup,
  deleteImportJob,
  getImportGroup,
  getImportJob,
  importFailuresExportUrl,
  listImportFailures,
  listImportGroups,
  listImportJobs,
  retryImportGroup,
  retryImportJob,
  startImportGroup,
  startImportJob,
  uploadImportChunk,
} from '@/api/bulkImport'
import {
  isImportGroupActive,
  isImportJobActive,
  type ImportFailureRow,
  type ImportGroup,
  type ImportGroupDetail,
  type ImportGroupStatus,
  type ImportJob,
  type ImportJobDetail,
  type ImportJobFile,
  type ImportJobStatus,
} from '@/types/bulkImport'
import type { MenuItem } from '@/types'

interface PageOption {
  pageId: string
  collection: string
  name: string
  recordCount: number
}

interface PendingFileMeta {
  name: string
  bytes: number
  chunks: number
  fileId: string
  /** 续传起点：服务端已收到的分片数（顺序上传，0..n-1 视为已到） */
  start?: number
}

interface PendingUpload {
  jobId: string
  files: PendingFileMeta[]
}

interface GroupFileRow {
  file: File
  pageId: string
}

interface PendingGroupFileMeta extends PendingFileMeta {
  jobId: string
}

interface PendingGroupUpload {
  groupId: string
  rows: PendingGroupFileMeta[]
}

const route = useRoute()
const treeProps = { children: 'children', label: 'name' }
const menuTree = ref<MenuItem[]>([])
const selectedProjectId = ref('')
const branchId = ref('main')
const { branchOptions, loadBranches } = useProjectBranches()

const pages = ref<PageOption[]>([])
const pagesLoading = ref(false)
const selectedPageId = ref('')
const options = reactive({
  skipValidation: false,
  fireWebhooks: false,
  lockScope: 'collection' as 'collection' | 'system',
})

const stagedFiles = ref<File[]>([])
const uploading = ref(false)
const uploadedChunks = ref(0)
const totalChunks = ref(0)
const pendingJob = ref<PendingUpload | null>(null)

// ---- 多页导入（M2） ----
const groupFiles = ref<GroupFileRow[]>([])
const groupUploading = ref(false)
const groupUploadedChunks = ref(0)
const groupTotalChunks = ref(0)
const pendingGroup = ref<PendingGroupUpload | null>(null)
const groups = ref<ImportGroup[]>([])
const groupsTotal = ref(0)
const groupsLoading = ref(false)
const groupPage = ref(1)
const groupDetailCache = reactive<Record<string, ImportGroupDetail>>({})

const jobs = ref<ImportJob[]>([])
const jobsTotal = ref(0)
const jobsLoading = ref(false)
const page = ref(1)
const pageSize = 20
const detailCache = reactive<Record<string, ImportJobDetail>>({})

const failureVisible = ref(false)
const failureJob = ref<ImportJob | null>(null)
const failures = ref<ImportFailureRow[]>([])
const failuresTotal = ref(0)
const failurePage = ref(1)
const failurePageSize = 50

let pollTimer: ReturnType<typeof setTimeout> | null = null

const selectedPage = computed(() => pages.value.find(p => p.pageId === selectedPageId.value) || null)
const canStart = computed(() =>
  stagedFiles.value.length > 0 || !!pendingJob.value,
)

function findProjectOfPage(nodes: MenuItem[], targetPageId: string): string | null {
  for (const node of nodes) {
    if (node.pageId === targetPageId) return node.parentId || null
    if (node.children?.length) {
      const hit = findProjectOfPage(node.children, targetPageId)
      if (hit) return hit
    }
  }
  return null
}

onMounted(async () => {
  await loadMenus()
  // 数据页入口跳转过来时带 ?pageId=：自动选中所属项目与数据页
  const queryPageId = typeof route.query.pageId === 'string' ? route.query.pageId : ''
  if (queryPageId && !selectedPageId.value) {
    const projectId = findProjectOfPage(menuTree.value, queryPageId)
    if (projectId) {
      selectedProjectId.value = projectId
      await onProjectChange()
      if (pages.value.some(p => p.pageId === queryPageId)) {
        selectedPageId.value = queryPageId
      }
    }
  }
  await Promise.all([refreshJobs(), refreshGroups()])
})

onBeforeUnmount(() => {
  if (pollTimer) clearTimeout(pollTimer)
})

async function loadMenus(): Promise<void> {
  try {
    menuTree.value = await getAvailableExportMenus()
  } catch {
    menuTree.value = []
  }
}

async function onProjectChange(): Promise<void> {
  branchId.value = 'main'
  selectedPageId.value = ''
  await loadBranches(selectedProjectId.value)
  await loadPages()
}

async function loadPages(): Promise<void> {
  if (!selectedProjectId.value) {
    pages.value = []
    return
  }
  pagesLoading.value = true
  try {
    const preview = await previewMenuExport([selectedProjectId.value])
    const flat = preview.menus.flatMap(m => m.pages)
    pages.value = flat.map(p => ({
      pageId: `page-${p.collection}`,
      collection: p.collection,
      name: p.pageName,
      recordCount: p.recordCount,
    }))
  } catch {
    pages.value = []
  } finally {
    pagesLoading.value = false
  }
}

function onFilePicked(uploadFile: UploadFile): void {
  const raw = uploadFile.raw
  if (!raw) return
  const name = raw.name.toLowerCase()
  if (!/\.(xlsx|xls|json)$/.test(name)) {
    ElMessage.warning(`不支持的文件格式：${raw.name}`)
    return
  }
  if (raw.size > 2 * 1024 * 1024 * 1024) {
    ElMessage.warning(`文件超过 2GB：${raw.name}`)
    return
  }
  if (stagedFiles.value.length >= 20) {
    ElMessage.warning('一次最多 20 个文件')
    return
  }
  stagedFiles.value.push(raw)
}

function removeFile(index: number): void {
  stagedFiles.value.splice(index, 1)
}

async function handleStart(): Promise<void> {
  if (uploading.value) return
  if (!selectedPage.value && !pendingJob.value) {
    ElMessage.warning('请先选择数据页')
    return
  }

  uploading.value = true
  try {
    let pending = pendingJob.value
    if (!pending) {
      if (!stagedFiles.value.length) {
        ElMessage.warning('请先选择文件')
        return
      }
      const meta = stagedFiles.value.map(f => ({
        name: f.name,
        bytes: f.size,
        chunks: Math.max(1, Math.ceil(f.size / IMPORT_CHUNK_SIZE)),
      }))
      const { job, files: serverFiles } = await createImportJob({
        pageId: selectedPageId.value,
        branchId: branchId.value,
        files: meta,
        options: { ...options },
      })
      pending = {
        jobId: job.id,
        files: meta.map((m, i) => ({ ...m, fileId: serverFiles[i].id, start: 0 })),
      }
      pendingJob.value = pending
      uploadedChunks.value = 0
      totalChunks.value = meta.reduce((sum, m) => sum + m.chunks, 0)
    } else {
      // 续传：以服务端已收分片数为起点（分片顺序上传，不会有空洞）
      const detail = await getImportJob(pending.jobId)
      const received = new Map(detail.files.map(f => [f.id, f.receivedChunks]))
      pending.files = pending.files.map(f => ({
        ...f, start: received.get(f.fileId) || 0,
      }))
      uploadedChunks.value = pending.files.reduce((sum, f) => sum + (f.start || 0), 0)
      totalChunks.value = pending.files.reduce((sum, f) => sum + f.chunks, 0)
    }

    for (let i = 0; i < pending.files.length; i++) {
      const meta = pending.files[i]
      const file = stagedFiles.value[i]
      if (!file) {
        throw new Error(`本地文件「${meta.name}」已不在待上传列表，请重新选择`)
      }
      for (let c = meta.start || 0; c < meta.chunks; c++) {
        const blob = file.slice(c * IMPORT_CHUNK_SIZE, Math.min((c + 1) * IMPORT_CHUNK_SIZE, file.size))
        await uploadImportChunk(pending.jobId, meta.fileId, c, blob)
        uploadedChunks.value += 1
      }
    }

    await startImportJob(pending.jobId)
    pendingJob.value = null
    stagedFiles.value = []
    uploadedChunks.value = 0
    totalChunks.value = 0
    ElMessage.success('已提交到服务端，可关闭页面')
    await refreshJobs()
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    ElMessage.error(`上传未完成：${message}`)
    // 保留 pendingJob，用户可以点「继续上传并开始」从断点续传
    if (pendingJob.value) await refreshJobs()
  } finally {
    uploading.value = false
  }
}

async function abandonPending(): Promise<void> {
  const pending = pendingJob.value
  if (!pending) return
  try {
    await cancelImportJob(pending.jobId)
    await deleteImportJob(pending.jobId)
  } catch {
    // 任务可能已被清理；清理本地状态即可
  }
  pendingJob.value = null
  stagedFiles.value = []
  uploadedChunks.value = 0
  totalChunks.value = 0
  await refreshJobs()
}

async function refreshJobs(): Promise<void> {
  jobsLoading.value = true
  try {
    const res = await listImportJobs({ page: page.value, pageSize })
    jobs.value = res.jobs
    jobsTotal.value = res.total
  } catch {
    // 轮询失败不打扰用户（全局拦截器已提示过）
  } finally {
    jobsLoading.value = false
    schedulePoll()
  }
}

function schedulePoll(): void {
  if (pollTimer) clearTimeout(pollTimer)
  const active = jobs.value.some(j => isImportJobActive(j.status))
    || groups.value.some(g => isImportGroupActive(g.status))
  pollTimer = setTimeout(async () => {
    if (active) {
      await Promise.all([refreshJobs(), refreshGroups()])
    } else {
      schedulePoll()
    }
  }, active ? 3000 : 15000)
}

async function onExpand(row: ImportJob): Promise<void> {
  if (detailCache[row.id]) return
  try {
    detailCache[row.id] = await getImportJob(row.id)
  } catch {
    // 展开失败保留空表
  }
}

async function handleCancel(row: ImportJob): Promise<void> {
  try {
    await ElMessageBox.confirm(
      '取消后已写入的批次会保留，未处理的行可在任务结束后重试。继续？',
      '取消导入任务',
      { type: 'warning' },
    )
  } catch {
    return
  }
  await cancelImportJob(row.id)
  ElMessage.success('已发送取消请求')
  await refreshJobs()
}

async function handleRetry(row: ImportJob): Promise<void> {
  try {
    await ElMessageBox.confirm(
      '将把失败行重置为待导入并重新排队（已成功的行不会重复处理）。继续？',
      '重试失败行',
      { type: 'warning' },
    )
  } catch {
    return
  }
  await retryImportJob(row.id)
  ElMessage.success('任务已重新排队')
  delete detailCache[row.id]
  await refreshJobs()
}

async function handleDelete(row: ImportJob): Promise<void> {
  try {
    await ElMessageBox.confirm('删除任务会同时清理服务端暂存文件，历史汇总仍保留。继续？',
      '删除任务', { type: 'warning' })
  } catch {
    return
  }
  await deleteImportJob(row.id)
  delete detailCache[row.id]
  ElMessage.success('已删除')
  await refreshJobs()
}

async function openFailures(row: ImportJob): Promise<void> {
  failureJob.value = row
  failurePage.value = 1
  failureVisible.value = true
  await loadFailures(1)
}

async function loadFailures(p: number): Promise<void> {
  if (!failureJob.value) return
  failurePage.value = p
  const res = await listImportFailures(
    failureJob.value.id, (p - 1) * failurePageSize, failurePageSize,
  )
  failures.value = res.failures
  failuresTotal.value = res.total
}

function exportUrl(jobId: string): string {
  return importFailuresExportUrl(jobId)
}

// ---------------------------------------------------------------------------
// 多页导入（M2）
// ---------------------------------------------------------------------------

function guessPageId(fileName: string): string {
  const base = fileName.replace(/\.[^.]+$/, '').toLowerCase()
  const exact = pages.value.find(
    p => p.collection.toLowerCase() === base || p.name.toLowerCase() === base,
  )
  if (exact) return exact.pageId
  const partial = pages.value.find(
    p => base.includes(p.collection.toLowerCase()) || base.includes(p.name.toLowerCase()),
  )
  return partial?.pageId || ''
}

function onGroupFilePicked(uploadFile: UploadFile): void {
  const raw = uploadFile.raw
  if (!raw) return
  if (!/\.(xlsx|xls|json)$/i.test(raw.name)) {
    ElMessage.warning(`不支持的文件格式：${raw.name}`)
    return
  }
  if (raw.size > 2 * 1024 * 1024 * 1024) {
    ElMessage.warning(`文件超过 2GB：${raw.name}`)
    return
  }
  if (groupFiles.value.length >= 20) {
    ElMessage.warning('一次最多 20 个文件')
    return
  }
  groupFiles.value.push({ file: raw, pageId: guessPageId(raw.name) })
}

function setGroupFilePage(index: number, pageId: string): void {
  const row = groupFiles.value[index]
  if (row) row.pageId = pageId
}

function removeGroupFile(index: number): void {
  if (groupUploading.value) return
  groupFiles.value.splice(index, 1)
}

function chunksOf(size: number): number {
  return Math.max(1, Math.ceil(size / IMPORT_CHUNK_SIZE))
}

async function handleStartGroup(): Promise<void> {
  if (groupUploading.value) return
  if (!pendingGroup.value && !groupFiles.value.length) {
    ElMessage.warning('请先选择文件')
    return
  }
  if (!pendingGroup.value && groupFiles.value.some(r => !r.pageId)) {
    ElMessage.warning('请为每个文件选择目标数据页')
    return
  }

  groupUploading.value = true
  try {
    let pending = pendingGroup.value
    if (!pending) {
      const meta = groupFiles.value.map(r => ({
        name: r.file.name,
        bytes: r.file.size,
        chunks: chunksOf(r.file.size),
        pageId: r.pageId,
      }))
      const resp = await createImportGroup({
        branchId: branchId.value,
        files: meta,
        options: { ...options },
      })
      const jobByPage = new Map(resp.jobs.map(c => [c.job.pageId, c.job.id]))
      const queues = new Map(resp.jobs.map(c => [
        c.job.pageId, c.files.map(f => ({ id: f.id as string })),
      ]))
      const rows: PendingGroupFileMeta[] = groupFiles.value.map((r) => {
        const f = queues.get(r.pageId)?.shift()
        if (!f) throw new Error(`服务端未返回文件「${r.file.name}」的上传句柄`)
        return {
          name: r.file.name,
          bytes: r.file.size,
          chunks: chunksOf(r.file.size),
          fileId: f.id,
          jobId: jobByPage.get(r.pageId)!,
          start: 0,
        }
      })
      pending = { groupId: resp.group.id, rows }
      pendingGroup.value = pending
      groupUploadedChunks.value = 0
      groupTotalChunks.value = rows.reduce((sum, r) => sum + r.chunks, 0)
    } else {
      const detail = await getImportGroup(pending.groupId)
      const received = new Map<string, number>()
      for (const job of detail.jobs) {
        for (const f of job.files) received.set(f.id, f.receivedChunks)
      }
      pending.rows = pending.rows.map(r => ({
        ...r, start: received.get(r.fileId) || 0,
      }))
      groupUploadedChunks.value = pending.rows.reduce((sum, r) => sum + (r.start || 0), 0)
      groupTotalChunks.value = pending.rows.reduce((sum, r) => sum + r.chunks, 0)
    }

    for (let i = 0; i < pending.rows.length; i++) {
      const meta = pending.rows[i]
      const file = groupFiles.value[i]?.file
      if (!file) {
        throw new Error(`本地文件「${meta.name}」已不在待上传列表，请重新选择`)
      }
      for (let c = meta.start || 0; c < meta.chunks; c++) {
        const blob = file.slice(c * IMPORT_CHUNK_SIZE,
          Math.min((c + 1) * IMPORT_CHUNK_SIZE, file.size))
        await uploadImportChunk(meta.jobId, meta.fileId, c, blob)
        groupUploadedChunks.value += 1
      }
    }

    await startImportGroup(pending.groupId)
    pendingGroup.value = null
    groupFiles.value = []
    groupUploadedChunks.value = 0
    groupTotalChunks.value = 0
    ElMessage.success('多页导入已提交，服务端将按依赖顺序执行')
    await refreshGroups()
  } catch (error) {
    const message = error instanceof Error ? error.message : String(error)
    ElMessage.error(`上传未完成：${message}`)
    if (pendingGroup.value) await refreshGroups()
  } finally {
    groupUploading.value = false
  }
}

async function abandonPendingGroup(): Promise<void> {
  const pending = pendingGroup.value
  if (!pending) return
  try {
    await cancelImportGroup(pending.groupId)
    await deleteImportGroup(pending.groupId)
  } catch {
    // 组可能已被清理；清本地状态即可
  }
  pendingGroup.value = null
  groupFiles.value = []
  groupUploadedChunks.value = 0
  groupTotalChunks.value = 0
  await refreshGroups()
}

async function refreshGroups(): Promise<void> {
  groupsLoading.value = true
  try {
    const res = await listImportGroups({ page: groupPage.value, pageSize })
    groups.value = res.groups
    groupsTotal.value = res.total
  } catch {
    // 轮询失败不打扰用户
  } finally {
    groupsLoading.value = false
    schedulePoll()
  }
}

async function onGroupExpand(row: ImportGroup): Promise<void> {
  if (groupDetailCache[row.id]) return
  try {
    groupDetailCache[row.id] = await getImportGroup(row.id)
  } catch {
    // 展开失败保留空表
  }
}

async function handleCancelGroup(row: ImportGroup): Promise<void> {
  try {
    await ElMessageBox.confirm(
      '取消后当前正在导入的子任务会在批次边界停止，已写入的数据保留；未开始的子任务直接取消。继续？',
      '取消多页导入',
      { type: 'warning' },
    )
  } catch {
    return
  }
  await cancelImportGroup(row.id)
  ElMessage.success('已发送取消请求')
  delete groupDetailCache[row.id]
  await refreshGroups()
}

async function handleRetryGroup(row: ImportGroup): Promise<void> {
  try {
    await ElMessageBox.confirm(
      '将把未完成的子任务（失败/取消）重置并重新按依赖顺序执行，已完成的子任务不会重跑。继续？',
      '重试多页导入',
      { type: 'warning' },
    )
  } catch {
    return
  }
  const res = await retryImportGroup(row.id)
  ElMessage.success(`已重新排队（重置 ${res.resetJobs} 个子任务）`)
  delete groupDetailCache[row.id]
  await refreshGroups()
}

async function handleDeleteGroup(row: ImportGroup): Promise<void> {
  try {
    await ElMessageBox.confirm(
      '删除任务组会同时清理其子任务与服务端暂存文件，已写入的业务数据和导入历史保留。继续？',
      '删除多页导入',
      { type: 'warning' },
    )
  } catch {
    return
  }
  await deleteImportGroup(row.id)
  delete groupDetailCache[row.id]
  ElMessage.success('已删除')
  await refreshGroups()
}

// ---------------------------------------------------------------------------
// 展示辅助
// ---------------------------------------------------------------------------

function isActive(status: ImportJobStatus): boolean {
  return isImportJobActive(status)
}

function isTerminal(status: ImportJobStatus): boolean {
  return ['completed', 'partial', 'failed', 'cancelled'].includes(status)
}

function statusLabel(status: ImportJobStatus): string {
  return {
    uploading: '上传中',
    grouped: '排队中',
    pending: '排队中',
    parsing: '解析中',
    importing: '导入中',
    finalizing: '收尾中',
    completed: '完成',
    partial: '部分失败',
    failed: '失败',
    cancelled: '已取消',
  }[status] || status
}

function statusTagType(status: ImportJobStatus): 'success' | 'warning' | 'danger' | 'info' | 'primary' {
  if (status === 'completed') return 'success'
  if (status === 'partial') return 'warning'
  if (status === 'failed') return 'danger'
  if (status === 'uploading' || status === 'pending' || status === 'grouped') return 'info'
  if (status === 'cancelled') return 'info'
  return 'primary'
}

function groupStatusLabel(status: ImportGroupStatus): string {
  return {
    uploading: '上传中',
    pending: '排队中',
    running: '执行中',
    completed: '完成',
    partial: '部分失败',
    failed: '失败',
    cancelled: '已取消',
  }[status] || status
}

function groupTagType(status: ImportGroupStatus): 'success' | 'warning' | 'danger' | 'info' | 'primary' {
  if (status === 'completed') return 'success'
  if (status === 'partial') return 'warning'
  if (status === 'failed') return 'danger'
  if (status === 'uploading' || status === 'pending' || status === 'cancelled') return 'info'
  return 'primary'
}

function groupProgressStatus(status: ImportGroupStatus): '' | 'success' | 'warning' | 'exception' {
  if (status === 'completed') return 'success'
  if (status === 'partial') return 'warning'
  if (status === 'failed') return 'exception'
  return ''
}

function isGroupActive(status: ImportGroupStatus): boolean {
  return isImportGroupActive(status)
}

function isGroupTerminal(status: ImportGroupStatus): boolean {
  return ['completed', 'partial', 'failed', 'cancelled'].includes(status)
}

function fileStatusLabel(status: string): string {
  return {
    uploading: '上传中', ready: '待解析', parsing: '解析中', parsed: '已解析', failed: '失败',
  }[status] || status
}

function progressPercent(row: ImportJob): number {
  if (row.status === 'uploading' || row.status === 'pending' || row.status === 'grouped') return 0
  if (row.status === 'parsing') {
    // 解析阶段总数未知（边解析边入库），给一个固定基准，具体行数看文案
    return row.parsedRows > 0 ? 30 : 5
  }
  if (!row.totalRows) return row.status === 'completed' ? 100 : 0
  const done = row.importedRows + row.failedCount
  return Math.min(100, Math.round((done / row.totalRows) * 100))
}

function progressStatus(row: ImportJob): '' | 'success' | 'warning' | 'exception' {
  if (row.status === 'completed') return 'success'
  if (row.status === 'partial') return 'warning'
  if (row.status === 'failed') return 'exception'
  return ''
}

function progressText(row: ImportJob): string {
  if (row.status === 'uploading') return '等待上传完成'
  if (row.status === 'grouped') return '等待组内按依赖顺序执行'
  if (row.status === 'pending') return '已排队，等待 worker'
  if (row.status === 'parsing') return `已解析 ${row.parsedRows} 行`
  if (row.status === 'finalizing') return '收尾：重播种序列、写导入历史'
  if (!row.totalRows) return '—'
  return `${row.importedRows + row.failedCount} / ${row.totalRows} 行（新增 ${row.createdCount} · 更新 ${row.updatedCount} · 失败 ${row.failedCount}）`
}

function formatSize(bytes: number): string {
  if (bytes >= 1024 * 1024) return `${(bytes / 1024 / 1024).toFixed(1)} MB`
  if (bytes >= 1024) return `${(bytes / 1024).toFixed(1)} KB`
  return `${bytes} B`
}

function formatTime(iso: string | null): string {
  if (!iso) return '—'
  const d = new Date(iso)
  if (Number.isNaN(d.getTime())) return iso
  const pad = (n: number) => String(n).padStart(2, '0')
  return `${d.getFullYear()}-${pad(d.getMonth() + 1)}-${pad(d.getDate())} ${pad(d.getHours())}:${pad(d.getMinutes())}`
}
</script>

<style scoped lang="scss">
.bulk-import {
  display: flex;
  flex-direction: column;
  gap: 16px;
}

.intro p {
  margin: 4px 0 0;
  line-height: 1.7;
}

.panel-header {
  display: flex;
  justify-content: space-between;
  align-items: center;
}

.pick-form {
  margin-bottom: 8px;
}

.file-picker {
  margin-bottom: 12px;
}

.multi-hint {
  margin-bottom: 12px;
}

.staged {
  display: flex;
  flex-direction: column;
  gap: 4px;
  margin-bottom: 12px;
}

.staged-row {
  display: flex;
  align-items: center;
  gap: 12px;
  padding: 6px 10px;
  border: 1px solid var(--el-border-color-lighter);
  border-radius: 4px;
  font-size: 13px;
}

.staged-name {
  flex: 1;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.staged-size {
  color: var(--el-text-color-secondary);
}

.actions {
  display: flex;
  align-items: center;
  gap: 12px;
  margin-bottom: 8px;
}

.upload-progress {
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.cell-title {
  font-size: 13px;
}

.cell-sub {
  color: var(--el-text-color-secondary);
  font-size: 12px;
  margin-top: 2px;
}

.file-detail {
  padding: 8px 16px 12px;
}

.pager {
  margin-top: 12px;
  justify-content: flex-end;
}

.failure-summary {
  margin: 0 0 8px;
  color: var(--el-text-color-secondary);
  font-size: 13px;
}

.payload {
  font-size: 12px;
  word-break: break-all;
}

.export-link {
  margin-right: 12px;
  color: var(--el-color-primary);
  text-decoration: none;
}
</style>

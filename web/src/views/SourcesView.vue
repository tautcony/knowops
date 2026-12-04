<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-h2 style="margin: 0">数据源与同步面板</n-h2>
      <n-space>
        <n-button @click="refreshAll" :loading="loading">刷新</n-button>
        <n-button type="primary" secondary @click="router.push('/config?tab=sources')">配置数据源</n-button>
      </n-space>
    </n-space>

    <n-alert v-if="degradedSources.length > 0" type="warning" style="margin-bottom: 12px">
      存在降级数据源：{{ degradedSources.map((d: any) => d.source_id || d.id).join(', ') }}
    </n-alert>

    <n-data-table :columns="columns" :data="sources" :loading="loading" :row-key="(r: any) => r.id" style="margin-bottom: 20px" />

    <n-space justify="space-between" align="center" style="margin-bottom: 10px">
      <n-h3 style="margin: 0">同步任务队列</n-h3>
      <n-button size="small" @click="() => loadSyncJobs()" :loading="jobsLoading">刷新队列</n-button>
    </n-space>
    <n-data-table
      :columns="jobColumns"
      :data="syncJobs"
      :loading="jobsLoading"
      :row-key="(r: any) => r.job_id"
      size="small"
    />
    <n-space justify="end" style="margin-top: 10px">
      <n-pagination
        v-model:page="jobsPage"
        v-model:page-size="jobsPageSize"
        :item-count="jobsTotal"
        :page-sizes="[10, 20, 50]"
        size="small"
        show-size-picker
        @update:page="() => loadSyncJobs()"
        @update:page-size="onJobsPageSizeChange"
      />
    </n-space>

    <n-drawer v-model:show="drawerOpen" :width="580" placement="right">
      <n-drawer-content :title="activeJob ? `同步任务：${activeJob.source_id} (${activeJob.job_id})` : `同步结果：${activeSourceId}`">
        <div class="drawer-body">
          <div v-if="syncing && !activeJob" class="loading-box">
            <n-spin size="medium" />
            <div style="margin-top: 10px; font-size: 13px; color: #6b7280">正在执行同步与治理...</div>
          </div>

          <template v-else-if="activeJob">
            <n-space align="center" justify="space-between" style="margin-bottom: 10px">
              <n-space align="center">
                <n-tag size="small" :type="jobStatusTagType(activeJob.status)">{{ activeJob.status }}</n-tag>
                <span>阶段：<code>{{ activeJob.current_stage }}</code></span>
                <n-tag size="small" :bordered="false">{{ activeJob.full ? '全量重扫' : '增量同步' }}</n-tag>
              </n-space>
              <n-button size="tiny" @click="openSyncJob(activeJob.job_id)" :loading="jobDetailLoading">刷新日志</n-button>
            </n-space>

            <n-progress
              type="line"
              :percentage="activeJob.progress || 0"
              :status="activeJob.status === 'failed' ? 'error' : activeJob.status === 'succeeded' ? 'success' : 'default'"
              :processing="activeJob.status === 'running' || activeJob.status === 'queued'"
              style="margin-bottom: 14px"
            />

            <n-alert v-if="activeJob.error" type="error" style="margin-bottom: 12px">
              {{ activeJob.error }}
            </n-alert>
            <n-alert v-if="activeJob.warning" type="warning" style="margin-bottom: 12px">
              {{ activeJob.warning }}
            </n-alert>

            <n-h4 style="margin-top: 4px">阶段事件流</n-h4>
            <n-timeline style="margin-bottom: 16px">
              <n-timeline-item
                v-for="ev in (activeJob.events || [])"
                :key="ev.seq"
                :type="ev.stage === 'failed' ? 'error' : ev.stage === 'done' ? 'success' : 'info'"
                :title="`${ev.stage} (${ev.progress ?? 0}%)`"
                :time="ev.created_at"
              >
                <div style="font-size: 13px">{{ ev.message }}</div>
              </n-timeline-item>
            </n-timeline>

            <template v-if="activeJob.result">
              <n-descriptions bordered :column="2" size="small" style="margin-bottom: 12px">
                <n-descriptions-item label="新增/变更">{{ (activeJob.result.ingest?.ingested || []).length }}</n-descriptions-item>
                <n-descriptions-item label="已发布">{{ (activeJob.result.meta?.updated || []).length }}</n-descriptions-item>
                <n-descriptions-item label="待合并">{{ (activeJob.result.pending_merge || []).length }}</n-descriptions-item>
                <n-descriptions-item label="不支持文件">{{ activeJob.result.sync?.unsupported_count || 0 }}</n-descriptions-item>
              </n-descriptions>
              <n-h4>详细日志 (JSON)</n-h4>
              <n-code :code="JSON.stringify(activeJob.result, null, 2)" language="json" word-wrap />
            </template>
          </template>

          <template v-else-if="syncResult">
            <n-alert v-if="syncResult.warning" type="warning" style="margin-bottom: 12px">
              {{ syncResult.warning }}
            </n-alert>
            <n-descriptions bordered :column="2" size="small" style="margin-bottom: 12px">
              <n-descriptions-item label="新增/变更">{{ (syncResult.ingest?.ingested || []).length }}</n-descriptions-item>
              <n-descriptions-item label="已发布">{{ (syncResult.meta?.updated || []).length }}</n-descriptions-item>
              <n-descriptions-item label="待合并">{{ (syncResult.pending_merge || []).length }}</n-descriptions-item>
              <n-descriptions-item label="不支持文件">{{ syncResult.sync?.unsupported_count || 0 }}</n-descriptions-item>
            </n-descriptions>
            <n-h4>详细日志</n-h4>
            <n-code :code="JSON.stringify(syncResult, null, 2)" language="json" word-wrap />
          </template>
        </div>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<script setup lang="ts">
import { h, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCode,
  NDataTable,
  NDescriptions,
  NDescriptionsItem,
  NDrawer,
  NDrawerContent,
  NH2,
  NH3,
  NH4,
  NPagination,
  NProgress,
  NSpace,
  NSpin,
  NTag,
  NTimeline,
  NTimelineItem,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'

const router = useRouter()
const message = useMessage()
const loading = ref(false)
const jobsLoading = ref(false)
const jobDetailLoading = ref(false)
const sources = ref<any[]>([])
const degradedSources = ref<any[]>([])
const syncJobs = ref<any[]>([])
const jobsTotal = ref(0)
const jobsPage = ref(1)
const jobsPageSize = ref(10)
const drawerOpen = ref(false)
const syncing = ref(false)
const activeSourceId = ref('')
const activeJob = ref<any>(null)
const syncResult = ref<any>(null)
let pollTimer: number | null = null

function jobStatusTagType(status: string): 'default' | 'info' | 'success' | 'warning' | 'error' {
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'error'
  if (status === 'running') return 'info'
  return 'default'
}

function stopPolling() {
  if (pollTimer !== null) {
    window.clearInterval(pollTimer)
    pollTimer = null
  }
}

function ensurePolling() {
  if (pollTimer !== null) return
  pollTimer = window.setInterval(async () => {
    await loadSyncJobs(true)
    if (drawerOpen.value && activeJob.value?.job_id) {
      await openSyncJob(activeJob.value.job_id, true)
    }
    const hasActive = syncJobs.value.some((j: any) => j.status === 'queued' || j.status === 'running')
    if (!hasActive) {
      stopPolling()
      await loadSources()
    }
  }, 1000)
}

async function loadSources() {
  loading.value = true
  try {
    const res = await apiFetch('/api/sources')
    sources.value = res.sources || []
    degradedSources.value = res.degraded_sources || []
  } catch (e: any) {
    message.error(e.message || '加载数据源失败')
  } finally {
    loading.value = false
  }
}

function onJobsPageSizeChange(size: number) {
  jobsPageSize.value = size
  jobsPage.value = 1
  loadSyncJobs()
}

async function loadSyncJobs(silent = false) {
  if (!silent) jobsLoading.value = true
  try {
    const res = await apiFetch(`/api/sources/sync/jobs?page=${jobsPage.value}&page_size=${jobsPageSize.value}`)
    syncJobs.value = res.jobs || []
    jobsTotal.value = Number(res.total || 0)
    if (syncJobs.value.some((j: any) => j.status === 'queued' || j.status === 'running')) {
      ensurePolling()
    }
  } catch (e: any) {
    if (!silent) message.error(e.message || '加载同步任务队列失败')
  } finally {
    if (!silent) jobsLoading.value = false
  }
}

async function refreshAll() {
  await Promise.all([loadSources(), loadSyncJobs()])
}

async function openSyncJob(jobId: string, silent = false) {
  if (!silent) jobDetailLoading.value = true
  try {
    const res = await apiFetch(`/api/sources/sync/jobs/${encodeURIComponent(jobId)}`)
    activeJob.value = res.job
    activeSourceId.value = res.job?.source_id || ''
    drawerOpen.value = true
    if (res.job?.status === 'queued' || res.job?.status === 'running') {
      ensurePolling()
    }
  } catch (e: any) {
    if (!silent) message.error(e.message || '获取任务详情失败')
  } finally {
    if (!silent) jobDetailLoading.value = false
  }
}

async function triggerSync(sourceId: string, full = false) {
  activeSourceId.value = sourceId
  syncResult.value = null
  activeJob.value = null
  drawerOpen.value = true
  syncing.value = true
  try {
    const url = `/api/sources/${encodeURIComponent(sourceId)}/sync/jobs${full ? '?full=true' : ''}`
    const res = await apiFetch(url, { method: 'POST' })
    activeJob.value = res.job
    message.success(`已提交数据源 ${sourceId} ${full ? '全量重扫' : '同步'}任务`)
    await loadSyncJobs(true)
    ensurePolling()
  } catch (e: any) {
    message.error(e.message || '提交同步任务失败')
  } finally {
    syncing.value = false
  }
}

function triggerUpload(sourceId: string) {
  const input = document.createElement('input')
  input.type = 'file'
  input.onchange = async () => {
    const file = input.files?.[0]
    if (!file) return
    activeSourceId.value = sourceId
    activeJob.value = null
    syncResult.value = null
    drawerOpen.value = true
    syncing.value = true
    try {
      const form = new FormData()
      form.append('file', file)
      const res = await fetch(`/api/sources/${encodeURIComponent(sourceId)}/upload`, {
        method: 'POST',
        body: form,
      })
      const data = await res.json().catch(() => ({}))
      if (!res.ok) {
        const msg = data?.detail?.message || data?.message || `HTTP ${res.status}`
        throw new Error(msg)
      }
      syncResult.value = data
      message.success(`文件 ${data.filename || file.name} 已上传并完成治理`)
      await loadSources()
    } catch (e: any) {
      message.error(e.message || '上传失败')
    } finally {
      syncing.value = false
    }
  }
  input.click()
}

const columns = [
  { title: 'ID', key: 'id', width: 160 },
  {
    title: '类型',
    key: 'type',
    width: 100,
    render: (row: any) => h(NTag, { size: 'small', type: 'info' }, { default: () => row.type }),
  },
  {
    title: '地址 / 路径',
    key: 'location',
    ellipsis: { tooltip: true },
    render: (row: any) => row.path || row.url || '-',
  },
  {
    title: 'Commit SHA',
    key: 'processed_commit_sha',
    render: (row: any) => row.processed_commit_sha ? String(row.processed_commit_sha).slice(0, 10) : '-',
  },
  { title: '上次同步', key: 'last_sync_at', render: (row: any) => row.last_sync_at || '-' },
  {
    title: '待合并 / 不支持',
    key: 'counts',
    render: (row: any) => `${row.pending_merge_count || 0} / ${row.unsupported_count || 0}`,
  },
  {
    title: '操作',
    key: 'actions',
    width: 300,
    render: (row: any) =>
      h('div', { style: 'display: flex; gap: 8px; flex-wrap: wrap' }, [
        ...(row.type === 'upload'
          ? [
              h(
                NButton,
                { size: 'small', onClick: () => triggerUpload(row.id) },
                { default: () => '上传文件' },
              ),
            ]
          : []),
        h(
          NButton,
          { size: 'small', type: 'primary', onClick: () => triggerSync(row.id, false) },
          { default: () => '拉取并增量治理' },
        ),
        h(
          NButton,
          { size: 'small', onClick: () => triggerSync(row.id, true) },
          { default: () => '全量重扫' },
        ),
      ]),
  },
]

const jobColumns = [
  { title: 'Job ID', key: 'job_id', width: 160 },
  { title: '数据源', key: 'source_id', width: 150 },
  {
    title: '模式',
    key: 'full',
    width: 90,
    render: (row: any) => h(NTag, { size: 'small', bordered: false }, { default: () => (row.full ? '全量' : '增量') }),
  },
  {
    title: '状态',
    key: 'status',
    width: 100,
    render: (row: any) => h(NTag, { size: 'small', type: jobStatusTagType(row.status) }, { default: () => row.status }),
  },
  {
    title: '进度',
    key: 'progress',
    width: 160,
    render: (row: any) =>
      h(NProgress, {
        type: 'line',
        percentage: row.progress || 0,
        status: row.status === 'failed' ? 'error' : row.status === 'succeeded' ? 'success' : 'default',
        processing: row.status === 'running' || row.status === 'queued',
      }),
  },
  { title: '当前阶段', key: 'current_stage', width: 110 },
  {
    title: '加工 / 成功',
    key: 'counts',
    width: 110,
    render: (row: any) =>
      row.counts ? `${row.counts.processed_count} / ${row.counts.succeeded_count}` : '-',
  },
  { title: '创建时间', key: 'created_at' },
  {
    title: '操作',
    key: 'actions',
    width: 120,
    render: (row: any) =>
      h(
        NButton,
        { size: 'tiny', onClick: () => openSyncJob(row.job_id) },
        { default: () => '查看日志' },
      ),
  },
]

onMounted(refreshAll)
onBeforeUnmount(stopPolling)
</script>

<style scoped>
.drawer-body {
  min-height: 220px;
}

.loading-box {
  min-height: 220px;
  display: flex;
  flex-direction: column;
  align-items: center;
  justify-content: center;
}
</style>

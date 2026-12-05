<template>
  <div class="jobs-tab-wrap">
  <n-space justify="space-between" align="center" style="flex: 0 0 auto; margin-bottom: 10px">
    <n-input :value="sourceInput" placeholder="按数据源 ID 筛选" clearable @update:value="sourceInput = $event" @change="filterSources" />
    <n-button @click="loadSyncJobs()" :loading="jobsLoading">刷新</n-button>
  </n-space>
  <div class="jobs-table-wrap">
    <n-data-table
      :columns="jobColumns"
      :data="syncJobs"
      :loading="jobsLoading"
      :row-key="(row: any) => row.job_id"
      :scroll-x="1180"
      size="small"
    />
  </div>
  <n-space justify="end" style="flex: 0 0 auto; padding-top: 10px">
    <n-pagination
      v-model:page="jobsPage"
      v-model:page-size="jobsPageSize"
      :item-count="jobsTotal"
      :page-sizes="[10, 20, 50]"
      show-size-picker
      @update:page="() => loadSyncJobs()"
      @update:page-size="onJobsPageSizeChange"
    >
      <template #prefix>共 {{ jobsTotal }} 条</template>
    </n-pagination>
  </n-space>

  <n-drawer :show="Boolean(selectedJobId)" :width="580" placement="right" @update:show="closeJob">
    <n-drawer-content :title="activeJob ? `同步任务：${activeJob.source_id} (${activeJob.job_id})` : '同步任务详情'">
      <n-spin :show="jobDetailLoading">
        <template v-if="activeJob">
          <n-space align="center" justify="space-between" style="margin-bottom: 10px">
            <n-space align="center">
              <n-tag size="small" :type="jobStatusTagType(activeJob.status)">{{ activeJob.status }}</n-tag>
              <span>阶段：<code>{{ activeJob.current_stage }}</code></span>
              <n-tag size="small" :bordered="false">{{ activeJob.full ? '全量重扫' : '增量同步' }}</n-tag>
            </n-space>
            <n-space>
              <n-button
                v-if="['failed', 'partial'].includes(activeJob.status)"
                size="tiny"
                :loading="retrying"
                @click="retrySync(activeJob.source_id)"
              >重试增量治理</n-button>
              <n-button size="tiny" @click="loadJob()" :loading="jobDetailLoading">刷新日志</n-button>
            </n-space>
          </n-space>

          <n-progress
            type="line"
            :percentage="activeJob.progress || 0"
            :status="activeJob.status === 'failed' ? 'error' : activeJob.status === 'succeeded' ? 'success' : 'default'"
            :processing="activeJob.status === 'running' || activeJob.status === 'queued'"
            style="margin-bottom: 14px"
          />

          <n-alert v-if="activeJob.error" :type="activeJob.status === 'partial' ? 'warning' : 'error'" style="margin-bottom: 12px">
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
            <n-descriptions v-if="activeJob.counts" bordered :column="2" size="small" style="margin-bottom: 12px">
              <n-descriptions-item label="已入库">{{ activeJob.counts.succeeded_count }}</n-descriptions-item>
              <n-descriptions-item label="待合并">{{ activeJob.counts.pending_merge_count }}</n-descriptions-item>
              <n-descriptions-item label="解析失败文件">{{ activeJob.counts.failed_count }}</n-descriptions-item>
              <n-descriptions-item label="不支持文件">{{ activeJob.counts.unsupported_count }}</n-descriptions-item>
              <n-descriptions-item label="未变更文件">{{ activeJob.counts.skipped_file_count }}</n-descriptions-item>
              <n-descriptions-item label="校验问题">{{ activeJob.counts.validation_error_count }}</n-descriptions-item>
            </n-descriptions>
            <n-h4>详细日志 (JSON)</n-h4>
            <n-code :code="JSON.stringify(activeJob.result, null, 2)" language="json" word-wrap />
          </template>
        </template>
        <n-alert v-else-if="jobError" type="error">{{ jobError }}</n-alert>
      </n-spin>
    </n-drawer-content>
  </n-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRoute, useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCode,
  NDataTable,
  NDescriptions,
  NDescriptionsItem,
  NDrawer,
  NDrawerContent,
  NInput,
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
const route = useRoute()
const message = useMessage()
const jobsLoading = ref(false)
const jobDetailLoading = ref(false)
const retrying = ref(false)
const syncJobs = ref<any[]>([])
const jobsTotal = ref(0)
const jobsPage = ref(1)
const jobsPageSize = ref(10)
const activeJob = ref<any>(null)
const jobError = ref('')
const selectedJobId = computed(() => route.name === 'jobs' && route.query.tab === 'sync' ? String(route.query.job || '') : '')
const sourceId = computed(() => String(route.query.source_id || ''))
const sourceInput = ref(sourceId.value)
let pollTimer: number | undefined

function jobStatusTagType(status: string): 'default' | 'info' | 'success' | 'warning' | 'error' {
  if (status === 'succeeded') return 'success'
  if (status === 'failed') return 'error'
  if (status === 'partial' || status === 'pending_merge') return 'warning'
  if (status === 'running') return 'info'
  return 'default'
}

function filterSources() {
  const id = sourceInput.value.trim()
  if (id === sourceId.value) return
  router.replace({ query: { tab: 'sync', source_id: id || undefined } })
}

function onJobsPageSizeChange(size: number) {
  jobsPageSize.value = size
  jobsPage.value = 1
  loadSyncJobs()
}

async function loadSyncJobs(silent = false) {
  const params = new URLSearchParams({ page: String(jobsPage.value), page_size: String(jobsPageSize.value) })
  if (sourceId.value) params.set('source_id', sourceId.value)
  const page = jobsPage.value
  const pageSize = jobsPageSize.value
  const source = sourceId.value
  if (!silent) jobsLoading.value = true
  try {
    const res = await apiFetch(`/api/sources/sync/jobs?${params}`)
    if (page === jobsPage.value && pageSize === jobsPageSize.value && source === sourceId.value) {
      syncJobs.value = res.jobs || []
      jobsTotal.value = Number(res.total || 0)
    }
  } catch (error) {
    if (!silent) message.error(error instanceof Error ? error.message : '加载同步任务失败')
  } finally {
    if (!silent) jobsLoading.value = false
  }
}

async function loadJob(silent = false) {
  const jobId = selectedJobId.value
  if (!jobId) return
  if (!silent) jobDetailLoading.value = true
  try {
    const res = await apiFetch(`/api/sources/sync/jobs/${encodeURIComponent(jobId)}`)
    if (jobId === selectedJobId.value) activeJob.value = res.job
  } catch (error) {
    if (!silent && jobId === selectedJobId.value) {
      jobError.value = error instanceof Error ? error.message : '加载同步任务详情失败'
    }
  } finally {
    if (!silent) jobDetailLoading.value = false
  }
}

function showJob(jobId: string) {
  router.replace({ query: { ...route.query, tab: 'sync', job: jobId } })
}

function closeJob(show: boolean) {
  if (!show) router.replace({ query: { ...route.query, job: undefined } })
}

async function retrySync(source: string) {
  retrying.value = true
  try {
    const res = await apiFetch(`/api/sources/${encodeURIComponent(source)}/sync/jobs`, { method: 'POST' })
    message.success(`已提交数据源 ${source} 的同步任务`)
    if (route.name === 'jobs' && route.query.tab === 'sync') {
      showJob(res.job.job_id)
      await loadSyncJobs()
    }
  } catch (error) {
    message.error(error instanceof Error ? error.message : '重试同步任务失败')
  } finally {
    retrying.value = false
  }
}

const jobColumns = [
  { title: 'Job ID', key: 'job_id', width: 160, ellipsis: { tooltip: true } },
  { title: '数据源', key: 'source_id', width: 160, ellipsis: { tooltip: true } },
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
    title: '入库 / 待合并 / 解析失败',
    key: 'counts',
    width: 174,
    render: (row: any) =>
      row.counts ? `${row.counts.succeeded_count} / ${row.counts.pending_merge_count} / ${row.counts.failed_count}` : '-',
  },
  { title: '创建时间', key: 'created_at', width: 190 },
  {
    title: '操作',
    key: 'actions',
    width: 120,
    render: (row: any) =>
      h(
        NButton,
        { size: 'tiny', onClick: () => showJob(row.job_id) },
        { default: () => '查看日志' },
      ),
  },
]

watch(sourceId, (source) => {
  if (route.name !== 'jobs' || route.query.tab !== 'sync') return
  sourceInput.value = source
  jobsPage.value = 1
  loadSyncJobs()
})

watch(selectedJobId, (jobId) => {
  activeJob.value = null
  jobError.value = ''
  if (jobId) loadJob()
}, { immediate: true })

onMounted(() => {
  loadSyncJobs()
  pollTimer = window.setInterval(() => {
    if (!jobsLoading.value) loadSyncJobs(true)
    if (['queued', 'running'].includes(activeJob.value?.status) && !jobDetailLoading.value) loadJob(true)
  }, 2000)
})
onBeforeUnmount(() => window.clearInterval(pollTimer))
</script>

<style scoped>
.jobs-tab-wrap {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}
.jobs-table-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
}
</style>

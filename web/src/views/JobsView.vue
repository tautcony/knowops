<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-h2 style="margin: 0">Agent 萃取任务队列</n-h2>
      <n-space>
        <n-input v-model:value="filterDocId" placeholder="按 doc_id 筛选" clearable style="width: 180px" @change="loadJobs" />
        <n-select v-model:value="filterStatus" placeholder="按状态筛选" clearable style="width: 150px" :options="statusOptions" @update:value="loadJobs" />
        <n-button @click="loadJobs" :loading="loading">刷新</n-button>
      </n-space>
    </n-space>

    <n-data-table :columns="columns" :data="jobs" :loading="loading" :row-key="(r: any) => r.job_id" />

    <n-drawer v-model:show="drawerOpen" :width="580" placement="right" @after-leave="stopEventPolling">
      <n-drawer-content :title="`任务详情：${activeJob?.job_id || ''}`">
        <template v-if="activeJob">
          <n-descriptions bordered :column="2" size="small" style="margin-bottom: 12px">
            <n-descriptions-item label="Doc ID">
              <n-button text type="primary" @click="router.push(`/docs/${activeJob.doc_id}`)">{{ activeJob.doc_id }}</n-button>
            </n-descriptions-item>
            <n-descriptions-item label="状态">{{ activeJob.status }} ({{ activeJob.phase }})</n-descriptions-item>
            <n-descriptions-item label="Profile">{{ activeJob.profile_id }}</n-descriptions-item>
            <n-descriptions-item label="Attempt">{{ activeJob.attempt }} / {{ activeJob.max_attempts }}</n-descriptions-item>
          </n-descriptions>
          <n-alert v-if="activeJob.error_message" type="error" style="margin-bottom: 12px">
            {{ activeJob.error_code }}: {{ activeJob.error_message }}
          </n-alert>
          <n-space style="margin-bottom: 12px">
            <n-button
              v-if="['failed', 'cancelled', 'superseded'].includes(activeJob.status)"
              size="small"
              type="primary"
              @click="retryJob(activeJob.job_id)"
            >
              重试任务
            </n-button>
            <n-button
              v-if="['queued', 'running', 'pending_merge'].includes(activeJob.status)"
              size="small"
              type="warning"
              @click="cancelJob(activeJob.job_id)"
            >
              取消任务
            </n-button>
          </n-space>
          <n-h4>阶段事件流 (after_event={{ lastEventId }})</n-h4>
          <n-timeline>
            <n-timeline-item
              v-for="ev in jobEvents"
              :key="ev.event_id"
              :title="`#${ev.event_id} [${ev.phase}] ${ev.event_type}`"
              :content="ev.message"
              :time="ev.created_at"
            />
          </n-timeline>
        </template>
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
  NDataTable,
  NDescriptions,
  NDescriptionsItem,
  NDrawer,
  NDrawerContent,
  NH2,
  NH4,
  NInput,
  NSelect,
  NSpace,
  NTag,
  NTimeline,
  NTimelineItem,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'

const router = useRouter()
const message = useMessage()
const loading = ref(false)
const jobs = ref<any[]>([])
const filterDocId = ref('')
const filterStatus = ref<string | null>(null)

const drawerOpen = ref(false)
const activeJob = ref<any>(null)
const jobEvents = ref<any[]>([])
const lastEventId = ref(0)
let listTimer: number | null = null
let eventTimer: number | null = null

const statusOptions = [
  'queued',
  'running',
  'pending_merge',
  'succeeded',
  'failed',
  'cancelled',
  'superseded',
].map((s) => ({ label: s, value: s }))

async function loadJobs() {
  loading.value = true
  try {
    const params = new URLSearchParams()
    if (filterDocId.value.trim()) params.set('doc_id', filterDocId.value.trim())
    if (filterStatus.value) params.set('status', filterStatus.value)
    const res = await apiFetch(`/api/enhancement/jobs?${params.toString()}`)
    jobs.value = res.jobs || []
  } catch (e: any) {
    message.error(e.message || '加载任务失败')
  } finally {
    loading.value = false
  }
}

async function openJobDrawer(job: any) {
  activeJob.value = job
  jobEvents.value = []
  lastEventId.value = 0
  drawerOpen.value = true
  await pollJobEvents()
  stopEventPolling()
  eventTimer = window.setInterval(pollJobEvents, 3000)
}

async function pollJobEvents() {
  if (!activeJob.value) return
  try {
    const res = await apiFetch(`/api/enhancement/jobs/${encodeURIComponent(activeJob.value.job_id)}?after_event=${lastEventId.value}`)
    activeJob.value = res.job
    if (res.events?.length) {
      jobEvents.value.push(...res.events)
      lastEventId.value = res.last_event_id
    }
  } catch {
    // ignore transient poll errors
  }
}

function stopEventPolling() {
  if (eventTimer !== null) {
    window.clearInterval(eventTimer)
    eventTimer = null
  }
}

async function retryJob(jobId: string) {
  try {
    const res = await apiFetch(`/api/enhancement/jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST' })
    message.success(`已创建重试任务：${res.job_id}`)
    await loadJobs()
  } catch (e: any) {
    message.error(e.message || '重试失败')
  }
}

async function cancelJob(jobId: string) {
  try {
    await apiFetch(`/api/enhancement/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' })
    message.success('任务已取消')
    await pollJobEvents()
    await loadJobs()
  } catch (e: any) {
    message.error(e.message || '取消失败')
  }
}

const columns = [
  {
    title: 'Job ID',
    key: 'job_id',
    render: (r: any) =>
      h(NButton, { text: true, type: 'primary', onClick: () => openJobDrawer(r) }, { default: () => r.job_id }),
  },
  {
    title: 'Doc ID',
    key: 'doc_id',
    render: (r: any) =>
      h(NButton, { text: true, onClick: () => router.push(`/docs/${r.doc_id}`) }, { default: () => r.doc_id }),
  },
  { title: 'Profile', key: 'profile_id' },
  {
    title: '状态',
    key: 'status',
    render: (r: any) =>
      h(
        NTag,
        {
          size: 'small',
          type: r.status === 'succeeded' ? 'success' : r.status === 'failed' ? 'error' : r.status === 'pending_merge' ? 'warning' : 'info',
        },
        { default: () => r.status },
      ),
  },
  { title: '阶段', key: 'phase' },
  { title: '提交时间', key: 'created_at' },
]

onMounted(() => {
  loadJobs()
  listTimer = window.setInterval(loadJobs, 6000)
})

onBeforeUnmount(() => {
  if (listTimer !== null) window.clearInterval(listTimer)
  stopEventPolling()
})
</script>

<template>
  <div class="jobs-tab-wrap">
    <n-space style="flex: 0 0 auto; margin-bottom: 10px">
      <n-input v-model:value="filterDocId" placeholder="按 doc_id 筛选" clearable style="width: 180px" @change="onFilterChange" />
      <n-select v-model:value="filterStatus" placeholder="按状态筛选" clearable style="width: 150px" :options="statusOptions" @update:value="onFilterChange" />
      <n-button @click="loadJobs" :loading="loading">刷新</n-button>
    </n-space>

    <div class="jobs-table-wrap">
      <n-data-table :columns="columns" :data="jobs" :loading="loading" :row-key="(r: any) => r.job_id" :scroll-x="1150" size="small" />
    </div>
    <n-space justify="end" style="flex: 0 0 auto; padding-top: 10px">
      <n-pagination
        v-model:page="page"
        v-model:page-size="pageSize"
        :item-count="totalJobs"
        :page-sizes="[10, 20, 50, 100]"
        show-size-picker
        @update:page="loadJobs"
        @update:page-size="onPageSizeChange"
      >
        <template #prefix>共 {{ totalJobs }} 条</template>
      </n-pagination>
    </n-space>

    <n-drawer v-model:show="drawerOpen" :width="640" placement="right" @after-leave="stopEventPolling">
      <n-drawer-content :title="`任务详情：${activeJob?.job_id || ''}`">
        <template v-if="activeJob">
          <n-descriptions bordered :column="2" label-placement="left" size="small" style="margin-bottom: 12px">
            <n-descriptions-item label="Doc ID" :span="2">
              <n-button
                text
                type="primary"
                style="white-space: normal; word-break: break-all; text-align: left; height: auto"
                @click="router.push(`/docs/${activeJob.doc_id}`)"
              >
                {{ activeJob.doc_id }}
              </n-button>
            </n-descriptions-item>
            <n-descriptions-item label="状态">{{ activeJob.status }} ({{ activeJob.phase }})</n-descriptions-item>
            <n-descriptions-item label="Attempt">{{ activeJob.attempt }} / {{ activeJob.max_attempts }}</n-descriptions-item>
            <n-descriptions-item label="Profile">{{ activeJob.profile_id }}</n-descriptions-item>
            <n-descriptions-item label="模型">{{ activeJob.model || '-' }}</n-descriptions-item>
            <n-descriptions-item label="Token 消耗" :span="2">{{ formatJobUsage(activeJob.usage) }}</n-descriptions-item>
            <n-descriptions-item label="成本" :span="2">{{ formatJobCost(activeJob.cost, activeJob.cost_source) }}</n-descriptions-item>
          </n-descriptions>
          <n-alert v-if="activeJob.error_message" type="error" style="margin-bottom: 12px">
            {{ activeJob.error_code }}: {{ activeJob.error_message }}
          </n-alert>
          <n-space style="margin-bottom: 12px">
            <n-button
              v-if="activeJob.status === 'pending_merge'"
              size="small"
              type="primary"
              @click="router.push({ name: 'quality', query: { doc: activeJob.doc_id, job: activeJob.job_id } })"
            >
              审核候选稿
            </n-button>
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
          <n-h4>阶段事件流 (latest_event={{ lastEventId }})</n-h4>
          <n-timeline>
            <n-timeline-item
              v-for="ev in displayEvents"
              :key="ev.event_id"
              :type="eventTimelineType(ev)"
              :time="ev.created_at"
            >
              <template #header>
                <n-space align="center" size="small">
                  <n-tag size="tiny" :type="eventTimelineType(ev)">{{ ev.event_type }}</n-tag>
                  <span style="font-weight: 600; font-size: 13px">#{{ ev.event_id }} [{{ ev.phase }}]</span>
                </n-space>
              </template>

              <!-- Collapsible Tool Call Card -->
              <n-collapse v-if="isToolEvent(ev)" style="margin-top: 4px">
                <n-collapse-item :name="ev.event_id">
                  <template #header>
                    <n-space align="center" size="small" :wrap="false" style="max-width: 440px">
                      <n-tag size="tiny" type="info">{{ parseToolEvent(ev).toolName }}</n-tag>
                      <n-tag size="tiny" :type="toolStatusTagType(parseToolEvent(ev).status)">
                        {{ parseToolEvent(ev).status }}
                      </n-tag>
                      <span class="ev-preview-text">{{ parseToolEvent(ev).summary }}</span>
                    </n-space>
                  </template>
                  <div class="tool-detail-box">
                    <div v-if="parseToolEvent(ev).argsText" style="margin-bottom: 6px">
                      <div class="detail-label">参数 (Args)</div>
                      <n-code :code="parseToolEvent(ev).argsText" language="json" word-wrap />
                    </div>
                    <div v-if="parseToolEvent(ev).resultText">
                      <div class="detail-label">输出 (Result)</div>
                      <n-code :code="parseToolEvent(ev).resultText" language="text" word-wrap />
                    </div>
                  </div>
                </n-collapse-item>
              </n-collapse>

              <!-- Collapsible Agent Message Card -->
              <n-collapse v-else-if="ev.event_type === 'message_update'" style="margin-top: 4px">
                <n-collapse-item :name="ev.event_id">
                  <template #header>
                    <n-space align="center" size="small" :wrap="false" style="max-width: 440px">
                      <n-tag size="tiny" type="primary">{{ parseMessageEvent(ev).turnLabel }}</n-tag>
                      <n-tag v-if="ev.payload?.text_chars" size="tiny" type="default">{{ ev.payload.text_chars }} chars</n-tag>
                      <n-tag v-if="ev.payload?.usage?.totalTokens" size="tiny" type="info">{{ ev.payload.usage.totalTokens }} tok</n-tag>
                      <span class="ev-preview-text">{{ parseMessageEvent(ev).preview }}</span>
                    </n-space>
                  </template>
                  <div class="msg-detail-box">
                    <MarkdownPreview :content="parseMessageEvent(ev).body" />
                  </div>
                </n-collapse-item>
              </n-collapse>

              <!-- Regular Lifecycle Event -->
              <div v-else class="plain-ev-box">{{ ev.message }}</div>
            </n-timeline-item>
          </n-timeline>
        </template>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onBeforeUnmount, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCode,
  NCollapse,
  NCollapseItem,
  NDataTable,
  NDescriptions,
  NDescriptionsItem,
  NDrawer,
  NDrawerContent,
  NH4,
  NInput,
  NPagination,
  NSelect,
  NSpace,
  NTag,
  NTimeline,
  NTimelineItem,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'
import MarkdownPreview from './MarkdownPreview.vue'

const router = useRouter()
const message = useMessage()
const loading = ref(false)
const jobs = ref<any[]>([])
const totalJobs = ref(0)
const page = ref(1)
const pageSize = ref(20)
const filterDocId = ref('')
const filterStatus = ref<string | null>(null)

const drawerOpen = ref(false)
const activeJob = ref<any>(null)
const jobEvents = ref<any[]>([])
const lastEventId = ref(0)
let listTimer: number | null = null
let eventTimer: number | null = null

function eventTimelineType(ev: any): 'default' | 'info' | 'success' | 'warning' | 'error' {
  const t = String(ev?.event_type || '')
  if (t === 'succeeded' || t === 'published') return 'success'
  if (t === 'failed' || t === 'error') return 'error'
  if (t === 'pending_merge' || t === 'cancelled' || t === 'superseded') return 'warning'
  if (t === 'message_update') return 'info'
  if (isToolEvent(ev)) {
    const st = parseToolEvent(ev).status
    if (st === 'error') return 'error'
    if (st === 'done') return 'success'
    return 'warning'
  }
  return 'info'
}

function isToolEvent(ev: any): boolean {
  const t = String(ev?.event_type || '')
  return (
    t === 'tool_call' ||
    t === 'tool_execution_start' ||
    t === 'tool_execution_update' ||
    t === 'tool_execution_end' ||
    t === 'tool_call_update'
  )
}

function toolStatusTagType(st: string): 'success' | 'error' | 'warning' | 'info' {
  if (st === 'done') return 'success'
  if (st === 'error') return 'error'
  if (st === 'running') return 'warning'
  return 'info'
}

function parseToolEvent(ev: any): { toolName: string; status: string; summary: string; argsText: string; resultText: string } {
  if (ev?._toolParsed) return ev._toolParsed
  const p = ev?.payload
  if (p && typeof p === 'object' && p.tool_name) {
    const toolName = String(p.tool_name)
    const status = String(p.status || 'info')
    const argsObj = p.args
    const argsText = argsObj ? JSON.stringify(argsObj, null, 2) : ''
    const resultText = String(p.result_preview || '')
    const summary = String(argsObj?.path || argsObj?.command || argsObj?.query || resultText || '').replace(/\s+/g, ' ').slice(0, 80)
    return { toolName, status, summary, argsText, resultText }
  }
  const msg = String(ev?.message || '')
  // 1. Structured Markdown emitted by worker.py
  const headMatch = msg.match(/^\*\*Tool `([^`]+)`\*\* \(`([^`]+)`\)/)
  if (headMatch) {
    const toolName = headMatch[1]
    const status = headMatch[2]
    const argsMatch = msg.match(/- Args: `([^`]*)`/)
    const argsText = argsMatch ? argsMatch[1] : ''
    const resMatch = msg.match(/- Result:\n```text\n([\s\S]*?)\n```/)
    const resultText = resMatch ? resMatch[1] : ''
    let summary = argsText
    try {
      const parsed = JSON.parse(argsText)
      summary = parsed.path || parsed.command || parsed.query || argsText
    } catch {
      // keep raw
    }
    return { toolName, status, summary: String(summary).slice(0, 80), argsText, resultText }
  }
  // 2. Fallback for legacy raw JSON tool events (including truncated 300-char JSON)
  try {
    const raw = JSON.parse(msg)
    const toolName = String(raw.toolName || raw.title || 'tool')
    const status = raw.type === 'tool_execution_end' ? (raw.isError ? 'error' : 'done') : 'running'
    const argsText = raw.args ? JSON.stringify(raw.args, null, 2) : ''
    let resultText = ''
    const resObj = raw.result || raw.partialResult
    if (resObj && Array.isArray(resObj.content)) {
      resultText = resObj.content.map((c: any) => c.text || '').join('\n')
    } else if (typeof resObj === 'string') {
      resultText = resObj
    }
    const summary = String(raw.args?.path || raw.args?.command || resultText || '').replace(/\s+/g, ' ').slice(0, 80)
    return { toolName, status, summary, argsText, resultText }
  } catch {
    const tName = msg.match(/"toolName"\s*:\s*"([^"]+)"/)?.[1] || 'tool'
    const evT = String(ev?.event_type || '')
    const isErr = /"isError"\s*:\s*true/.test(msg)
    const status = evT === 'tool_execution_end' ? (isErr ? 'error' : 'done') : 'running'
    const summary =
      msg.match(/"path"\s*:\s*"([^"]+)"/)?.[1] ||
      msg.match(/"command"\s*:\s*"([^"]+)"/)?.[1] ||
      msg.slice(0, 80)
    return { toolName: tName, status, summary: summary.slice(0, 80), argsText: '', resultText: msg }
  }
}

function parseMessageEvent(ev: any): { turnLabel: string; preview: string; body: string } {
  const msg = String(ev?.message || '')
  const m = msg.match(/^(?:\*\*\[?(Turn \d+)\]?\*\*|\[(Turn \d+)\])\s*([\s\S]*)$/)
  if (m) {
    const turnLabel = m[1] || m[2] || 'Turn'
    const body = (m[3] || '').trim()
    const preview = body.replace(/[#`*_\n\r]+/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 80) || '(empty)'
    return { turnLabel, preview, body }
  }
  const preview = msg.replace(/[#`*_\n\r]+/g, ' ').replace(/\s+/g, ' ').trim().slice(0, 80)
  return { turnLabel: 'Message', preview, body: msg }
}

function extractToolCallId(ev: any): string {
  const msg = String(ev?.message || '')
  return msg.match(/"toolCallId"\s*:\s*"([^"]+)"/)?.[1] || msg.match(/"tool_call_id"\s*:\s*"([^"]+)"/)?.[1] || ''
}

const displayEvents = computed(() => {
  const out: any[] = []
  const byTcId = new Map<string, number>()

  for (const ev of jobEvents.value) {
    if (!isToolEvent(ev)) {
      out.push(ev)
      continue
    }
    const parsed = parseToolEvent(ev)
    const tcId = extractToolCallId(ev)
    if (tcId && byTcId.has(tcId)) {
      const idx = byTcId.get(tcId)!
      const prev = out[idx]
      const prevParsed = prev._toolParsed || parseToolEvent(prev)
      const mergedParsed = {
        toolName: parsed.toolName !== 'tool' ? parsed.toolName : prevParsed.toolName,
        status: parsed.status || prevParsed.status,
        summary:
          parsed.summary && !parsed.summary.startsWith('{"type"')
            ? parsed.summary
            : prevParsed.summary,
        argsText: parsed.argsText || prevParsed.argsText,
        resultText:
          parsed.resultText && !parsed.resultText.startsWith('{"type"')
            ? parsed.resultText
            : prevParsed.resultText,
      }
      out[idx] = {
        ...prev,
        event_type: 'tool_call',
        created_at: ev.created_at,
        _toolParsed: mergedParsed,
      }
    } else {
      const item = { ...ev, event_type: 'tool_call', _toolParsed: parsed }
      if (tcId) byTcId.set(tcId, out.length)
      out.push(item)
    }
  }
  return out
})

const statusOptions = [
  'queued',
  'running',
  'pending_merge',
  'succeeded',
  'failed',
  'cancelled',
  'superseded',
].map((s) => ({ label: s, value: s }))

function onFilterChange() {
  page.value = 1
  loadJobs()
}

function onPageSizeChange(size: number) {
  pageSize.value = size
  page.value = 1
  loadJobs()
}

async function loadJobs() {
  loading.value = true
  try {
    const params = new URLSearchParams()
    if (filterDocId.value.trim()) params.set('doc_id', filterDocId.value.trim())
    if (filterStatus.value) params.set('status', filterStatus.value)
    params.set('limit', String(pageSize.value))
    params.set('offset', String((page.value - 1) * pageSize.value))
    const res = await apiFetch(`/api/extraction/jobs?${params.toString()}`)
    jobs.value = res.jobs || []
    totalJobs.value = Number(res.total || 0)
  } catch (e: any) {
    message.error(e.message || '加载任务失败')
  } finally {
    loading.value = false
  }
}

function openJobDrawer(job: any) {
  stopEventPolling()
  activeJob.value = job
  jobEvents.value = []
  lastEventId.value = 0
  drawerOpen.value = true
  eventTimer = window.setInterval(pollJobEvents, 1000)
  pollJobEvents()
}

async function pollJobEvents() {
  const jobId = activeJob.value?.job_id
  if (!drawerOpen.value || !jobId) return
  try {
    // Fetch only the events that arrived since the previous poll; the backend
    // filters on event_id > after_event.
    const res = await apiFetch(`/api/extraction/jobs/${encodeURIComponent(jobId)}?after_event=${lastEventId.value}`)
    if (!drawerOpen.value || activeJob.value?.job_id !== jobId) return
    activeJob.value = res.job
    if (res.events && res.events.length > 0) {
      jobEvents.value = lastEventId.value === 0 ? res.events : [...jobEvents.value, ...res.events]
    }
    if (typeof res.last_event_id === 'number') {
      lastEventId.value = res.last_event_id
    }
    if (res.job && ['succeeded', 'failed', 'cancelled', 'superseded'].includes(res.job.status)) {
      stopEventPolling()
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
    const res = await apiFetch(`/api/extraction/jobs/${encodeURIComponent(jobId)}/retry`, { method: 'POST' })
    message.success(`已创建重试任务：${res.job_id}`)
    await loadJobs()
  } catch (e: any) {
    message.error(e.message || '重试失败')
  }
}

async function cancelJob(jobId: string) {
  try {
    await apiFetch(`/api/extraction/jobs/${encodeURIComponent(jobId)}/cancel`, { method: 'POST' })
    message.success('任务已取消')
    await pollJobEvents()
    await loadJobs()
  } catch (e: any) {
    message.error(e.message || '取消失败')
  }
}

function formatJobUsage(usage: any): string {
  if (!usage) return '-'
  const total = Number(usage.total_tokens || 0)
  const inp = Number(usage.input_tokens || 0)
  const out = Number(usage.output_tokens || 0)
  const cr = Number(usage.cache_read_tokens || 0)
  const cw = Number(usage.cache_write_tokens || 0)
  const parts = [`总计 ${total.toLocaleString()} (输入 ${inp.toLocaleString()} / 输出 ${out.toLocaleString()})`]
  if (cr > 0 || cw > 0) parts.push(`缓存读 ${cr.toLocaleString()} / 写 ${cw.toLocaleString()}`)
  return parts.join(' · ')
}

function formatJobCost(cost: any, source?: string | null): string {
  if (cost === null || cost === undefined) return '-'
  const num = Number(cost)
  if (!Number.isFinite(num)) return '-'
  const formatted = num > 0 && num < 0.0001 ? `$${num.toFixed(6)}` : `$${num.toFixed(4)}`
  if (source === 'pricing') return `${formatted} (按定价估算)`
  if (source === 'reported') return `${formatted} (Agent 上报)`
  return formatted
}

const columns = [
  {
    title: 'Job ID',
    key: 'job_id',
    width: 155,
    render: (r: any) =>
      h(
        NButton,
        {
          text: true,
          type: 'primary',
          style: 'white-space: nowrap; line-height: 1.6; vertical-align: middle',
          onClick: () => openJobDrawer(r),
        },
        { default: () => r.job_id },
      ),
  },
  {
    title: 'Doc ID',
    key: 'doc_id',
    minWidth: 200,
    ellipsis: { tooltip: true },
    render: (r: any) =>
      h(
        'a',
        {
          href: 'javascript:void(0)',
          title: r.doc_id,
          class: 'doc-id-link',
          onClick: (e: Event) => {
            e.preventDefault()
            router.push(`/docs/${r.doc_id}`)
          },
        },
        r.doc_id,
      ),
  },
  { title: 'Profile', key: 'profile_id', width: 120, ellipsis: { tooltip: true } },
  {
    title: '模型',
    key: 'model',
    width: 140,
    ellipsis: { tooltip: true },
    render: (r: any) => r.model || '-',
  },
  {
    title: 'Token 消耗',
    key: 'usage',
    width: 110,
    render: (r: any) => (r.usage?.total_tokens != null ? Number(r.usage.total_tokens).toLocaleString() : '-'),
  },
  {
    title: '成本',
    key: 'cost',
    width: 105,
    render: (r: any) => formatJobCost(r.cost),
  },
  {
    title: '状态',
    key: 'status',
    width: 115,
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
  { title: '阶段', key: 'phase', width: 100 },
  { title: '提交时间', key: 'created_at', width: 190 },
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
.ev-preview-text {
  color: #555;
  font-size: 12px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  max-width: 280px;
  display: inline-block;
  vertical-align: middle;
}
.tool-detail-box,
.msg-detail-box {
  background: #fafafa;
  border: 1px solid #eee;
  border-radius: 6px;
  padding: 8px 10px;
  max-width: 100%;
  min-width: 0;
  overflow-x: auto;
}
.detail-label {
  font-size: 11px;
  font-weight: 600;
  color: #666;
  margin-bottom: 4px;
}
.plain-ev-box {
  font-size: 13px;
  color: #444;
  white-space: pre-wrap;
  word-break: break-word;
  margin-top: 2px;
}
:deep(.doc-id-link) {
  display: block;
  max-width: 100%;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
  color: inherit;
  text-decoration: none;
  line-height: 1.6;
  vertical-align: middle;
  cursor: pointer;
}
:deep(.doc-id-link:hover) {
  color: #18a058;
}
</style>

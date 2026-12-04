<template>
  <div>
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-space align="center">
        <n-switch v-model:value="onlineOnly" size="small" />
        <span style="font-size: 13px; color: #4b5563">仅显示在线节点</span>
      </n-space>
      <n-space align="center">
        <n-switch v-model:value="autoRefresh" size="small" />
        <span style="font-size: 13px; color: #4b5563">自动刷新 (5s)</span>
        <n-button size="small" :loading="loading" @click="loadWorkers(true)">刷新</n-button>
      </n-space>
    </n-space>

    <n-grid :cols="4" :x-gap="12" :y-gap="12" style="margin-bottom: 14px">
      <n-gi>
        <n-card size="small">
          <n-statistic label="在线节点 (IP)" :value="summary.online_groups">
            <template #suffix>
              <span style="font-size: 13px; color: #9ca3af">/ {{ summary.total_groups }}</span>
            </template>
          </n-statistic>
        </n-card>
      </n-gi>
      <n-gi>
        <n-card size="small">
          <n-statistic label="在线 Worker" :value="summary.online_workers">
            <template #suffix>
              <span style="font-size: 12px; color: #6b7280">
                ({{ summary.active_workers }} 工作中 / {{ summary.idle_workers }} 空闲)
              </span>
            </template>
          </n-statistic>
        </n-card>
      </n-gi>
      <n-gi>
        <n-card size="small">
          <n-statistic label="在线累计处理任务" :value="summary.total_processed_by_online" />
        </n-card>
      </n-gi>
      <n-gi>
        <n-card size="small">
          <n-statistic label="队列状态" :value="summary.queue.running">
            <template #suffix>
              <span style="font-size: 12px; color: #6b7280">
                运行中 · {{ summary.queue.queued }} 排队 · {{ summary.queue.pending_merge }} 待合并
              </span>
            </template>
          </n-statistic>
        </n-card>
      </n-gi>
    </n-grid>

    <n-empty v-if="visibleGroups.length === 0 && !loading" description="暂无符合条件的 Worker 节点">
      <template #extra>
        <n-space vertical align="center" size="small">
          <span style="font-size: 12px; color: #6b7280">
            本地启动：<code>uv run kb-cli extract worker -w 2</code> · 远程接入：<code>uv run kb-cli extract worker --server &lt;IP:8765&gt; -w 2</code>
          </span>
          <n-button v-if="onlineOnly && groups.length > 0" size="small" @click="onlineOnly = false">
            查看历史已停止节点 ({{ groups.length }})
          </n-button>
        </n-space>
      </template>
    </n-empty>

    <n-space vertical size="medium">
      <n-card v-for="grp in pagedGroups" :key="grp.group_id" size="small">
        <template #header>
          <n-space align="center" size="small">
            <code style="font-size: 14px; font-weight: 600">{{ grp.ip || grp.group_id }}</code>
            <n-tag v-for="hname in (grp.hosts || [])" :key="hname" size="small" type="info" :bordered="false">
              {{ hname }}
            </n-tag>
            <n-tag size="small" :type="grp.online ? 'success' : 'default'">
              {{ grp.online ? '在线' : '已停止' }}
            </n-tag>
          </n-space>
        </template>
        <template #header-extra>
          <n-space size="medium" align="center" style="font-size: 12px; color: #4b5563">
            <span>
              Worker：<strong>{{ grp.online_count }}</strong> 在线 / {{ grp.total }} 总计
              （工作中 {{ grp.active }} · 空闲 {{ grp.idle }}）
            </span>
            <span>
              处理任务：<strong>{{ grp.processed_count }}</strong>
              （成功 {{ grp.succeeded_count }} · 失败 {{ grp.failed_count }}）
            </span>
            <span v-if="grp.last_heartbeat_at" style="color: #9ca3af">
              最近心跳：{{ grp.last_heartbeat_at }}
            </span>
          </n-space>
        </template>

        <n-data-table
          size="small"
          :columns="workerColumns"
          :data="grp.workers"
          :row-key="(r: any) => r.worker_id"
          :pagination="grp.workers.length > 10 ? workerTablePagination : false"
        />
      </n-card>
    </n-space>

    <n-space v-if="visibleGroups.length > 0" justify="end" style="margin-top: 14px">
      <n-pagination
        v-model:page="groupPage"
        v-model:page-size="groupPageSize"
        :item-count="visibleGroups.length"
        show-size-picker
        :page-sizes="[5, 10, 20, 50]"
        :prefix="groupPaginationPrefix"
      />
    </n-space>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import { useRouter } from 'vue-router'
import {
  NButton,
  NCard,
  NDataTable,
  NEmpty,
  NGi,
  NGrid,
  NPagination,
  NSpace,
  NStatistic,
  NSwitch,
  NTag,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'

const router = useRouter()
const message = useMessage()

const loading = ref(false)
const onlineOnly = ref(false)
const autoRefresh = ref(true)
let timer: number | null = null

const summary = ref({
  online_groups: 0,
  total_groups: 0,
  online_workers: 0,
  active_workers: 0,
  idle_workers: 0,
  stopped_workers: 0,
  total_processed_by_online: 0,
  queue: { queued: 0, running: 0, pending_merge: 0, succeeded: 0, failed: 0 },
})
const groups = ref<any[]>([])

const visibleGroups = computed(() =>
  onlineOnly.value ? groups.value.filter((g) => g.online) : groups.value,
)

const groupPage = ref(1)
const groupPageSize = ref(10)

const pagedGroups = computed(() => {
  const start = (groupPage.value - 1) * groupPageSize.value
  return visibleGroups.value.slice(start, start + groupPageSize.value)
})

watch([onlineOnly, () => visibleGroups.value.length], () => {
  const maxPage = Math.max(1, Math.ceil(visibleGroups.value.length / groupPageSize.value))
  if (groupPage.value > maxPage) groupPage.value = maxPage
})

const groupPaginationPrefix = ({ itemCount }: { itemCount?: number }) => `共 ${itemCount ?? 0} 个节点`

const workerTablePagination = {
  pageSize: 10,
  showSizePicker: true,
  pageSizes: [10, 20, 50],
  prefix: ({ itemCount }: { itemCount?: number }) => `共 ${itemCount ?? 0} 个 Worker`,
}

function statusTagType(status: string): 'success' | 'info' | 'warning' | 'default' {
  if (status === 'active') return 'success'
  if (status === 'idle') return 'info'
  if (status === 'stale') return 'warning'
  return 'default'
}

const workerColumns = [
  {
    title: 'Worker ID',
    key: 'worker_id',
    width: 165,
    render: (row: any) => h('code', { style: 'font-size: 12px' }, row.worker_id),
  },
  {
    title: '模式',
    key: 'mode',
    width: 82,
    render: (row: any) =>
      h(
        NTag,
        { size: 'tiny', bordered: false, type: row.mode === 'tui' ? 'info' : 'default' },
        { default: () => (row.mode === 'tui' ? 'TUI' : '独立') },
      ),
  },
  {
    title: 'PID',
    key: 'pid',
    width: 82,
    render: (row: any) => (row.pid ? String(row.pid) : '-'),
  },
  {
    title: '状态',
    key: 'status',
    width: 96,
    render: (row: any) =>
      h(NTag, { size: 'small', bordered: false, type: statusTagType(row.status) }, { default: () => row.status }),
  },
  {
    title: '当前任务',
    key: 'active_job_id',
    minWidth: 240,
    render: (row: any) => {
      if (!row.active_job_id) return h('span', { style: 'font-size: 12px; color: #9ca3af' }, '-')
      return h(NSpace, { align: 'center', size: 'small' }, () => [
        h('code', { style: 'font-size: 12px' }, row.active_job_id),
        row.active_phase
          ? h(NTag, { size: 'tiny', type: 'info', bordered: false }, { default: () => row.active_phase })
          : null,
        row.active_doc_id
          ? h(
              NButton,
              {
                text: true,
                size: 'tiny',
                type: 'primary',
                onClick: () => router.push(`/docs/${row.active_doc_id}`),
              },
              { default: () => row.active_doc_id },
            )
          : null,
      ])
    },
  },
  {
    title: '已处理 (成功/失败)',
    key: 'processed_count',
    width: 150,
    render: (row: any) => `${row.processed_count ?? 0} (${row.succeeded_count ?? 0}/${row.failed_count ?? 0})`,
  },
  {
    title: '启动时间',
    key: 'started_at',
    width: 175,
    render: (row: any) => h('span', { style: 'font-size: 12px; color: #6b7280' }, row.started_at || '-'),
  },
  {
    title: '最近心跳',
    key: 'last_heartbeat_at',
    width: 175,
    render: (row: any) => h('span', { style: 'font-size: 12px; color: #6b7280' }, row.last_heartbeat_at || '-'),
  },
]

async function loadWorkers(showSpinner = false) {
  if (showSpinner) loading.value = true
  try {
    const res = await apiFetch('/api/extraction/workers')
    summary.value = res.summary || summary.value
    groups.value = res.groups || []
  } catch (e: any) {
    if (showSpinner) message.error(e.message || '加载 Worker 状态失败')
  } finally {
    if (showSpinner) loading.value = false
  }
}

onMounted(() => {
  loadWorkers(true)
  timer = window.setInterval(() => {
    if (autoRefresh.value) loadWorkers(false)
  }, 5000)
})

onBeforeUnmount(() => {
  if (timer !== null) {
    window.clearInterval(timer)
    timer = null
  }
})
</script>

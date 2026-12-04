<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-h2 style="margin: 0">数据源与同步面板</n-h2>
      <n-space>
        <n-button @click="loadSources" :loading="loading">刷新</n-button>
        <n-button type="primary" secondary @click="router.push('/config?tab=sources')">配置数据源</n-button>
      </n-space>
    </n-space>

    <n-alert v-if="degradedSources.length > 0" type="warning" style="margin-bottom: 12px">
      存在降级数据源：{{ degradedSources.map((d: any) => d.source_id || d.id).join(', ') }}
    </n-alert>

    <n-data-table :columns="columns" :data="sources" :loading="loading" :row-key="(r: any) => r.id" />

    <n-drawer v-model:show="drawerOpen" :width="540" placement="right">
      <n-drawer-content :title="`同步结果：${activeSourceId}`">
        <n-spin :show="syncing">
          <div v-if="syncResult">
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
          </div>
        </n-spin>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<script setup lang="ts">
import { h, onMounted, ref } from 'vue'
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
  NH4,
  NSpace,
  NSpin,
  NTag,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'

const router = useRouter()
const message = useMessage()
const loading = ref(false)
const sources = ref<any[]>([])
const degradedSources = ref<any[]>([])
const drawerOpen = ref(false)
const syncing = ref(false)
const activeSourceId = ref('')
const syncResult = ref<any>(null)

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

async function triggerSync(sourceId: string) {
  activeSourceId.value = sourceId
  syncResult.value = null
  drawerOpen.value = true
  syncing.value = true
  try {
    syncResult.value = await apiFetch(`/api/sources/${encodeURIComponent(sourceId)}/sync`, { method: 'POST' })
    message.success(`数据源 ${sourceId} 同步完成`)
    await loadSources()
  } catch (e: any) {
    message.error(e.message || '同步失败')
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
    width: 240,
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
          { size: 'small', type: 'primary', onClick: () => triggerSync(row.id) },
          { default: () => '拉取并增量治理' },
        ),
      ]),
  },
]

onMounted(loadSources)
</script>

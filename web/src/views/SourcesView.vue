<template>
  <div class="page-wrap">
    <n-h2 style="margin: 0 0 12px">数据源</n-h2>
    <n-tabs :value="activeTab" type="line" @update:value="selectTab">
      <n-tab-pane name="list" tab="来源列表">
        <n-space justify="end" style="margin-bottom: 12px">
          <n-button @click="loadSources" :loading="loading">刷新</n-button>
        </n-space>
        <n-alert v-if="degradedSources.length > 0" type="warning" style="margin-bottom: 12px">
          存在降级数据源：{{ degradedSources.map((source) => source.source_id || source.id).join(', ') }}
        </n-alert>
        <n-data-table
          :columns="columns"
          :data="sources"
          :loading="loading"
          :row-key="(row: any) => row.id"
          :scroll-x="1240"
          size="small"
        />
      </n-tab-pane>
      <n-tab-pane name="registry" tab="来源配置" display-directive="show:lazy">
        <SourceRegistry />
      </n-tab-pane>
    </n-tabs>

    <n-drawer v-model:show="uploadOpen" :width="580" placement="right">
      <n-drawer-content :title="`上传结果：${uploadSourceId}`">
        <n-spin :show="uploading" style="min-height: 160px">
          <template v-if="uploadResult">
            <n-alert v-if="uploadResult.warning" type="warning" style="margin-bottom: 12px">
              {{ uploadResult.warning }}
            </n-alert>
            <n-descriptions bordered :column="2" size="small" style="margin-bottom: 12px">
              <n-descriptions-item label="已入库">{{ (uploadResult.meta?.updated || []).length }}</n-descriptions-item>
              <n-descriptions-item label="待合并">{{ (uploadResult.pending_merge || []).length }}</n-descriptions-item>
              <n-descriptions-item label="不支持文件">{{ (uploadResult.sync?.unsupported || []).length }}</n-descriptions-item>
            </n-descriptions>
            <n-h4>详细日志</n-h4>
            <n-code :code="JSON.stringify(uploadResult, null, 2)" language="json" word-wrap />
          </template>
        </n-spin>
      </n-drawer-content>
    </n-drawer>
  </div>
</template>

<script setup lang="ts">
import { computed, defineAsyncComponent, h, reactive, ref, watch } from 'vue'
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
  NH2,
  NSpace,
  NSpin,
  NTabPane,
  NTabs,
  NTag,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'

const SourceRegistry = defineAsyncComponent(() => import('../components/SourceRegistry.vue'))

const router = useRouter()
const route = useRoute()
const message = useMessage()
const activeTab = computed(() => route.query.tab === 'registry' ? 'registry' : 'list')
const loading = ref(false)
const sources = ref<any[]>([])
const degradedSources = ref<any[]>([])
const submitting = reactive(new Set<string>())
const uploadOpen = ref(false)
const uploading = ref(false)
const uploadSourceId = ref('')
const uploadResult = ref<any>(null)

function selectTab(tab: string) {
  router.push({ name: 'sources', query: tab === 'registry' ? { tab } : {} })
}

async function loadSources() {
  loading.value = true
  try {
    const res = await apiFetch('/api/sources')
    sources.value = res.sources || []
    degradedSources.value = res.degraded_sources || []
  } catch (error) {
    message.error(error instanceof Error ? error.message : '加载数据源失败')
  } finally {
    loading.value = false
  }
}

async function triggerSync(sourceId: string, full = false) {
  submitting.add(sourceId)
  try {
    const url = `/api/sources/${encodeURIComponent(sourceId)}/sync/jobs${full ? '?full=true' : ''}`
    const res = await apiFetch(url, { method: 'POST' })
    message.success(`已提交数据源 ${sourceId} 的同步任务`)
    if (route.name === 'sources' && activeTab.value === 'list') {
      await router.push({ name: 'jobs', query: { tab: 'sync', source_id: sourceId, job: res.job.job_id } })
    }
  } catch (error) {
    message.error(error instanceof Error ? error.message : '提交同步任务失败')
  } finally {
    submitting.delete(sourceId)
  }
}

function triggerUpload(sourceId: string) {
  const input = document.createElement('input')
  input.type = 'file'
  input.onchange = async () => {
    const file = input.files?.[0]
    if (!file) return
    uploadSourceId.value = sourceId
    uploadResult.value = null
    uploadOpen.value = true
    uploading.value = true
    try {
      const form = new FormData()
      form.append('file', file)
      const data = await apiFetch(`/api/sources/${encodeURIComponent(sourceId)}/upload`, { method: 'POST', body: form })
      uploadResult.value = data
      message.success(`文件 ${data.filename || file.name} 已上传并完成治理`)
      await loadSources()
    } catch (error) {
      uploadOpen.value = false
      message.error(error instanceof Error ? error.message : '上传失败')
    } finally {
      uploading.value = false
    }
  }
  input.click()
}

const columns = [
  { title: 'ID', key: 'id', width: 180, ellipsis: { tooltip: true } },
  {
    title: '类型',
    key: 'type',
    width: 90,
    render: (row: any) => h(NTag, { size: 'small', type: 'info' }, { default: () => row.type }),
  },
  {
    title: '地址 / 路径',
    key: 'location',
    minWidth: 180,
    ellipsis: { tooltip: true },
    render: (row: any) => row.path || row.url || '-',
  },
  {
    title: 'Commit SHA',
    key: 'processed_commit_sha',
    width: 120,
    render: (row: any) => (row.processed_commit_sha ? String(row.processed_commit_sha).slice(0, 10) : '-'),
  },
  {
    title: '最近同步',
    key: 'last_sync_at',
    width: 210,
    render: (row: any) =>
      h(
        'div',
        {
          title: row.last_error || undefined,
          style: 'display: flex; align-items: center; gap: 6px; white-space: nowrap',
        },
        [
          h('span', null, row.last_sync_at || '尚未同步'),
          row.last_error ? h(NTag, { type: 'error', size: 'tiny' }, { default: () => '有错误' }) : null,
        ],
      ),
  },
  {
    title: '待合并 / 不支持',
    key: 'counts',
    width: 130,
    render: (row: any) => `${row.pending_merge_count || 0} / ${row.unsupported_count || 0}`,
  },
  {
    title: '操作',
    key: 'actions',
    width: 320,
    render: (row: any) =>
      h('div', { style: 'display: flex; align-items: center; gap: 8px; flex-wrap: nowrap' }, [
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
          { size: 'small', type: 'primary', disabled: submitting.has(row.id), onClick: () => triggerSync(row.id, false) },
          { default: () => '立即同步' },
        ),
        h(
          NButton,
          { size: 'small', disabled: submitting.has(row.id), onClick: () => triggerSync(row.id, true) },
          { default: () => '全量重扫' },
        ),
        h(
          NButton,
          { size: 'small', onClick: () => router.push({ name: 'jobs', query: { tab: 'sync', source_id: row.id } }) },
          { default: () => '查看同步记录' },
        ),
        h(
          NButton,
          { size: 'small', onClick: () => router.push({ name: 'sources', query: { tab: 'registry', source_id: row.id } }) },
          { default: () => '编辑来源' },
        ),
      ]),
  },
]

watch(activeTab, (tab) => {
  if (route.name === 'sources' && tab === 'list') loadSources()
}, { immediate: true })
</script>

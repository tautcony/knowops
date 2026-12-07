<template>
  <div class="page-wrap page-shell">
    <div class="page-header">
      <n-h2 style="margin: 0">数据源</n-h2>
    </div>
    <n-tabs :value="activeTab" type="line" class="page-tabs" @update:value="selectTab">
      <n-tab-pane name="list" tab="来源列表">
        <div class="sources-tab-wrap">
          <div class="sources-toolbar">
            <div class="sources-filters">
              <n-input
                v-model:value="filterQuery"
                size="small"
                clearable
                placeholder="按 ID / 地址筛选..."
                style="width: 220px"
                @update:value="page = 1"
              />
              <n-select
                v-model:value="filterType"
                size="small"
                clearable
                placeholder="全部类型"
                :options="sourceTypeOptions"
                style="width: 130px"
                @update:value="page = 1"
              />
            </div>
            <n-button size="small" @click="loadSources" :loading="loading">刷新</n-button>
          </div>
          <n-alert v-if="degradedSources.length > 0" type="warning" style="flex: 0 0 auto; margin-bottom: 10px">
            存在降级数据源：{{ degradedSources.map((source) => source.source_id).join(', ') }}
          </n-alert>
          <div class="sources-table-wrap">
            <n-data-table
              :columns="columns"
              :data="pagedSources"
              :loading="loading"
              :row-key="(row: any) => row.source_id"
              :scroll-x="960"
              size="small"
            />
          </div>
          <n-space justify="end" style="flex: 0 0 auto; padding-top: 10px">
            <n-pagination
              v-model:page="page"
              v-model:page-size="pageSize"
              :item-count="filteredSources.length"
              :page-sizes="[10, 20, 50]"
              show-size-picker
              @update:page-size="onPageSizeChange"
            >
              <template #prefix>共 {{ filteredSources.length }} 条</template>
            </n-pagination>
          </n-space>
        </div>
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
  NDropdown,
  NH2,
  NInput,
  NPagination,
  NSelect,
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
const filterQuery = ref('')
const filterType = ref<string | null>(null)
const page = ref(1)
const pageSize = ref(20)
const sourceTypeOptions = [
  { label: 'local_dir', value: 'local_dir' },
  { label: 'git', value: 'git' },
  { label: 'upload', value: 'upload' },
]
const filteredSources = computed(() => {
  const q = filterQuery.value.trim().toLowerCase()
  return sources.value.filter((row) => {
    if (filterType.value && row.source_type !== filterType.value) return false
    if (!q) return true
    const text = `${row.source_id || ''} ${row.path || ''} ${row.url || ''}`.toLowerCase()
    return text.includes(q)
  })
})
const pagedSources = computed(() => {
  const start = (page.value - 1) * pageSize.value
  return filteredSources.value.slice(start, start + pageSize.value)
})

watch(
  () => filteredSources.value.length,
  (count) => {
    const lastPage = Math.max(1, Math.ceil(count / pageSize.value))
    if (page.value > lastPage) page.value = lastPage
  },
  { flush: 'sync' },
)

function onPageSizeChange(size: number) {
  pageSize.value = size
  page.value = 1
}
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
  {
    title: 'Source ID',
    key: 'id',
    width: 165,
    ellipsis: { tooltip: true },
    render: (row: any) => h('span', { style: 'font-weight: 500; color: #1f2d26' }, row.source_id),
  },
  {
    title: '类型',
    key: 'type',
    width: 88,
    render: (row: any) => h(NTag, { size: 'small', type: 'info', bordered: false }, { default: () => row.source_type }),
  },
  {
    title: '地址 / 路径',
    key: 'location',
    minWidth: 180,
    ellipsis: { tooltip: true },
    render: (row: any) => h('code', { style: 'font-size: 12px; color: #4b564f' }, row.path || row.url || '-'),
  },
  {
    title: 'Commit SHA',
    key: 'processed_commit_sha',
    width: 112,
    render: (row: any) =>
      h('code', { style: 'font-size: 12px; color: #5b6760' }, row.processed_commit_sha ? String(row.processed_commit_sha).slice(0, 10) : '-'),
  },
  {
    title: '最近同步',
    key: 'last_sync_at',
    width: 228,
    render: (row: any) =>
      h(
        'div',
        {
          title: row.last_error || undefined,
          style: 'display: flex; align-items: center; flex-wrap: wrap; gap: 4px 6px; font-size: 12px',
        },
        [
          h('span', { style: 'white-space: nowrap' }, row.last_sync_at || '尚未同步'),
          row.last_error ? h(NTag, { type: 'error', size: 'tiny', style: 'flex-shrink: 0' }, { default: () => '有错误' }) : null,
        ],
      ),
  },
  {
    title: '待合并 / 不支持',
    key: 'counts',
    width: 115,
    render: (row: any) => `${row.pending_merge_count || 0} / ${row.unsupported_count || 0}`,
  },
  {
    title: '操作',
    key: 'actions',
    width: 168,
    render: (row: any) => {
      const extraOptions = [
        { label: '全量重扫', key: 'full_sync', disabled: submitting.has(row.source_id) },
        { label: '查看同步记录', key: 'history' },
        { label: '编辑来源', key: 'edit' },
      ]
      const handleExtra = (key: string) => {
        if (key === 'full_sync') void triggerSync(row.source_id, true)
        else if (key === 'history') void router.push({ name: 'jobs', query: { tab: 'sync', source_id: row.source_id } })
        else if (key === 'edit') void router.push({ name: 'sources', query: { tab: 'registry', source_id: row.source_id } })
      }
      return h('div', { style: 'display: flex; align-items: center; gap: 6px; flex-wrap: nowrap' }, [
        ...(row.source_type === 'upload'
          ? [
              h(
                NButton,
                { size: 'tiny', secondary: true, onClick: () => triggerUpload(row.source_id) },
                { default: () => '上传' },
              ),
            ]
          : []),
        h(
          NButton,
          { size: 'tiny', type: 'primary', disabled: submitting.has(row.source_id), onClick: () => triggerSync(row.source_id, false) },
          { default: () => '立即同步' },
        ),
        h(
          NDropdown,
          {
            trigger: 'click',
            options: extraOptions,
            onSelect: handleExtra,
          },
          {
            default: () => h(NButton, { size: 'tiny', secondary: true }, { default: () => '更多 ▾' }),
          },
        ),
      ])
    },
  },
]

watch(activeTab, (tab) => {
  if (route.name === 'sources' && tab === 'list') loadSources()
}, { immediate: true })
</script>

<style scoped>
.sources-tab-wrap {
  display: flex;
  flex: 1;
  flex-direction: column;
  min-height: 0;
}

.sources-toolbar {
  align-items: center;
  display: flex;
  flex: 0 0 auto;
  flex-wrap: wrap;
  gap: 8px;
  justify-content: space-between;
  margin-bottom: 10px;
}

.sources-filters {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.sources-table-wrap {
  flex: 1;
  min-height: 0;
  overflow: auto;
}
</style>

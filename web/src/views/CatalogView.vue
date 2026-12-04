<template>
  <div class="page-wrap">
    <n-space justify="space-between" align="center" style="margin-bottom: 12px">
      <n-h2 style="margin: 0">文档</n-h2>
      <n-space>
        <n-button
          type="primary"
          :disabled="checkedRowKeys.length === 0"
          @click="openBatchExtractModal"
        >
          批量提炼 ({{ checkedRowKeys.length }})
        </n-button>
        <n-button @click="loadCatalog" :loading="loading">刷新</n-button>
      </n-space>
    </n-space>

    <n-card size="small" style="margin-bottom: 12px">
      <n-space wrap align="center">
        <n-input
          v-model:value="searchQuery"
          placeholder="搜索文档正文"
          clearable
          style="width: 260px"
          @keyup.enter="runSearch"
          @clear="clearSearch"
        />
        <n-button type="primary" secondary @click="runSearch" :disabled="!searchQuery.trim()">搜索</n-button>
        <n-select
          v-model:value="filters.status"
          placeholder="状态"
          clearable
          style="width: 120px"
          :options="statusOptions"
          @update:value="onFilterChange"
        />
        <n-select
          v-model:value="filters.llm_processing_state"
          placeholder="提炼状态"
          clearable
          style="width: 140px"
          :options="llmStateOptions"
          @update:value="onFilterChange"
        />
        <n-input v-model:value="filters.owner" placeholder="Owner" clearable style="width: 120px" @change="onFilterChange" />
        <n-input v-model:value="filters.tags" placeholder="Tags (逗号分隔)" clearable style="width: 150px" @change="onFilterChange" />
      </n-space>
    </n-card>

    <n-split direction="horizontal" :default-size="0.24" :min="0.15" :max="0.45" style="min-height: 540px">
      <template #1>
        <n-card title="分类树" size="small" style="height: 100%; overflow: auto">
          <n-button text size="small" style="margin-bottom: 8px" @click="selectTreeNode(null)">全部文档</n-button>
          <n-tree
            block-line
            :data="treeData"
            selectable
            @update:selected-keys="onTreeSelect"
          />
        </n-card>
      </template>
      <template #2>
        <n-card size="small" style="height: 100%">
          <template v-if="searchHits !== null">
            <n-space justify="space-between" align="center" style="margin-bottom: 8px">
              <span>找到 {{ searchHits.length }} 篇</span>
              <n-button text size="small" @click="clearSearch">返回文档列表</n-button>
            </n-space>
            <n-list bordered>
              <n-list-item v-for="hit in pagedSearchHits" :key="hit.doc_id">
                <n-space justify="space-between" align="center">
                  <n-space align="center" size="small">
                    <n-button text type="primary" @click="router.push(`/docs/${hit.doc_id}`)">
                      {{ hit.title || hit.doc_id }}
                    </n-button>
                    <code v-if="hit.source_path" style="font-size: 12px; color: #6b7280">{{ hit.source_path }}</code>
                  </n-space>
                  <n-tag size="small">{{ hit.category }}/{{ hit.scenario }}</n-tag>
                </n-space>
                <div v-if="hit.snippet" style="font-family: monospace; font-size: 12px; color: #555; margin-top: 4px; white-space: pre-wrap">
                  {{ hit.snippet }}
                </div>
                <div v-for="m in (hit.matches || []).slice(0, 3)" :key="m.line_no" style="font-family: monospace; font-size: 12px; color: #555; margin-top: 4px">
                  L{{ m.line_no }}: {{ m.line }}
                </div>
              </n-list-item>
            </n-list>
            <n-space v-if="searchHits.length > 0" justify="end" style="margin-top: 12px">
              <n-pagination
                v-model:page="searchPage"
                v-model:page-size="searchPageSize"
                :item-count="searchHits.length"
                show-size-picker
                :page-sizes="[10, 20, 50]"
              />
            </n-space>
          </template>
          <n-data-table
            v-else
            remote
            size="small"
            :columns="columns"
            :data="docs"
            :loading="loading"
            :pagination="pagination"
            :scroll-x="960"
            :row-key="(r: any) => r.doc_id"
            v-model:checked-row-keys="checkedRowKeys"
          />
        </n-card>
      </template>
    </n-split>

    <n-modal v-model:show="batchModalOpen" preset="card" title="批量提交知识提炼" style="width: 520px">
      <n-form label-placement="left" label-width="110">
        <n-form-item label="选中文档数">
          <span>{{ checkedRowKeys.length }} 篇</span>
        </n-form-item>
        <n-form-item label="提炼模式">
          <n-select
            v-model:value="batchMode"
            :options="[
              { label: '仅处理未提炼或已过期的文档', value: 'submit' },
              { label: '强制重跑 (rerun)', value: 'rerun' },
            ]"
          />
        </n-form-item>
        <n-form-item label="Profile 选择">
          <n-select
            v-model:value="batchProfileId"
            clearable
            placeholder="留空则按知识类型默认绑定"
            :options="profileOptions"
          />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button @click="batchModalOpen = false">取消</n-button>
          <n-button type="primary" :loading="submittingBatch" @click="submitBatchExtract">提交队列</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onMounted, reactive, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  NButton,
  NCard,
  NDataTable,
  NForm,
  NFormItem,
  NH2,
  NInput,
  NList,
  NListItem,
  NModal,
  NPagination,
  NSelect,
  NSpace,
  NSplit,
  NTag,
  NTree,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'

const router = useRouter()
const message = useMessage()

const loading = ref(false)
const docs = ref<any[]>([])
const taxonomy = ref<any>({ categories: {} })
const checkedRowKeys = ref<string[]>([])
const searchQuery = ref('')
const searchHits = ref<any[] | null>(null)
const searchPage = ref(1)
const searchPageSize = ref(10)
const pagedSearchHits = computed(() => {
  if (!searchHits.value) return []
  const start = (searchPage.value - 1) * searchPageSize.value
  return searchHits.value.slice(start, start + searchPageSize.value)
})

const pagination = reactive({
  page: 1,
  pageSize: 20,
  itemCount: 0,
  showSizePicker: true,
  pageSizes: [10, 20, 50, 100],
  prefix: ({ itemCount }: { itemCount?: number }) => `共 ${itemCount ?? 0} 篇`,
  onChange: (page: number) => {
    pagination.page = page
    loadCatalog()
  },
  onUpdatePageSize: (pageSize: number) => {
    pagination.pageSize = pageSize
    pagination.page = 1
    loadCatalog()
  },
})

const filters = reactive({
  category: '' as string,
  scenario: '' as string,
  status: null as string | null,
  llm_processing_state: null as string | null,
  owner: '',
  tags: '',
})

const statusOptions = [
  { label: 'draft', value: 'draft' },
  { label: 'reviewed', value: 'reviewed' },
  { label: 'published', value: 'published' },
  { label: 'deprecated', value: 'deprecated' },
]

const llmStateOptions = [
  { label: 'not_processed', value: 'not_processed' },
  { label: 'current', value: 'current' },
  { label: 'stale', value: 'stale' },
]

const batchModalOpen = ref(false)
const batchMode = ref<'submit' | 'rerun'>('submit')
const batchProfileId = ref<string | null>(null)
const profileOptions = ref<Array<{ label: string; value: string }>>([])
const submittingBatch = ref(false)

const treeData = computed(() => {
  const cats = taxonomy.value?.categories || {}
  return Object.entries(cats).map(([ck, cv]: [string, any]) => ({
    key: `cat:${ck}`,
    label: cv.label || ck,
    children: Object.entries(cv.scenarios || {}).map(([sk, sv]: [string, any]) => ({
      key: `scn:${ck}/${sk}`,
      label: sv.label || sk,
    })),
  }))
})

function onFilterChange() {
  pagination.page = 1
  loadCatalog()
}

function selectTreeNode(key: string | null) {
  if (!key) {
    filters.category = ''
    filters.scenario = ''
  } else if (key.startsWith('cat:')) {
    filters.category = key.slice(4)
    filters.scenario = ''
  } else if (key.startsWith('scn:')) {
    const [c, s] = key.slice(4).split('/')
    filters.category = c
    filters.scenario = s
  }
  pagination.page = 1
  loadCatalog()
}

function onTreeSelect(keys: Array<string | number>) {
  selectTreeNode(keys.length ? String(keys[0]) : null)
}

async function loadCatalog() {
  loading.value = true
  try {
    const params = new URLSearchParams()
    if (filters.category) params.set('category', filters.category)
    if (filters.scenario) params.set('scenario', filters.scenario)
    if (filters.status) params.set('status', filters.status)
    if (filters.llm_processing_state) params.set('llm_processing_state', filters.llm_processing_state)
    if (filters.owner.trim()) params.set('owner', filters.owner.trim())
    if (filters.tags.trim()) params.set('tags', filters.tags.trim())
    params.set('page', String(pagination.page))
    params.set('page_size', String(pagination.pageSize))
    const res = await apiFetch(`/api/catalog?${params.toString()}`)
    docs.value = res.docs || []
    pagination.itemCount = res.total ?? docs.value.length
    taxonomy.value = res.taxonomy || { categories: {} }
  } catch (e: any) {
    message.error(e.message || '加载目录失败')
  } finally {
    loading.value = false
  }
}

async function runSearch() {
  if (!searchQuery.value.trim()) return
  loading.value = true
  try {
    const params = new URLSearchParams({ q: searchQuery.value.trim(), limit: '200' })
    if (filters.category) params.set('category', filters.category)
    if (filters.scenario) params.set('scenario', filters.scenario)
    if (filters.status) params.set('status', filters.status)
    const res = await apiFetch(`/api/search?${params.toString()}`)
    searchHits.value = res.hits || res.results || []
    searchPage.value = 1
  } catch (e: any) {
    message.error(e.message || '检索失败')
  } finally {
    loading.value = false
  }
}

function clearSearch() {
  searchQuery.value = ''
  searchHits.value = null
}

async function openBatchExtractModal() {
  try {
    const res = await apiFetch('/api/extraction/profiles')
    profileOptions.value = Object.keys(res.profiles || {}).map((k) => ({ label: k, value: k }))
  } catch {
    profileOptions.value = []
  }
  batchModalOpen.value = true
}

async function submitBatchExtract() {
  submittingBatch.value = true
  try {
    const docMap = new Map(docs.value.map((d) => [d.doc_id, d.revision]))
    const payload = {
      docs: checkedRowKeys.value.map((id) => ({ doc_id: id, expected_revision: docMap.get(id) ?? 1 })),
      profile_id: batchProfileId.value,
      mode: batchMode.value,
    }
    const res = await apiFetch('/api/extraction/jobs', {
      method: 'POST',
      headers: { 'Idempotency-Key': `web-batch-${Date.now()}` },
      body: JSON.stringify(payload),
    })
    const queued = (res.results || []).filter((r: any) => r.outcome === 'queued').length
    message.success(`提交完成：${queued} 个任务已入队，共 ${res.results?.length || 0} 篇`)
    batchModalOpen.value = false
    checkedRowKeys.value = []
  } catch (e: any) {
    message.error(e.message || '批量提交失败')
  } finally {
    submittingBatch.value = false
  }
}

const columns = [
  { type: 'selection' as const, width: 44 },
  {
    title: '文档标题',
    key: 'title',
    minWidth: 220,
    ellipsis: { tooltip: true },
    render: (row: any) =>
      h(
        'a',
        {
          href: 'javascript:void(0)',
          title: row.title || row.doc_id,
          style: 'display: block; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #18a058; text-decoration: none; line-height: 1.6; vertical-align: middle;',
          onClick: (e: Event) => {
            e.preventDefault()
            router.push(`/docs/${row.doc_id}`)
          },
        },
        row.title || row.doc_id,
      ),
  },
  {
    title: '原始路径',
    key: 'source_path',
    minWidth: 200,
    ellipsis: { tooltip: true },
    render: (row: any) => h('code', { style: 'font-size: 12px; color: #4b5563' }, row.source_path || '-'),
  },
  {
    title: '分类/场景',
    key: 'cat',
    width: 210,
    ellipsis: { tooltip: true },
    render: (row: any) => {
      const catObj = taxonomy.value?.categories?.[row.category]
      const catLabel = catObj?.label || row.category
      const scnLabel = catObj?.scenarios?.[row.scenario]?.label || row.scenario
      return `${catLabel} / ${scnLabel}`
    },
  },
  { title: '状态', key: 'status', width: 90, render: (row: any) => h(NTag, { size: 'small' }, { default: () => row.status }) },
  {
    title: '提炼状态',
    key: 'llm_processing_state',
    width: 120,
    render: (row: any) =>
      h(
        NTag,
        {
          size: 'small',
          type: row.llm_processing_state === 'current' ? 'success' : row.llm_processing_state === 'stale' ? 'warning' : 'default',
        },
        { default: () => row.llm_processing_state || 'not_processed' },
      ),
  },
  { title: 'Rev', key: 'revision', width: 60 },
]

onMounted(loadCatalog)
</script>

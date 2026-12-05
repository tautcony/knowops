<template>
  <div class="page-wrap page-shell">
    <div class="page-header">
      <n-h2 style="margin: 0">文档</n-h2>
      <n-space>
        <n-button
          type="primary"
          :disabled="checkedRowKeys.length === 0"
          @click="openBatchExtractModal"
        >
          批量提炼 ({{ checkedRowKeys.length }})
        </n-button>
        <n-button @click="refreshAll" :loading="loading">刷新</n-button>
      </n-space>
    </div>

    <n-card size="small" style="flex: 0 0 auto; margin-bottom: 10px">
      <div class="filter-bar">
        <div class="filter-row filter-row-top">
          <div class="perspective-group">
            <span class="filter-label">视角</span>
            <n-radio-group v-model:value="filters.preset" size="small" @update:value="onFilterChange">
              <n-radio-button value="">全部</n-radio-button>
              <n-radio-button v-for="opt in presetOptions" :key="opt.value" :value="opt.value">
                {{ opt.label }}
              </n-radio-button>
            </n-radio-group>
            <span v-if="activePresetHint" class="preset-hint" :title="activePresetHint">
              {{ activePresetHint }}
            </span>
          </div>
          <div class="perspective-actions">
            <n-select
              v-model:value="filters.tag_mode"
              style="width: 146px"
              size="small"
              :options="[
                { label: '标签取交集 (all)', value: 'all' },
                { label: '标签取并集 (any)', value: 'any' },
              ]"
              @update:value="onFilterChange"
            />
            <n-checkbox v-model:checked="includeSymbols" size="small" @update:checked="onFilterChange">
              包含代码符号
            </n-checkbox>
            <n-button v-if="hasActiveFilters" size="small" quaternary type="warning" @click="resetFilters">
              重置筛选
            </n-button>
          </div>
        </div>

        <div class="filter-row filter-row-controls">
          <div class="search-box">
            <n-input
              v-model:value="searchQuery"
              placeholder="搜索文档正文..."
              size="small"
              clearable
              style="width: 175px"
              @keyup.enter="runSearch"
              @clear="clearSearch"
            />
            <n-button size="small" type="primary" secondary @click="runSearch" :disabled="!searchQuery.trim()">
              搜索
            </n-button>
          </div>
          <n-select
            v-model:value="filters.status"
            placeholder="状态"
            size="small"
            clearable
            style="width: 96px"
            :options="statusOptions"
            @update:value="onFilterChange"
          />
          <n-select
            v-model:value="filters.llm_processing_state"
            placeholder="提炼状态"
            size="small"
            clearable
            style="width: 112px"
            :options="llmStateOptions"
            @update:value="onFilterChange"
          />
          <n-input
            v-model:value="filters.owner"
            placeholder="负责人"
            size="small"
            clearable
            style="width: 90px"
            @keyup.enter="onFilterChange"
            @clear="onFilterChange"
            @blur="onOwnerBlur"
          />
          <n-select
            v-model:value="selectedTags"
            multiple
            filterable
            tag
            clearable
            size="small"
            max-tag-count="responsive"
            placeholder="包含标签"
            style="min-width: 155px; flex: 1; max-width: 240px"
            :options="knownTagOptions"
            @update:value="onTagsSelectChange"
          />
          <n-select
            v-model:value="excludedTags"
            multiple
            filterable
            tag
            clearable
            size="small"
            max-tag-count="responsive"
            placeholder="排除标签"
            style="min-width: 135px; flex: 1; max-width: 210px"
            :options="knownTagOptions"
            @update:value="onExcludeTagsSelectChange"
          />
        </div>
      </div>
    </n-card>

    <n-split direction="horizontal" :default-size="0.24" :min="0.16" :max="0.4" class="catalog-split">
      <template #1>
        <div class="split-left">
          <n-card title="分类树" size="small">
            <template #header-extra>
              <n-button
                v-if="filters.category || filters.scenario"
                text
                size="tiny"
                type="primary"
                @click="selectTreeNode(null)"
              >
                全部文档
              </n-button>
            </template>
            <n-tree
              block-line
              :data="treeData"
              :selected-keys="selectedTreeKeys"
              selectable
              @update:selected-keys="onTreeSelect"
            />
          </n-card>

          <n-card title="标签视角" size="small" style="margin-top: 10px">
            <template #header-extra>
              <n-button text size="tiny" :loading="facetsLoading" @click="loadFacets">刷新</n-button>
            </template>
            <n-input
              v-if="totalFacetCount > 12"
              v-model:value="facetSearch"
              size="tiny"
              clearable
              placeholder="过滤标签..."
              style="margin-bottom: 8px"
            />
            <div class="facet-groups">
              <div v-for="(items, ns) in filteredFacets" :key="ns" class="facet-group">
                <div class="facet-ns-header">
                  <span class="facet-ns-name">{{ ns }}</span>
                  <span class="facet-ns-count">{{ items.length }}</span>
                </div>
                <div class="facet-chip-list">
                  <button
                    v-for="facet in items"
                    :key="facet.tag"
                    type="button"
                    class="facet-chip"
                    :class="{ 'is-active': selectedTagList.includes(facet.tag) }"
                    :title="`${facet.label || facet.tag} · ${facet.documents} 篇文档 · ${facet.symbols} 个符号`"
                    @click="toggleTag(facet.tag)"
                  >
                    <span class="facet-chip-name">{{ facet.tag }}</span>
                    <span class="facet-chip-count">{{ facet.documents }}</span>
                  </button>
                </div>
              </div>
              <n-empty v-if="Object.keys(filteredFacets).length === 0" size="small" description="暂无匹配标签" />
            </div>
          </n-card>
        </div>
      </template>

      <template #2>
        <div class="split-right">
          <n-card size="small">
            <template v-if="searchHits !== null">
              <n-space justify="space-between" align="center" style="margin-bottom: 10px">
                <n-space align="center" size="small">
                  <span>搜索 “<strong>{{ searchQuery }}</strong>” 找到 <strong>{{ searchHits.length }}</strong> 篇</span>
                  <n-tag v-if="filters.preset" size="small" type="info">{{ activePresetLabel }}</n-tag>
                </n-space>
                <n-button text size="small" type="primary" @click="clearSearch">返回文档列表</n-button>
              </n-space>
              <n-list bordered v-if="searchHits.length > 0">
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
                  <n-space v-if="(hit.tags || []).length" size="small" style="margin-top: 6px">
                    <n-tag v-for="t in hit.tags" :key="t" size="tiny" :bordered="false">{{ t }}</n-tag>
                  </n-space>
                  <div v-if="hit.snippet" class="hit-snippet">{{ hit.snippet }}</div>
                  <div v-for="m in (hit.matches || []).slice(0, 3)" :key="m.line_no" class="hit-line">
                    L{{ m.line_no }}: {{ m.line }}
                  </div>
                </n-list-item>
              </n-list>
              <n-empty v-else description="没有匹配的文档" style="padding: 32px 0" />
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
              :scroll-x="720"
              :row-key="(r: any) => r.doc_id"
              v-model:checked-row-keys="checkedRowKeys"
            />

            <div v-if="includeSymbols && matchedSymbols.length > 0" class="symbols-panel">
              <n-divider style="margin: 14px 0 10px" />
              <n-space justify="space-between" align="center" style="margin-bottom: 8px">
                <span style="font-size: 13px; font-weight: 600">匹配的代码符号 ({{ matchedSymbols.length }})</span>
                <span style="font-size: 12px; color: #6b7280">仅展示当前标签条件下命中的符号</span>
              </n-space>
              <n-list bordered size="small" style="max-height: 240px; overflow-y: auto">
                <n-list-item v-for="sym in matchedSymbols.slice(0, 50)" :key="sym.symbol_id">
                  <n-space justify="space-between" align="center">
                    <n-space align="center" size="small">
                      <n-tag size="tiny" type="info">{{ sym.kind }}</n-tag>
                      <n-button text size="small" type="primary" @click="router.push(`/docs/${sym.doc_id}`)">
                        {{ sym.qualified_name || sym.name }}
                      </n-button>
                      <code style="font-size: 12px; color: #6b7280">
                        {{ sym.file_path }}:L{{ sym.start_line }}-L{{ sym.end_line }}
                      </code>
                    </n-space>
                    <n-space size="small">
                      <n-tag v-for="t in (sym.tags || []).slice(0, 4)" :key="t" size="tiny" :bordered="false">
                        {{ t }}
                      </n-tag>
                    </n-space>
                  </n-space>
                </n-list-item>
              </n-list>
            </div>
          </n-card>
        </div>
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
  NCheckbox,
  NDataTable,
  NDivider,
  NEmpty,
  NForm,
  NFormItem,
  NH2,
  NInput,
  NList,
  NListItem,
  NModal,
  NPagination,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpace,
  NSplit,
  NTag,
  NTooltip,
  NTree,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'

const router = useRouter()
const message = useMessage()

const loading = ref(false)
const docs = ref<any[]>([])
const matchedSymbols = ref<any[]>([])
const taxonomy = ref<any>({ categories: {} })
const checkedRowKeys = ref<string[]>([])
const searchQuery = ref('')
const searchHits = ref<any[] | null>(null)
const searchPage = ref(1)
const searchPageSize = ref(10)
const facetSearch = ref('')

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
  exclude_tags: '',
  preset: '' as string,
  tag_mode: 'all' as 'all' | 'any',
})

const lastSubmittedOwner = ref('')

// 视角按钮由后端 /api/catalog 的 presets 驱动（顺序：需求分析 → 编码 → 测试 → 运维）。
// 兜底逻辑确保旧工作区或 index 未就绪时按钮仍然可用。
const FALLBACK_PRESETS = [
  { name: 'req', label: '需求分析视角', description: '', tags: [] as string[] },
  { name: 'dev', label: '编码视角', description: '', tags: [] as string[] },
  { name: 'test', label: '测试视角', description: '', tags: [] as string[] },
  { name: 'ops', label: '运维视角', description: '', tags: [] as string[] },
]

const presetList = ref<Array<{ name: string; label: string; description?: string; tags?: string[] }>>([])

const presetOptions = computed(() => {
  const list = presetList.value.length > 0 ? presetList.value : FALLBACK_PRESETS
  return list.map((p) => ({ label: p.label || p.name, value: p.name }))
})

const activePresetObj = computed(() => {
  if (!filters.preset) return null
  return presetList.value.find((p) => p.name === filters.preset) || null
})

const activePresetLabel = computed(() => activePresetObj.value?.label || filters.preset)

const activePresetHint = computed(() => {
  const p = activePresetObj.value
  if (!p) return ''
  const parts: string[] = []
  if (p.description) parts.push(p.description)
  if (p.tags && p.tags.length > 0) parts.push(`筛选: ${p.tags.join(', ')}`)
  return parts.join(' · ')
})

const includeSymbols = ref(false)
const facetsLoading = ref(false)
const facets = ref<Record<string, Array<{ tag: string; label: string; documents: number; symbols: number }>>>({})

const selectedTagList = computed(() =>
  filters.tags
    .split(',')
    .map((t) => t.trim())
    .filter((t) => t.length > 0),
)

const selectedTags = computed({
  get: () => selectedTagList.value,
  set: (vals: string[]) => {
    filters.tags = vals.join(',')
  },
})

const excludedTags = computed({
  get: () =>
    filters.exclude_tags
      .split(',')
      .map((t) => t.trim())
      .filter((t) => t.length > 0),
  set: (vals: string[]) => {
    filters.exclude_tags = vals.join(',')
  },
})

const knownTagOptions = computed(() => {
  const seen = new Set<string>()
  const opts: Array<{ label: string; value: string }> = []
  for (const items of Object.values(facets.value)) {
    for (const item of items) {
      if (seen.has(item.tag)) continue
      seen.add(item.tag)
      opts.push({
        label: item.label && item.label !== item.tag ? `${item.tag} (${item.label})` : item.tag,
        value: item.tag,
      })
    }
  }
  for (const tag of [...selectedTagList.value, ...excludedTags.value]) {
    if (!seen.has(tag)) {
      seen.add(tag)
      opts.push({ label: tag, value: tag })
    }
  }
  return opts
})

const totalFacetCount = computed(() =>
  Object.values(facets.value).reduce((acc, items) => acc + items.length, 0),
)

const filteredFacets = computed(() => {
  const q = facetSearch.value.trim().toLowerCase()
  if (!q) return facets.value
  const out: Record<string, Array<{ tag: string; label: string; documents: number; symbols: number }>> = {}
  for (const [ns, items] of Object.entries(facets.value)) {
    const matched = items.filter(
      (i) => i.tag.toLowerCase().includes(q) || (i.label || '').toLowerCase().includes(q),
    )
    if (matched.length > 0) out[ns] = matched
  }
  return out
})

const hasActiveFilters = computed(
  () =>
    Boolean(
      filters.category ||
        filters.scenario ||
        filters.status ||
        filters.llm_processing_state ||
        filters.owner.trim() ||
        filters.tags.trim() ||
        filters.exclude_tags.trim() ||
        filters.preset ||
        includeSymbols.value ||
        searchHits.value !== null,
    ),
)

function toggleTag(tag: string) {
  const current = selectedTagList.value
  const next = current.includes(tag) ? current.filter((t) => t !== tag) : [...current, tag]
  filters.tags = next.join(',')
  onFilterChange()
}

function onTagsSelectChange(vals: string[]) {
  filters.tags = vals.join(',')
  onFilterChange()
}

function onExcludeTagsSelectChange(vals: string[]) {
  filters.exclude_tags = vals.join(',')
  onFilterChange()
}

function onOwnerBlur() {
  if (filters.owner.trim() !== lastSubmittedOwner.value) {
    lastSubmittedOwner.value = filters.owner.trim()
    onFilterChange()
  }
}

function resetFilters() {
  filters.category = ''
  filters.scenario = ''
  filters.status = null
  filters.llm_processing_state = null
  filters.owner = ''
  lastSubmittedOwner.value = ''
  filters.tags = ''
  filters.exclude_tags = ''
  filters.preset = ''
  filters.tag_mode = 'all'
  includeSymbols.value = false
  searchQuery.value = ''
  searchHits.value = null
  pagination.page = 1
  loadCatalog()
  loadFacets()
}

async function loadFacets() {
  facetsLoading.value = true
  try {
    const params = new URLSearchParams()
    if (filters.category) params.set('category', filters.category)
    if (filters.scenario) params.set('scenario', filters.scenario)
    if (filters.status) params.set('status', filters.status)
    if (filters.preset) params.set('preset', filters.preset)
    const qs = params.toString()
    const res = await apiFetch(`/api/tags/facets${qs ? `?${qs}` : ''}`)
    facets.value = res.namespaces || {}
  } catch {
    facets.value = {}
  } finally {
    facetsLoading.value = false
  }
}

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

const selectedTreeKeys = computed(() => {
  if (filters.category && filters.scenario) return [`scn:${filters.category}/${filters.scenario}`]
  if (filters.category) return [`cat:${filters.category}`]
  return []
})

function onFilterChange() {
  pagination.page = 1
  if (searchHits.value !== null && searchQuery.value.trim()) {
    runSearch()
  } else {
    loadCatalog()
  }
  loadFacets()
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
  onFilterChange()
}

function onTreeSelect(keys: Array<string | number>) {
  selectTreeNode(keys.length ? String(keys[0]) : null)
}

function refreshAll() {
  if (searchHits.value !== null && searchQuery.value.trim()) {
    runSearch()
  } else {
    loadCatalog()
  }
  loadFacets()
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
    if (filters.exclude_tags.trim()) params.set('exclude_tags', filters.exclude_tags.trim())
    if (filters.preset) params.set('preset', filters.preset)
    params.set('tag_mode', filters.tag_mode)
    if (includeSymbols.value) params.set('include_symbols', 'true')
    params.set('page', String(pagination.page))
    params.set('page_size', String(pagination.pageSize))
    const res = await apiFetch(`/api/catalog?${params.toString()}`)
    docs.value = res.docs || []
    matchedSymbols.value = res.symbols || []
    pagination.itemCount = res.total ?? docs.value.length
    taxonomy.value = res.taxonomy || { categories: {} }
    presetList.value = res.presets || []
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
    if (filters.owner.trim()) params.set('owner', filters.owner.trim())
    if (filters.tags.trim()) params.set('tags', filters.tags.trim())
    if (filters.exclude_tags.trim()) params.set('exclude_tags', filters.exclude_tags.trim())
    if (filters.preset) params.set('preset', filters.preset)
    params.set('tag_mode', filters.tag_mode)
    if (includeSymbols.value) params.set('include_symbols', 'true')
    const res = await apiFetch(`/api/search?${params.toString()}`)
    searchHits.value = res.hits || res.results || []
    matchedSymbols.value = res.symbols || []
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
  loadCatalog()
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
  { type: 'selection' as const, width: 38 },
  {
    title: '文档标题',
    key: 'title',
    minWidth: 115,
    ellipsis: { tooltip: true },
    render: (row: any) =>
      h(
        'a',
        {
          href: 'javascript:void(0)',
          title: row.title || row.doc_id,
          style: 'display: block; max-width: 100%; overflow: hidden; text-overflow: ellipsis; white-space: nowrap; color: #18a058; font-weight: 500; text-decoration: none; line-height: 1.5;',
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
    minWidth: 120,
    ellipsis: { tooltip: true },
    render: (row: any) => h('code', { style: 'font-size: 12px; color: #4b5563' }, row.source_path || '-'),
  },
  {
    title: '分类/场景',
    key: 'cat',
    width: 112,
    ellipsis: { tooltip: true },
    render: (row: any) => {
      const catObj = taxonomy.value?.categories?.[row.category]
      const catLabel = catObj?.label || row.category
      const scnLabel = catObj?.scenarios?.[row.scenario]?.label || row.scenario
      return `${catLabel} / ${scnLabel}`
    },
  },
  {
    title: '状态',
    key: 'status',
    width: 72,
    render: (row: any) => h(NTag, { size: 'small', bordered: false }, { default: () => row.status }),
  },
  {
    title: '提炼状态',
    key: 'llm_processing_state',
    width: 104,
    render: (row: any) =>
      h(
        NTag,
        {
          size: 'small',
          bordered: false,
          type: row.llm_processing_state === 'current' ? 'success' : row.llm_processing_state === 'stale' ? 'warning' : 'default',
        },
        { default: () => row.llm_processing_state || 'not_processed' },
      ),
  },
  {
    title: '标签',
    key: 'tags',
    minWidth: 125,
    render: (row: any) => {
      const tags: string[] = row.tags || []
      if (tags.length === 0) return h('span', { style: 'font-size: 12px; color: #9ca3af' }, '-')
      const visible = tags.slice(0, 2).map((t) =>
        h(
          NTag,
          {
            size: 'tiny',
            bordered: false,
            style: 'cursor: pointer',
            onClick: () => toggleTag(t),
          },
          { default: () => t },
        ),
      )
      if (tags.length > 2) {
        visible.push(
          h(
            NTooltip,
            null,
            {
              trigger: () => h(NTag, { size: 'tiny', type: 'info', bordered: false }, { default: () => `+${tags.length - 2}` }),
              default: () => tags.join(', '),
            },
          ),
        )
      }
      return h('div', { style: 'display: flex; flex-wrap: wrap; gap: 4px; align-items: center' }, visible)
    },
  },
  { title: 'Rev', key: 'revision', width: 46, align: 'right' as const },
]

onMounted(() => {
  loadCatalog()
  loadFacets()
})
</script>

<style scoped>
.filter-bar {
  display: flex;
  flex-direction: column;
  gap: 10px;
}

.filter-row {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.filter-row-top {
  justify-content: space-between;
}

.perspective-group {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 8px;
}

.perspective-actions {
  display: flex;
  flex-wrap: wrap;
  align-items: center;
  gap: 10px;
}

.filter-label {
  font-size: 13px;
  font-weight: 500;
  color: #4b5563;
}

.preset-hint {
  font-size: 12px;
  color: #6b7280;
  max-width: 280px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.search-box {
  display: flex;
  align-items: center;
  gap: 6px;
}

.catalog-split {
  flex: 1;
  min-height: 0;
}

.split-left {
  box-sizing: border-box;
  height: 100%;
  overflow-y: auto;
  padding-right: 10px;
}

.split-right {
  box-sizing: border-box;
  height: 100%;
  overflow-y: auto;
  padding-left: 10px;
}

.facet-groups {
  display: flex;
  flex-direction: column;
  gap: 12px;
}

.facet-ns-header {
  display: flex;
  align-items: center;
  justify-content: space-between;
  margin-bottom: 6px;
}

.facet-ns-name {
  font-size: 12px;
  font-weight: 600;
  color: #4b5563;
  text-transform: lowercase;
}

.facet-ns-count {
  font-size: 11px;
  color: #9ca3af;
}

.facet-chip-list {
  display: flex;
  flex-wrap: wrap;
  gap: 6px;
}

.facet-chip {
  display: inline-flex;
  align-items: center;
  gap: 6px;
  padding: 2px 8px;
  font-size: 12px;
  line-height: 1.5;
  color: #374151;
  background: #f9fafb;
  border: 1px solid #e5e7eb;
  border-radius: 4px;
  cursor: pointer;
  transition: all 0.15s ease;
}

.facet-chip:hover {
  border-color: #18a058;
  color: #18a058;
  background: #f0fdf4;
}

.facet-chip.is-active {
  background: #18a058;
  border-color: #18a058;
  color: #ffffff;
}

.facet-chip-count {
  font-size: 11px;
  opacity: 0.75;
}

.hit-snippet {
  font-family: monospace;
  font-size: 12px;
  color: #4b5563;
  margin-top: 6px;
  white-space: pre-wrap;
  background: #f9fafb;
  padding: 6px 8px;
  border-radius: 4px;
}

.hit-line {
  font-family: monospace;
  font-size: 12px;
  color: #555;
  margin-top: 4px;
}
</style>

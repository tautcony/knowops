<template>
  <div>
    <!-- models.dev Sync Card -->
    <n-card size="small" style="margin-bottom: 12px">
      <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap">
        <div>
          <div style="display: flex; align-items: center; gap: 6px; font-weight: 600; font-size: 14px">
            <span>models.dev 同步 · {{ pricingState.sync_enabled ? '已开启' : '已关闭' }}</span>
            <n-tooltip trigger="hover">
              <template #trigger>
                <n-tag size="tiny" round :bordered="false" style="cursor: help">?</n-tag>
              </template>
              从 models.dev 拉取模型单价（USD / 每百万 Tokens），用于计算知识提炼任务的预估成本。用户手动新增或编辑的模型定价在同步时会被保留。
            </n-tooltip>
          </div>
          <n-text depth="3" style="font-size: 12px">{{ syncSubtitle }}</n-text>
        </div>

        <n-space align="center" size="small">
          <n-switch v-model:value="pricingState.sync_enabled" :loading="savingSettings" @update:value="onToggleSync" />
          <n-button size="small" @click="openScopeModal">选择模型</n-button>
          <n-button size="small" type="primary" :loading="syncing" @click="syncNow">立即同步</n-button>
        </n-space>
      </div>
    </n-card>

    <!-- Model Pricing Table Card -->
    <n-card size="small">
      <template #header>
        <div style="display: flex; align-items: center; justify-content: space-between; gap: 12px; flex-wrap: wrap">
          <n-space align="center" size="small">
            <span style="font-weight: 600">模型定价 · {{ modelList.length }}</span>
            <n-text depth="3" style="font-size: 12px">USD / 每百万 Tokens</n-text>
          </n-space>
          <n-space align="center" size="small">
            <n-input
              v-model:value="searchQuery"
              size="small"
              clearable
              placeholder="搜索模型 ID 或名称"
              style="width: 220px"
            />
            <n-button size="small" @click="openImportModal">从 models.dev 导入</n-button>
            <n-button size="small" type="primary" @click="openEditModal(null)">+ 新增定价</n-button>
          </n-space>
        </div>
      </template>

      <n-data-table
        :columns="columns"
        :data="filteredModels"
        :loading="loading"
        :row-key="(r: any) => r.id"
        :pagination="{ pageSize: 20 }"
        :scroll-x="840"
        size="small"
      />
    </n-card>

    <!-- Sync Scope Modal -->
    <n-modal v-model:show="scopeModalOpen" preset="card" title="选择同步模型范围" style="width: 540px">
      <n-form label-placement="top" size="small">
        <n-form-item label="同步范围">
          <n-radio-group v-model:value="scopeDraft">
            <n-space vertical>
              <n-radio value="common">含常用模型（Anthropic, OpenAI, Google, DeepSeek, xAI, Mistral, Alibaba, ZhipuAI, MoonshotAI, MiniMax）</n-radio>
              <n-radio value="all">全部 models.dev 模型</n-radio>
              <n-radio value="custom">自定义选择厂商</n-radio>
            </n-space>
          </n-radio-group>
        </n-form-item>
        <n-form-item v-if="scopeDraft === 'custom'" label="选择厂商">
          <n-select
            v-model:value="selectedProvidersDraft"
            multiple
            filterable
            clearable
            :loading="catalogLoading"
            :options="providerSelectOptions"
            placeholder="请选择要同步的厂商"
          />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="scopeModalOpen = false">取消</n-button>
          <n-button size="small" :loading="savingSettings" @click="saveScope(false)">仅保存</n-button>
          <n-button size="small" type="primary" :loading="syncing" @click="saveScope(true)">保存并立即同步</n-button>
        </n-space>
      </template>
    </n-modal>

    <!-- Import from models.dev Modal -->
    <n-modal v-model:show="importModalOpen" preset="card" title="从 models.dev 导入模型定价" style="width: 780px">
      <n-space style="margin-bottom: 10px" align="center">
        <n-input
          v-model:value="importSearch"
          size="small"
          clearable
          placeholder="搜索模型 ID 或名称"
          style="width: 240px"
        />
        <n-select
          v-model:value="importProvider"
          size="small"
          clearable
          filterable
          placeholder="按厂商筛选"
          :options="providerSelectOptions"
          style="width: 200px"
        />
        <n-text depth="3" style="font-size: 12px">已选 {{ importCheckedKeys.length }} 项</n-text>
      </n-space>
      <n-data-table
        v-model:checked-row-keys="importCheckedKeys"
        :columns="importColumns"
        :data="filteredCatalogModels"
        :loading="catalogLoading"
        :row-key="(r: any) => r.id"
        :max-height="360"
        :pagination="{ pageSize: 50 }"
        size="small"
      />
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="importModalOpen = false">取消</n-button>
          <n-button
            size="small"
            type="primary"
            :disabled="importCheckedKeys.length === 0"
            :loading="importing"
            @click="confirmImport"
          >
            导入选中模型 ({{ importCheckedKeys.length }})
          </n-button>
        </n-space>
      </template>
    </n-modal>

    <!-- Add / Edit Model Pricing Modal -->
    <n-modal v-model:show="editModalOpen" preset="card" :title="editingExisting ? '编辑模型定价' : '新增模型定价'" style="width: 500px">
      <n-form label-placement="left" label-width="130" size="small">
        <n-form-item label="模型 ID" required>
          <n-input v-model:value="editForm.id" :disabled="editingExisting" placeholder="如 claude-3-5-sonnet-20241022" />
        </n-form-item>
        <n-form-item label="显示名称">
          <n-input v-model:value="editForm.name" placeholder="如 Claude 3.5 Sonnet" />
        </n-form-item>
        <n-form-item label="厂商 (可选)">
          <n-input v-model:value="editForm.provider" placeholder="如 anthropic / openai / deepseek" />
        </n-form-item>
        <n-form-item label="输入 ($ / 1M)">
          <n-input-number v-model:value="editForm.input" :min="0" :precision="4" :step="0.1" style="width: 100%" />
        </n-form-item>
        <n-form-item label="输出 ($ / 1M)">
          <n-input-number v-model:value="editForm.output" :min="0" :precision="4" :step="0.1" style="width: 100%" />
        </n-form-item>
        <n-form-item label="缓存命中 ($ / 1M)">
          <n-input-number v-model:value="editForm.cache_read" :min="0" :precision="4" :step="0.01" style="width: 100%" />
        </n-form-item>
        <n-form-item label="缓存写入 ($ / 1M)">
          <n-input-number v-model:value="editForm.cache_write" :min="0" :precision="4" :step="0.1" style="width: 100%" />
        </n-form-item>
      </n-form>
      <template #footer>
        <n-space justify="end">
          <n-button size="small" @click="editModalOpen = false">取消</n-button>
          <n-button size="small" type="primary" :loading="savingModel" @click="saveModel">保存</n-button>
        </n-space>
      </template>
    </n-modal>
  </div>
</template>

<script setup lang="ts">
import { computed, h, onMounted, ref } from 'vue'
import {
  NButton,
  NCard,
  NDataTable,
  NForm,
  NFormItem,
  NInput,
  NInputNumber,
  NModal,
  NPopconfirm,
  NRadio,
  NRadioGroup,
  NSelect,
  NSpace,
  NSwitch,
  NTag,
  NText,
  NTooltip,
  useMessage,
} from 'naive-ui'
import { apiFetch } from '../api/client'

const message = useMessage()

const loading = ref(false)
const syncing = ref(false)
const savingSettings = ref(false)
const savingModel = ref(false)
const importing = ref(false)
const catalogLoading = ref(false)

const pricingState = ref<any>({
  sync_enabled: false,
  sync_scope: 'common',
  selected_providers: [],
  last_synced_at: null,
  models: {},
  common_providers: [],
})

const searchQuery = ref('')

// Scope modal
const scopeModalOpen = ref(false)
const scopeDraft = ref<'common' | 'all' | 'custom'>('common')
const selectedProvidersDraft = ref<string[]>([])

// Catalog / Import modal
const catalogProviders = ref<any[]>([])
const catalogModels = ref<any[]>([])
const importModalOpen = ref(false)
const importSearch = ref('')
const importProvider = ref<string | null>(null)
const importCheckedKeys = ref<string[]>([])

// Add / Edit modal
const editModalOpen = ref(false)
const editingExisting = ref(false)
const editForm = ref({
  id: '',
  name: '',
  provider: '',
  input: 0,
  output: 0,
  cache_read: 0,
  cache_write: 0,
})

const modelList = computed<any[]>(() => {
  const raw = pricingState.value.models || {}
  return Object.values(raw).sort((a: any, b: any) =>
    String(a.name || a.id).localeCompare(String(b.name || b.id)),
  )
})

const filteredModels = computed(() => {
  const q = searchQuery.value.trim().toLowerCase()
  if (!q) return modelList.value
  return modelList.value.filter(
    (m: any) =>
      String(m.id || '').toLowerCase().includes(q) ||
      String(m.name || '').toLowerCase().includes(q) ||
      String(m.provider || '').toLowerCase().includes(q),
  )
})

const syncSubtitle = computed(() => {
  const last = pricingState.value.last_synced_at
  const timeText = last ? `上次同步 ${formatRelativeTime(last)}` : '尚未同步'
  const scope = pricingState.value.sync_scope
  const scopeText =
    scope === 'all'
      ? '全部模型'
      : scope === 'custom'
        ? `已选 ${(pricingState.value.selected_providers || []).length} 个厂商`
        : '含常用模型'
  return `${timeText} · ${scopeText}`
})

const providerSelectOptions = computed(() =>
  catalogProviders.value.map((p: any) => ({
    label: `${p.name} (${p.id} · ${p.model_count})`,
    value: p.id,
  })),
)

const filteredCatalogModels = computed(() => {
  const q = importSearch.value.trim().toLowerCase()
  const prov = importProvider.value
  return catalogModels.value.filter((m: any) => {
    if (prov && m.provider !== prov) return false
    if (!q) return true
    return (
      String(m.id || '').toLowerCase().includes(q) ||
      String(m.name || '').toLowerCase().includes(q) ||
      String(m.provider || '').toLowerCase().includes(q)
    )
  })
})

function formatRelativeTime(isoStr: string): string {
  const ts = Date.parse(isoStr)
  if (Number.isNaN(ts)) return isoStr
  const diffSec = Math.max(0, Math.floor((Date.now() - ts) / 1000))
  if (diffSec < 60) return '刚刚'
  if (diffSec < 3600) return `${Math.floor(diffSec / 60)} 分钟前`
  if (diffSec < 86400) return `${Math.floor(diffSec / 3600)} 小时前`
  return `${Math.floor(diffSec / 86400)} 天前`
}

function formatUsdPrice(val: any): string {
  const num = Number(val || 0)
  if (!Number.isFinite(num) || num <= 0) return '-'
  if (num < 0.01) return `$${num.toFixed(4).replace(/0+$/, '').replace(/\.$/, '')}`
  const fixed4 = num.toFixed(4)
  if (!fixed4.endsWith('00')) return `$${fixed4.replace(/0+$/, '')}`
  return `$${num.toFixed(2)}`
}

async function loadPricing() {
  loading.value = true
  try {
    pricingState.value = await apiFetch('/api/pricing')
  } catch (e: any) {
    message.error(e.message || '加载模型定价失败')
  } finally {
    loading.value = false
  }
}

async function ensureCatalogLoaded() {
  if (catalogModels.value.length > 0) return
  catalogLoading.value = true
  try {
    const res = await apiFetch('/api/pricing/catalog')
    catalogProviders.value = res.providers || []
    catalogModels.value = res.models || []
  } catch (e: any) {
    message.error(e.message || '加载 models.dev 目录失败')
  } finally {
    catalogLoading.value = false
  }
}

async function onToggleSync(val: boolean) {
  savingSettings.value = true
  try {
    pricingState.value = await apiFetch('/api/pricing/settings', {
      method: 'PATCH',
      body: JSON.stringify({ sync_enabled: val }),
    })
    message.success(val ? '已开启 models.dev 同步' : '已关闭 models.dev 同步')
  } catch (e: any) {
    pricingState.value.sync_enabled = !val
    message.error(e.message || '更新同步开关失败')
  } finally {
    savingSettings.value = false
  }
}

async function syncNow() {
  syncing.value = true
  try {
    const res = await apiFetch('/api/pricing/sync', {
      method: 'POST',
      body: JSON.stringify({}),
    })
    pricingState.value = res
    message.success(`同步完成：新增 ${res.added}，更新 ${res.updated}（共 ${res.total} 个模型）`)
  } catch (e: any) {
    message.error(e.message || '同步 models.dev 失败')
  } finally {
    syncing.value = false
  }
}

async function openScopeModal() {
  scopeDraft.value = pricingState.value.sync_scope || 'common'
  selectedProvidersDraft.value = [...(pricingState.value.selected_providers || [])]
  scopeModalOpen.value = true
  await ensureCatalogLoaded()
}

async function saveScope(andSync: boolean) {
  if (andSync) syncing.value = true
  else savingSettings.value = true
  try {
    if (andSync) {
      const res = await apiFetch('/api/pricing/sync', {
        method: 'POST',
        body: JSON.stringify({
          sync_scope: scopeDraft.value,
          selected_providers: selectedProvidersDraft.value,
        }),
      })
      pricingState.value = res
      message.success(`已保存并同步：新增 ${res.added}，更新 ${res.updated}（共 ${res.total} 个模型）`)
    } else {
      pricingState.value = await apiFetch('/api/pricing/settings', {
        method: 'PATCH',
        body: JSON.stringify({
          sync_scope: scopeDraft.value,
          selected_providers: selectedProvidersDraft.value,
        }),
      })
      message.success('已保存同步范围')
    }
    scopeModalOpen.value = false
  } catch (e: any) {
    message.error(e.message || '保存同步范围失败')
  } finally {
    syncing.value = false
    savingSettings.value = false
  }
}

async function openImportModal() {
  importCheckedKeys.value = []
  importSearch.value = ''
  importProvider.value = null
  importModalOpen.value = true
  await ensureCatalogLoaded()
}

async function confirmImport() {
  const keySet = new Set(importCheckedKeys.value)
  const items = catalogModels.value.filter((m: any) => keySet.has(m.id))
  if (items.length === 0) return
  importing.value = true
  try {
    const res = await apiFetch('/api/pricing/import', {
      method: 'POST',
      body: JSON.stringify({ models: items }),
    })
    pricingState.value = res
    importModalOpen.value = false
    message.success(`已导入 ${res.imported} 个模型定价`)
  } catch (e: any) {
    message.error(e.message || '导入失败')
  } finally {
    importing.value = false
  }
}

function openEditModal(row: any | null) {
  if (row) {
    editingExisting.value = true
    editForm.value = {
      id: row.id,
      name: row.name || '',
      provider: row.provider || '',
      input: Number(row.input || 0),
      output: Number(row.output || 0),
      cache_read: Number(row.cache_read || 0),
      cache_write: Number(row.cache_write || 0),
    }
  } else {
    editingExisting.value = false
    editForm.value = {
      id: '',
      name: '',
      provider: '',
      input: 0,
      output: 0,
      cache_read: 0,
      cache_write: 0,
    }
  }
  editModalOpen.value = true
}

async function saveModel() {
  if (!editForm.value.id.trim()) {
    message.warning('请输入模型 ID')
    return
  }
  savingModel.value = true
  try {
    pricingState.value = await apiFetch('/api/pricing/models', {
      method: 'POST',
      body: JSON.stringify({
        ...editForm.value,
        id: editForm.value.id.trim(),
        name: editForm.value.name.trim() || editForm.value.id.trim(),
        provider: editForm.value.provider.trim(),
        source: 'custom',
      }),
    })
    editModalOpen.value = false
    message.success('模型定价已保存')
  } catch (e: any) {
    message.error(e.message || '保存失败')
  } finally {
    savingModel.value = false
  }
}

async function deleteModel(modelId: string) {
  try {
    pricingState.value = await apiFetch(`/api/pricing/models?id=${encodeURIComponent(modelId)}`, {
      method: 'DELETE',
    })
    message.success(`已删除模型定价：${modelId}`)
  } catch (e: any) {
    message.error(e.message || '删除失败')
  }
}

const columns = [
  {
    title: '模型',
    key: 'model',
    minWidth: 280,
    render: (r: any) =>
      h('div', { style: 'display: flex; align-items: center; gap: 8px; flex-wrap: wrap' }, [
        h('span', { style: 'font-weight: 500' }, r.name || r.id),
        h('code', { style: 'font-size: 12px; color: #888' }, r.id),
        r.source === 'custom' ? h(NTag, { size: 'tiny', type: 'info' }, { default: () => '自定义' }) : null,
      ]),
  },
  {
    title: '输入',
    key: 'input',
    width: 110,
    render: (r: any) => formatUsdPrice(r.input),
  },
  {
    title: '输出',
    key: 'output',
    width: 110,
    render: (r: any) => formatUsdPrice(r.output),
  },
  {
    title: '缓存命中',
    key: 'cache_read',
    width: 110,
    render: (r: any) => formatUsdPrice(r.cache_read),
  },
  {
    title: '缓存写入',
    key: 'cache_write',
    width: 110,
    render: (r: any) => formatUsdPrice(r.cache_write),
  },
  {
    title: '操作',
    key: 'actions',
    width: 120,
    render: (r: any) =>
      h(NSpace, { size: 'small' }, () => [
        h(
          NButton,
          { size: 'tiny', quaternary: true, onClick: () => openEditModal(r) },
          { default: () => '编辑' },
        ),
        h(
          NPopconfirm,
          { onPositiveClick: () => deleteModel(r.id) },
          {
            trigger: () => h(NButton, { size: 'tiny', quaternary: true, type: 'error' }, { default: () => '删除' }),
            default: () => `确认删除 ${r.id} 的定价？`,
          },
        ),
      ]),
  },
]

const importColumns = [
  { type: 'selection' as const },
  {
    title: '模型',
    key: 'id',
    minWidth: 240,
    render: (r: any) =>
      h('div', { style: 'display: flex; align-items: center; gap: 6px; flex-wrap: wrap' }, [
        h('span', { style: 'font-weight: 500' }, r.name || r.id),
        h('code', { style: 'font-size: 12px; color: #888' }, r.id),
      ]),
  },
  { title: '厂商', key: 'provider', width: 110 },
  { title: '输入', key: 'input', width: 85, render: (r: any) => formatUsdPrice(r.input) },
  { title: '输出', key: 'output', width: 85, render: (r: any) => formatUsdPrice(r.output) },
  { title: '缓存命中', key: 'cache_read', width: 85, render: (r: any) => formatUsdPrice(r.cache_read) },
  { title: '缓存写入', key: 'cache_write', width: 85, render: (r: any) => formatUsdPrice(r.cache_write) },
]

onMounted(() => {
  loadPricing()
})
</script>

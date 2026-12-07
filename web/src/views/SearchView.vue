<template>
  <div class="page-wrap page-shell">
    <div class="page-header">
      <div style="display: flex; align-items: baseline; gap: 10px">
        <h2 style="margin: 0">检索链路</h2>
        <span style="font-size: 12px; color: #666">支持关键词、正则与代码符号检索，查看命中文件、内容切片与关联扩散</span>
      </div>
      <div style="display: flex; align-items: center; gap: 8px; font-size: 12px; color: #666">
        <span v-if="generationId !== null">index gen {{ generationId }}</span>
      </div>
    </div>

    <n-card size="small" style="flex: 0 0 auto; margin-bottom: 10px">
      <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center">
        <n-input
          v-model:value="query"
          placeholder="输入检索关键词或正则（如：KBError、run_pipeline、sync_chunk）..."
          clearable
          style="flex: 1 1 280px"
          @keyup.enter="runSearch"
        />
        <n-select
          v-model:value="categoryFilter"
          placeholder="全部大类"
          clearable
          :options="categoryOptions"
          style="width: 145px"
        />
        <n-input
          v-model:value="tagsFilter"
          placeholder="标签过滤（逗号分隔）"
          clearable
          style="width: 185px"
          @keyup.enter="runSearch"
        />
        <n-checkbox v-model:checked="regexMode">正则</n-checkbox>
        <n-checkbox v-model:checked="includeSymbols">含代码符号</n-checkbox>
        <n-button type="primary" :loading="searching" @click="runSearch">执行检索</n-button>
      </div>
    </n-card>

    <n-alert
      v-if="degradedSources.length"
      type="warning"
      size="small"
      style="flex: 0 0 auto; margin-bottom: 10px"
    >
      存在降级数据源（检索结果可能不完整）：
      <span v-for="(ds, idx) in degradedSources" :key="ds.source_id">
        {{ idx > 0 ? '、' : '' }}<code>{{ ds.source_id }}</code>({{ ds.reason || ds.status }})
      </span>
    </n-alert>

    <div class="chain-bar" style="flex: 0 0 auto">
      <span class="chain-step" :class="{ active: hasSearched }">
        检索命中（{{ hits.length }} 条）
      </span>
      <span class="chain-arrow">→</span>
      <span class="chain-step" :class="{ active: Boolean(activeDocId) }">
        文件切片（{{ fetchData ? `${fetchData.file} L${fetchData.start_line}-${fetchData.end_line}` : '未选择' }}）
      </span>
      <span class="chain-arrow">→</span>
      <span class="chain-step" :class="{ active: Boolean(expandData) }">
        关联扩散（{{ expandData ? `${expandData.explicit_relations?.length || 0} 条关联` : '未加载' }}）
      </span>
      <template v-if="trail.length > 0">
        <span style="margin-left: 8px; color: #888; font-size: 12px">访问轨迹：</span>
        <span v-for="(hop, idx) in trail" :key="`${hop.docId}-${idx}`" style="display: inline-flex; align-items: center; gap: 4px">
          <span v-if="idx > 0" style="color: #999">›</span>
          <n-button
            size="tiny"
            :type="idx === trail.length - 1 ? 'primary' : 'default'"
            secondary
            @click="jumpTrail(idx)"
          >
            {{ hop.label }}
          </n-button>
        </span>
      </template>
    </div>

    <div class="split-body" style="flex: 1; min-height: 0">
      <n-card
        size="small"
        title="命中文件与片段"
        class="pane-card"
        style="flex: 0 0 42%; min-width: 320px"
        content-style="flex: 1; min-height: 0; overflow-y: auto; padding: 10px"
      >
        <template #header-extra>
          <span style="font-size: 12px; color: #666">{{ totalHits }} 命中</span>
        </template>

        <n-empty v-if="!hasSearched" description="输入关键词并点击「执行检索」" />
        <n-empty v-else-if="hits.length === 0" description="未命中任何文档" />
        <div v-else style="display: flex; flex-direction: column; gap: 8px">
          <div
            v-for="hit in hits"
            :key="`${hit.doc_id}:${hit.line_start}:${hit.line_end}`"
            class="hit-card"
            :class="{ selected: activeHitKey === `${hit.doc_id}:${hit.line_start}` }"
            @click="selectHit(hit)"
          >
            <div style="display: flex; justify-content: space-between; align-items: flex-start; gap: 8px">
              <div style="font-weight: 600; font-size: 13px; color: #1f2d26">{{ hit.title || hit.doc_id }}</div>
              <n-tag size="tiny" type="info" :bordered="false">{{ hit.category }}/{{ hit.scenario }}</n-tag>
            </div>
            <div style="font-size: 11px; color: #5b6760; margin-top: 2px; word-break: break-all">
              <code>{{ hit.source_path || hit.doc_id }}</code>
              <span v-if="hit.line_start"> · L{{ hit.line_start }}-{{ hit.line_end }}</span>
              <span v-if="hit.section"> · {{ hit.section }}</span>
            </div>
            <pre v-if="hit.snippet" class="hit-snippet">{{ hit.snippet }}</pre>
            <div v-if="(hit.tags || []).length || (hit.symbols || []).length" style="display: flex; flex-wrap: wrap; gap: 4px; margin-top: 6px">
              <n-tag v-for="t in (hit.tags || []).slice(0, 5)" :key="t" size="tiny" :bordered="false">{{ t }}</n-tag>
              <n-tag v-for="s in (hit.symbols || []).slice(0, 4)" :key="s.symbol_id || s.name" size="tiny" type="success" :bordered="false">
                {{ s.kind }}: {{ s.name }}
              </n-tag>
            </div>
          </div>
        </div>
      </n-card>

      <n-card
        size="small"
        class="pane-card"
        style="flex: 1; min-width: 0"
        content-style="flex: 1; min-height: 0; display: flex; flex-direction: column; padding: 10px"
      >
        <template #header>
          <div style="display: flex; align-items: center; gap: 8px; flex-wrap: wrap; min-width: 0">
            <span style="overflow: hidden; text-overflow: ellipsis; white-space: nowrap; max-width: 100%">
              {{ activeDocId ? `文档详情：${activeDocId}` : '内容与关联' }}
            </span>
            <n-button
              v-if="activeDocId"
              size="tiny"
              quaternary
              type="primary"
              @click="router.push(`/docs/${encodeURIComponent(activeDocId)}`)"
            >
              打开文档详情 ↗
            </n-button>
          </div>
        </template>

        <n-empty v-if="!activeDocId" description="选择左侧任意命中文档，查看具体文件内容与关联扩散" />

        <n-tabs v-else v-model:value="detailTab" type="line" style="flex: 1; min-height: 0; display: flex; flex-direction: column">
          <n-tab-pane name="fetch" tab="文件内容" style="flex: 1; min-height: 0; display: flex; flex-direction: column">
            <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 8px">
              <n-radio-group v-model:value="fetchFile" size="small" @update:value="() => loadFetch()">
                <n-radio-button value="doc.md">doc.md</n-radio-button>
                <n-radio-button value="raw">raw 原文件</n-radio-button>
                <n-radio-button value="extraction.md">extraction.md</n-radio-button>
              </n-radio-group>
              <n-input
                v-model:value="fetchLines"
                size="small"
                placeholder="行范围（如 1-60，留空为全文）"
                clearable
                style="width: 210px"
                @keyup.enter="loadFetch"
              />
              <n-button size="small" :loading="loadingFetch" @click="loadFetch">读取</n-button>
              <n-button v-if="fetchLines" size="small" quaternary @click="fetchFullFile">查看全文</n-button>
            </div>

            <n-alert v-if="fetchError" type="error" size="small" style="margin-bottom: 8px">{{ fetchError }}</n-alert>

            <div v-if="fetchData" style="font-size: 12px; color: #5b6760; margin-bottom: 6px; display: flex; gap: 12px; flex-wrap: wrap">
              <span>文件：<code>{{ fetchData.file }}</code> ({{ fetchData.origin }})</span>
              <span>来源：<code>{{ fetchData.raw_path || fetchData.path || '-' }}</code></span>
              <span>行范围：<code>L{{ fetchData.start_line }}-{{ fetchData.end_line }}</code></span>
              <span>版本：rev {{ fetchData.revision }}</span>
            </div>

            <div class="code-viewer">
              <div v-for="ln in numberedLines" :key="ln.num" class="code-line">
                <span class="line-no">{{ ln.num }}</span>
                <span class="line-text">{{ ln.text }}</span>
              </div>
            </div>
          </n-tab-pane>

          <n-tab-pane name="expand" tab="关联与 CodeGraph" style="flex: 1; min-height: 0; overflow-y: auto">
            <div style="display: flex; gap: 8px; flex-wrap: wrap; align-items: center; margin-bottom: 10px">
              <span style="font-size: 12px; color: #555">扩散深度：</span>
              <n-radio-group v-model:value="expandDepth" size="small" @update:value="loadExpand">
                <n-radio-button :value="1">1 跳</n-radio-button>
                <n-radio-button :value="2">2 跳</n-radio-button>
              </n-radio-group>
              <span style="font-size: 12px; color: #555">方向：</span>
              <n-radio-group v-model:value="expandDirection" size="small" @update:value="loadExpand">
                <n-radio-button value="both">双向</n-radio-button>
                <n-radio-button value="out">出边</n-radio-button>
                <n-radio-button value="in">入边</n-radio-button>
              </n-radio-group>
            </div>

            <n-alert v-if="expandError" type="warning" size="small" style="margin-bottom: 8px">{{ expandError }}</n-alert>

            <div v-if="expandData">
              <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">
                关联文档（{{ (expandData.explicit_relations || []).length }}）
              </div>
              <n-empty v-if="!(expandData.explicit_relations || []).length" description="当前文档无有效关联边" />
              <div v-else style="display: flex; flex-direction: column; gap: 6px; margin-bottom: 14px">
                <div
                  v-for="rel in expandData.explicit_relations"
                  :key="rel.edge_id || `${rel.direction}-${rel.relation_type}-${rel.target_doc_id}`"
                  class="rel-card"
                >
                  <div style="display: flex; justify-content: space-between; align-items: center; gap: 8px; flex-wrap: wrap">
                    <div style="display: flex; align-items: center; gap: 6px; flex-wrap: wrap">
                      <n-tag v-if="rel.hop" size="tiny" type="success" :bordered="false">{{ rel.hop }}跳</n-tag>
                      <n-tag size="tiny" :type="rel.direction === 'out' ? 'info' : 'warning'" :bordered="false">
                        {{ rel.direction === 'out' ? '出边 →' : '入边 ←' }}
                      </n-tag>
                      <n-tag size="tiny" :bordered="false">{{ rel.relation_type }}</n-tag>
                      <span style="font-weight: 600; font-size: 13px">{{ rel.title || rel.target_doc_id }}</span>
                    </div>
                    <div style="display: flex; gap: 6px">
                      <n-button size="tiny" type="primary" secondary @click="followRelation(rel)">
                        继续追踪 →
                      </n-button>
                      <n-button size="tiny" quaternary @click="router.push(`/docs/${encodeURIComponent(rel.target_doc_id)}`)">
                        详情
                      </n-button>
                    </div>
                  </div>
                  <div style="font-size: 11px; color: #5b6760; margin-top: 3px">
                    <code>{{ rel.target_doc_id }}</code>
                    <span> · {{ rel.category }}</span>
                    <span> · 来源: {{ (rel.origins || [rel.relation_origin]).join(', ') }}</span>
                    <span> · 状态: {{ rel.effective_state || rel.review_state }}</span>
                  </div>
                </div>
              </div>
            </div>

            <div v-if="expandData && (expandData.shared_entity_candidates || []).length" style="margin-bottom: 14px">
              <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">
                共享实体候选（{{ expandData.shared_entity_candidates.length }}）
              </div>
              <div style="display: flex; flex-wrap: wrap; gap: 6px">
                <n-tag
                  v-for="cand in expandData.shared_entity_candidates"
                  :key="`${cand.entity}-${cand.target_doc_id}`"
                  size="small"
                  :bordered="false"
                  style="cursor: pointer"
                  @click="followRelation(cand)"
                >
                  {{ cand.entity }} → {{ cand.title || cand.target_doc_id }}
                </n-tag>
              </div>
            </div>

            <div v-if="codegraphData && ((codegraphData.symbols || []).length || (codegraphData.edges || []).length)">
              <div style="font-weight: 600; font-size: 13px; margin-bottom: 6px">
                CodeGraph 符号（{{ (codegraphData.symbols || []).length }}）与调用边（{{ (codegraphData.edges || []).length }}）
              </div>
              <div style="display: flex; flex-wrap: wrap; gap: 6px; margin-bottom: 10px">
                <n-tag
                  v-for="sym in (codegraphData.symbols || []).slice(0, 30)"
                  :key="sym.symbol_id"
                  size="small"
                  :bordered="false"
                  style="cursor: pointer"
                  @click="jumpToRawLines(sym.start_line, sym.end_line)"
                >
                  {{ sym.kind }} {{ sym.name }} (L{{ sym.start_line }}-{{ sym.end_line }})
                </n-tag>
              </div>
            </div>
          </n-tab-pane>
        </n-tabs>
      </n-card>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, onMounted, ref } from 'vue'
import { useRouter } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NEmpty,
  NInput,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NTabPane,
  NTabs,
  NTag,
} from 'naive-ui'
import { apiFetch } from '../api/client'

interface TrailHop {
  docId: string
  label: string
  lines: string
}

const router = useRouter()

const query = ref('')
const categoryFilter = ref<string | null>(null)
const tagsFilter = ref('')
const regexMode = ref(false)
const includeSymbols = ref(true)

const searching = ref(false)
const hasSearched = ref(false)
const generationId = ref<number | null>(null)
const degradedSources = ref<any[]>([])
const hits = ref<any[]>([])
const totalHits = ref(0)
const categoryOptions = ref<{ label: string; value: string }[]>([])

const activeDocId = ref('')
const activeHitKey = ref('')
const detailTab = ref<'fetch' | 'expand'>('fetch')
const trail = ref<TrailHop[]>([])

const fetchFile = ref<'doc.md' | 'raw' | 'extraction.md'>('doc.md')
const fetchLines = ref('')
const loadingFetch = ref(false)
const fetchData = ref<any>(null)
const fetchError = ref('')

const expandDepth = ref<1 | 2>(1)
const expandDirection = ref<'both' | 'out' | 'in'>('both')
const expandData = ref<any>(null)
const expandError = ref('')
const codegraphData = ref<any>(null)

const numberedLines = computed(() => {
  const content = String(fetchData.value?.content ?? '')
  if (!content) return []
  const start = Math.max(1, Number(fetchData.value?.start_line) || 1)
  return content.split('\n').map((text, idx) => ({ num: start + idx, text }))
})

async function loadCategories() {
  try {
    const res = await apiFetch('/api/catalog?page_size=1')
    const cats = res?.taxonomy?.categories || {}
    categoryOptions.value = Object.entries(cats).map(([k, v]: [string, any]) => ({
      label: v?.label ? `${v.label} (${k})` : k,
      value: k,
    }))
  } catch {
    categoryOptions.value = []
  }
}

async function runSearch() {
  const q = query.value.trim()
  if (!q) return
  searching.value = true
  try {
    const params = new URLSearchParams({ q, limit: '30' })
    if (categoryFilter.value) params.set('category', categoryFilter.value)
    if (tagsFilter.value.trim()) params.set('tags', tagsFilter.value.trim())
    if (regexMode.value) params.set('regex', 'true')
    if (includeSymbols.value) params.set('include_symbols', 'true')
    const res = await apiFetch(`/api/search?${params.toString()}`)
    hasSearched.value = true
    generationId.value = res.generation_id ?? null
    degradedSources.value = res.degraded_sources || []
    hits.value = res.hits || []
    totalHits.value = Number(res.total_hits ?? hits.value.length)
    if (hits.value.length > 0) {
      await selectHit(hits.value[0])
    } else {
      activeDocId.value = ''
      activeHitKey.value = ''
      fetchData.value = null
      expandData.value = null
      codegraphData.value = null
      trail.value = []
    }
  } finally {
    searching.value = false
  }
}

async function selectHit(hit: any) {
  const docId = String(hit.doc_id)
  activeDocId.value = docId
  activeHitKey.value = `${docId}:${hit.line_start}`
  const lineRange = hit.line_start && hit.line_end
    ? `${Math.max(1, Number(hit.line_start) - 5)}-${Number(hit.line_end) + 15}`
    : ''
  fetchFile.value = 'doc.md'
  fetchLines.value = lineRange
  trail.value = [{ docId, label: hit.title || docId, lines: lineRange }]
  await Promise.all([loadFetch(), loadExpand(), loadCodegraph()])
}

async function loadFetch() {
  if (!activeDocId.value) return
  loadingFetch.value = true
  fetchError.value = ''
  try {
    const params = new URLSearchParams({ file: fetchFile.value })
    if (fetchLines.value.trim()) params.set('lines', fetchLines.value.trim())
    fetchData.value = await apiFetch(`/api/docs/${encodeURIComponent(activeDocId.value)}/fetch?${params.toString()}`)
  } catch (err: any) {
    fetchData.value = null
    fetchError.value = err?.message || '读取文件失败'
  } finally {
    loadingFetch.value = false
  }
}

function fetchFullFile() {
  fetchLines.value = ''
  void loadFetch()
}

async function loadExpand() {
  if (!activeDocId.value) return
  expandError.value = ''
  try {
    const params = new URLSearchParams({
      depth: String(expandDepth.value),
      direction: expandDirection.value,
      include_entity_candidates: 'true',
    })
    expandData.value = await apiFetch(`/api/docs/${encodeURIComponent(activeDocId.value)}/expand?${params.toString()}`)
  } catch (err: any) {
    expandData.value = null
    expandError.value = err?.message || '加载关联扩散失败'
  }
}

async function loadCodegraph() {
  if (!activeDocId.value) return
  try {
    codegraphData.value = await apiFetch(`/api/docs/${encodeURIComponent(activeDocId.value)}/codegraph`)
  } catch {
    codegraphData.value = null
  }
}

async function followRelation(rel: any) {
  const docId = String(rel.target_doc_id)
  activeDocId.value = docId
  fetchFile.value = 'doc.md'
  fetchLines.value = ''
  detailTab.value = 'fetch'
  trail.value = [...trail.value, { docId, label: rel.title || docId, lines: '' }]
  await Promise.all([loadFetch(), loadExpand(), loadCodegraph()])
}

async function jumpTrail(idx: number) {
  const hop = trail.value[idx]
  if (!hop) return
  trail.value = trail.value.slice(0, idx + 1)
  activeDocId.value = hop.docId
  fetchFile.value = 'doc.md'
  fetchLines.value = hop.lines
  await Promise.all([loadFetch(), loadExpand(), loadCodegraph()])
}

async function jumpToRawLines(start: number, end: number) {
  fetchFile.value = 'raw'
  fetchLines.value = `${start}-${end}`
  detailTab.value = 'fetch'
  await loadFetch()
}

onMounted(() => {
  void loadCategories()
})
</script>

<style scoped>
.chain-bar {
  display: flex;
  align-items: center;
  flex-wrap: wrap;
  gap: 8px;
  padding: 8px 12px;
  margin-bottom: 10px;
  background: #f7faf8;
  border: 1px solid #e4ece7;
  border-radius: 8px;
  font-size: 12px;
}
.chain-step {
  color: #6b7670;
  font-weight: 500;
}
.chain-step.active {
  color: #18a058;
  font-weight: 600;
}
.chain-arrow {
  color: #9aa59f;
}
.split-body {
  display: flex;
  gap: 12px;
}
.pane-card {
  display: flex;
  flex-direction: column;
  min-height: 0;
}
.hit-card {
  padding: 10px;
  border: 1px solid #e6ece8;
  border-radius: 6px;
  cursor: pointer;
  background: #fff;
  transition: border-color 0.15s, background-color 0.15s;
}
.hit-card:hover {
  border-color: #8fd1ab;
  background: #fafdfb;
}
.hit-card.selected {
  border-color: #18a058;
  background: #f2fbf5;
}
.hit-snippet {
  margin: 6px 0 0;
  padding: 6px 8px;
  background: #f6f8f7;
  border-radius: 4px;
  font-size: 11px;
  line-height: 1.45;
  white-space: pre-wrap;
  word-break: break-word;
  color: #2f3a34;
  max-height: 110px;
  overflow: hidden;
}
.rel-card {
  padding: 8px 10px;
  border: 1px solid #e6ece8;
  border-radius: 6px;
  background: #fbfdfb;
}
.code-viewer {
  flex: 1;
  min-height: 0;
  overflow: auto;
  border: 1px solid #e6ece8;
  border-radius: 6px;
  background: #fbfcfb;
  font-family: ui-monospace, SFMono-Regular, Menlo, Monaco, Consolas, monospace;
  font-size: 12px;
  line-height: 1.5;
}
.code-line {
  display: flex;
  padding: 0 8px;
}
.code-line:hover {
  background: #f0f7f2;
}
.line-no {
  flex: 0 0 44px;
  color: #8c9891;
  text-align: right;
  padding-right: 10px;
  user-select: none;
}
.line-text {
  white-space: pre;
}
</style>

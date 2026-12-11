<template>
  <div class="page-wrap graph-page">
    <div class="graph-header">
      <div class="graph-header__left">
        <n-h2 style="margin: 0">关联与图谱</n-h2>
      </div>
      <div class="graph-header__stats">
        <n-tooltip v-if="payload?.truncated" trigger="hover">
          <template #trigger>
            <n-tag type="warning" size="small" :bordered="false" style="cursor: help">
              已截断 {{ payload?.stats.node_count }}/{{ payload?.stats.total_nodes }}
            </n-tag>
          </template>
          当前上限 {{ filters.limit }} 个节点，可在工具栏调大节点上限或通过搜索/筛选缩小范围。
        </n-tooltip>
        <div class="stat-pill">
          <span>节点 <b>{{ graph.nodes.length }}</b></span>
          <span class="stat-sep">·</span>
          <span class="stat-doc">文档 {{ visibleDocCount }}</span>
          <span class="stat-sym">符号 {{ visibleSymbolCount }}</span>
          <span class="stat-sep">|</span>
          <span>关系 <b>{{ graph.edges.length }}</b></span>
        </div>
        <n-button size="small" :loading="loading" @click="load">刷新</n-button>
      </div>
    </div>

    <n-card size="small" class="graph-toolbar">
      <div class="toolbar-row">
        <n-radio-group v-model:value="filters.scope" size="small" @update:value="onScopeChange">
          <n-radio-button value="all">全部</n-radio-button>
          <n-radio-button value="docs">文档关联</n-radio-button>
          <n-radio-button value="code">代码图谱</n-radio-button>
        </n-radio-group>

        <div class="search-box">
          <n-input
            v-model:value="filters.q"
            size="small"
            clearable
            placeholder="搜索标题 / 符号 / 路径 (Enter 检索)"
            style="width: 224px"
            @keyup.enter="applySearch"
            @clear="clearSearch"
          />
          <n-button size="small" type="primary" secondary :disabled="!filters.q.trim()" @click="applySearch">
            检索
          </n-button>
        </div>

        <n-select
          v-model:value="filters.category"
          size="small"
          clearable
          :disabled="filters.scope === 'code'"
          :placeholder="filters.scope === 'code' ? '仅文档可用' : '文档分类'"
          style="width: 122px"
          :options="categoryOptions"
          @update:value="load"
        />

        <n-select
          v-model:value="filters.tags"
          size="small"
          multiple
          filterable
          tag
          clearable
          :disabled="filters.scope === 'code'"
          max-tag-count="responsive"
          :placeholder="filters.scope === 'code' ? '仅文档可用' : '标签'"
          style="min-width: 150px; flex: 1; max-width: 230px"
          :options="tagOptions"
          @update:value="load"
        />

        <n-popover v-model:show="nodeLimitPopoverOpen" trigger="click" placement="bottom" style="width: 304px">
          <template #trigger>
            <n-button size="small" secondary aria-label="调整节点上限">
              <span class="node-limit-trigger">
                <span>节点 {{ nodeLimitLabel }}</span>
                <svg
                  class="node-limit-caret"
                  :class="{ 'is-open': nodeLimitPopoverOpen }"
                  viewBox="0 0 12 12"
                  width="12"
                  height="12"
                  fill="none"
                  aria-hidden="true"
                >
                  <path
                    d="M2.75 4.5L6 7.75L9.25 4.5"
                    stroke="currentColor"
                    stroke-width="1.5"
                    stroke-linecap="round"
                    stroke-linejoin="round"
                  />
                </svg>
              </span>
            </n-button>
          </template>
          <div class="node-limit-popover">
            <div class="node-limit-popover__head">
              <span class="node-limit-popover__title">节点上限</span>
              <span v-if="payload?.stats.total_nodes != null" class="node-limit-popover__count">
                共 {{ payload.stats.total_nodes.toLocaleString() }} 个
              </span>
            </div>
            <div class="node-limit-presets" role="radiogroup" aria-label="节点上限预设">
              <button
                v-for="preset in nodeLimitPresets"
                :key="preset.value"
                type="button"
                role="radio"
                :aria-checked="filters.limit === preset.value"
                class="node-limit-preset"
                :class="{ 'is-active': filters.limit === preset.value }"
                @click="applyNodeLimit(preset.value)"
              >
                {{ preset.label }}
              </button>
            </div>
          </div>
        </n-popover>

        <n-button
          size="small"
          :type="hideIsolated ? 'primary' : 'default'"
          :secondary="hideIsolated"
          @click="hideIsolated = !hideIsolated"
        >
          {{ hideIsolated ? '已隐藏孤立点' : '隐藏孤立点' }}
        </n-button>

        <n-popover trigger="click" placement="bottom-end" style="max-width: 320px">
          <template #trigger>
            <n-button size="small" secondary>
              关系类型 {{ enabledTypes.length }}/{{ typeOptions.length }}
            </n-button>
          </template>
          <div class="type-popover">
            <div class="type-popover__head">
              <span>显示的关系</span>
              <n-button text size="tiny" type="primary" @click="resetTypes">全选</n-button>
            </div>
            <n-checkbox-group v-model:value="enabledTypes">
              <div class="type-option-list">
                <n-checkbox v-for="option in typeOptions" :key="option.type" :value="option.type">
                  <span class="type-option">
                    <span class="legend-dot" :style="{ background: option.color }" />
                    <span>{{ option.label }}</span>
                    <span class="muted">{{ option.count }}</span>
                  </span>
                </n-checkbox>
              </div>
            </n-checkbox-group>
          </div>
        </n-popover>
      </div>
    </n-card>

    <n-alert v-if="loadError" type="error" :show-icon="true" closable style="flex: 0 0 auto" @close="loadError = ''">
      {{ loadError }}
    </n-alert>
    <n-alert v-if="payload?.warnings?.length" type="warning" :show-icon="true" style="flex: 0 0 auto">
      {{ payload.warnings.join('；') }}
    </n-alert>

    <div class="graph-body">
      <div class="graph-stage">
        <GraphCanvas
          v-if="canvasMounted"
          ref="canvasRef"
          :nodes="graph.nodes"
          :edges="graph.edges"
          :fit-request="fitRequest"
          :selected-id="selectedId"
          :highlight-ids="localMatchIds"
          @select="selectNode"
          @focus="focusNode"
          @zoom-change="onZoomChange"
          @layout-state="onLayoutState"
        />

        <div class="graph-overlay graph-hint">
          <template v-if="focusId && focusedNode">
            <span class="focus-badge">聚焦</span>
            <strong class="focus-name">{{ focusedNode.label }}</strong>
            <n-radio-group v-model:value="focusDepth" size="small" class="focus-depth">
              <n-radio-button :value="1">1跳</n-radio-button>
              <n-radio-button :value="2">2跳</n-radio-button>
            </n-radio-group>
            <n-button text size="tiny" type="primary" @click="clearFocus">退出 (Esc)</n-button>
          </template>
          <template v-else-if="localMatchIds.length > 0">
            <span>高亮匹配 <b>{{ localMatchIds.length }}</b> 个节点</span>
            <n-button text size="tiny" type="primary" @click="jumpToFirstMatch">定位</n-button>
          </template>
          <template v-else>滚轮缩放 · 拖拽平移 · 点击查看详情 · 双击聚焦</template>
        </div>

        <div class="graph-overlay graph-actions">
          <div v-if="layoutSettling" class="layout-status">
            <span class="layout-status__dot" :class="{ 'is-paused': layoutPaused }" />
            <span class="layout-status__text">{{ layoutPaused ? '布局已暂停' : '布局计算中…' }}</span>
            <button type="button" class="hud-btn" @click="toggleLayoutPause">
              {{ layoutPaused ? '继续' : '暂停' }}
            </button>
          </div>
          <div class="zoom-group">
            <button type="button" class="hud-btn" title="缩小" @click="zoomOut">−</button>
            <span class="zoom-label">{{ Math.round(zoomLevel * 100) }}%</span>
            <button type="button" class="hud-btn" title="放大" @click="zoomIn">+</button>
          </div>
          <button type="button" class="hud-btn" @click="fitView">适应视图</button>
          <button type="button" class="hud-btn" @click="relayout">重新布局</button>
        </div>

        <div v-if="visibleGroups.length > 0" class="graph-overlay graph-legend">
          <button
            v-for="item in visibleGroups"
            :key="item.key"
            type="button"
            class="legend-chip"
            :class="{ 'is-off': hiddenGroups.includes(item.key) }"
            :title="`点击${hiddenGroups.includes(item.key) ? '显示' : '隐藏'}「${item.label}」`"
            @click="toggleGroup(item.key)"
          >
            <span
              :class="item.kind === 'doc' ? 'legend-square' : 'legend-dot'"
              :style="{ background: item.color }"
            />
            <span class="legend-name">{{ item.label }}</span>
            <span class="legend-count">{{ item.count }}</span>
          </button>
          <button
            v-if="hiddenGroups.length > 0"
            type="button"
            class="legend-reset"
            @click="hiddenGroups = []"
          >
            显示全部
          </button>
        </div>

        <div v-if="loading" class="graph-loading">
          <n-spin size="large" />
        </div>

        <div v-if="!loading && graph.nodes.length === 0" class="graph-empty">
          <n-empty :description="emptyText" />
        </div>

        <div v-else-if="!loading && graph.edges.length === 0" class="graph-notice">
          当前范围只有孤立节点，未发现关联边。
        </div>
      </div>

      <aside v-if="selectedNode" class="graph-panel">
        <div class="panel-head">
          <div class="panel-head__main">
            <n-tag
              size="tiny"
              :bordered="false"
              :color="{ color: selectedColor, textColor: '#ffffff' }"
            >
              {{ selectedNode.kind === 'doc' ? '文档' : '代码符号' }} · {{ groupLabel(selectedNode.kind, selectedNode.group) }}
            </n-tag>
            <h3 class="panel-title">{{ selectedNode.label }}</h3>
            <div class="panel-sub-row">
              <span class="panel-sub">{{ selectedNode.kind === 'doc' ? selectedNode.meta.doc_id : selectedNode.meta.qualified_name }}</span>
              <button
                type="button"
                class="copy-btn"
                title="复制标识"
                @click="copyText(selectedNode.kind === 'doc' ? selectedNode.meta.doc_id : selectedNode.meta.qualified_name)"
              >
                复制
              </button>
            </div>
          </div>
          <n-button text size="small" aria-label="关闭详情" @click="selectNode(null)">✕</n-button>
        </div>

        <div class="panel-facts">
          <span>连接 <b>{{ selectedNode.degree }}</b></span>
          <span v-if="selectedNode.kind === 'doc' && selectedNode.meta.status">状态 <b>{{ selectedNode.meta.status }}</b></span>
          <span v-if="selectedNode.kind === 'symbol' && selectedNode.meta.lang">语言 <b>{{ selectedNode.meta.lang }}</b></span>
        </div>

        <div v-if="selectedMeta?.tags?.length" class="panel-tags">
          <n-tag v-for="tag in selectedMeta.tags.slice(0, 8)" :key="tag" size="tiny" :bordered="false">
            {{ tag }}
          </n-tag>
          <span v-if="selectedMeta.tags.length > 8" class="muted small">+{{ selectedMeta.tags.length - 8 }}</span>
        </div>

        <p v-if="selectedMeta?.summary" class="panel-summary">{{ selectedMeta.summary }}</p>

        <div v-if="selectedNode.kind === 'symbol'" class="panel-meta">
          <div class="panel-meta__row">
            <code>{{ selectedNode.meta.file_path }}:{{ selectedNode.meta.start_line }}</code>
          </div>
          <div v-if="selectedNode.meta.repo_id" class="panel-meta__sub">仓库：{{ selectedNode.meta.repo_id }}</div>
        </div>

        <div class="panel-actions">
          <n-button
            v-if="focusId === selectedNode.id"
            size="small"
            type="warning"
            secondary
            @click="clearFocus"
          >
            退出聚焦
          </n-button>
          <n-button v-else size="small" type="primary" secondary @click="focusNode(selectedNode.id)">
            聚焦此节点
          </n-button>
          <n-button size="small" secondary @click="panToNode(selectedNode.id)">居中</n-button>
          <router-link
            v-if="selectedNode.meta.doc_id"
            class="panel-link"
            :to="`/docs/${encodeURIComponent(selectedNode.meta.doc_id)}`"
          >
            {{ selectedNode.kind === 'doc' ? '打开文档' : '所属文档' }} →
          </router-link>
        </div>

        <div class="panel-section">
          <div class="panel-section__title">关联 ({{ selectedNeighbors.length }})</div>
          <div v-for="[type, items] in neighborGroups" :key="type" class="neighbor-group">
            <div class="neighbor-group__head">
              <span class="legend-dot" :style="{ background: colorForEdge(type) }" />
              <span>{{ edgeLabel(type) }}</span>
              <span class="muted">{{ items.length }}</span>
            </div>
            <div
              v-for="item in visibleNeighbors(type, items)"
              :key="`${item.edge.id}-${item.direction}`"
              class="neighbor-row"
            >
              <button
                type="button"
                class="neighbor-item"
                @click="selectAndPan(item.node.id)"
              >
                <span class="neighbor-arrow">{{ item.direction === 'out' ? '→' : '←' }}</span>
                <span class="neighbor-label">{{ item.node.label }}</span>
                <span v-if="item.edge.origin === 'markdown'" class="neighbor-kind">正文链接</span>
                <span class="neighbor-kind">{{ groupLabel(item.node.kind, item.node.group) }}</span>
              </button>
              <div v-if="item.edge.effective_state !== 'rejected'" class="neighbor-ops">
                <button
                  type="button"
                  class="neighbor-op is-delete"
                  title="删除关联"
                  @click.stop="deleteEdge(item)"
                >
                  删除
                </button>
              </div>
            </div>
            <button
              v-if="items.length > 8"
              type="button"
              class="neighbor-more"
              @click="toggleExpandGroup(type)"
            >
              {{ expandedNeighborGroups.has(type) ? '收起' : `展开全部 ${items.length} 条` }}
            </button>
          </div>
          <div v-if="selectedNeighbors.length === 0" class="muted small">该节点暂无关联边。</div>
        </div>

        <div class="panel-section">
          <div class="panel-section__head">
            <span class="panel-section__title" style="margin-bottom: 0">
              关联证据<span v-if="knowledgeEdgesStatus === 'ready'"> ({{ displayKnowledgeEdges.length }})</span>
            </span>
            <span v-if="knowledgeEdgesStatus === 'ready' && knowledgeNodeVersion?.content_revision" class="evidence-version-pill">
              节点 v{{ knowledgeNodeVersion.content_revision }}
            </span>
          </div>
          <n-alert v-if="knowledgeEdgesStatus === 'loading'" type="info" :show-icon="false" style="margin-top: 8px">
            正在加载当前节点的关联证据…
          </n-alert>
          <n-alert v-else-if="knowledgeEdgesStatus === 'error'" type="error" :show-icon="true" style="margin-top: 8px">
            关联证据加载失败：{{ knowledgeEdgesError }}
          </n-alert>
          <div v-else-if="knowledgeEdgesStatus === 'idle'" class="muted small" style="padding-top: 8px">
            尚未加载当前节点的关联证据。
          </div>
          <template v-else-if="knowledgeEdgesStatus === 'ready'">
            <div v-if="displayKnowledgeEdges.length === 0" class="muted small">当前节点没有可显示的关系证据。</div>
            <div v-for="edge in visibleKnowledgeEdges" :key="edge.edge_id" class="evidence-card">
            <div class="evidence-card__head">
              <div class="evidence-card__target">
                <span class="neighbor-arrow">{{ edge.source_node_id === selectedId ? '→' : '←' }}</span>
                <button
                  v-if="nodeMap.has(peerNodeId(edge))"
                  type="button"
                  class="evidence-peer-link"
                  @click="selectAndPan(peerNodeId(edge))"
                >
                  {{ peerNodeLabel(edge) }}
                </button>
                <span v-else class="evidence-peer-text">{{ peerNodeLabel(edge) }}</span>
              </div>
              <div class="evidence-card__badges">
                <span class="evidence-pred">{{ edgeLabel(edge.predicate) }}</span>
                <span
                  v-if="edge.effective_state === 'rejected'"
                  class="evidence-state is-rejected"
                >
                  已排除
                </span>
              </div>
            </div>
            <div v-for="evidence in edge.evidence" :key="evidence.evidence_id" class="evidence-item">
              <div class="evidence-item__meta">
                <span class="evidence-origin">{{ originLabel(evidence.origin) }}</span>
                <span class="evidence-producer">{{ evidence.producer }}</span>
                <span v-if="evidenceLocatorText(evidence)" class="evidence-locator">
                  {{ evidenceLocatorText(evidence) }}
                </span>
              </div>
              <div v-if="evidence.note" class="evidence-item__note">{{ evidence.note }}</div>
              <div v-if="evidence.actor" class="evidence-item__actor">
                {{ evidence.actor.actor_id }} · {{ evidence.recorded_at || '时间未知' }}
              </div>
            </div>
            </div>
            <button
              v-if="displayKnowledgeEdges.length > 6"
              type="button"
              class="neighbor-more"
              @click="showAllEvidence = !showAllEvidence"
            >
              {{ showAllEvidence ? '收起' : `展开全部 ${displayKnowledgeEdges.length} 条` }}
            </button>
          </template>
        </div>
      </aside>
    </div>
  </div>
</template>

<script setup lang="ts">
import { computed, markRaw, nextTick, onBeforeUnmount, onMounted, reactive, ref, shallowRef, watch } from 'vue'
import { useRoute } from 'vue-router'
import {
  NAlert,
  NButton,
  NCard,
  NCheckbox,
  NCheckboxGroup,
  NEmpty,
  NH2,
  NInput,
  NPopover,
  NRadioButton,
  NRadioGroup,
  NSelect,
  NSpin,
  NTag,
  NTooltip,
  useMessage,
} from 'naive-ui'
import GraphCanvas from '../components/GraphCanvas.vue'
import { ApiError, apiFetch } from '../api/client'
import { fetchGraph, fetchKnowledgeEdges, type GraphEdge, type GraphNode, type GraphNodeMeta, type GraphPayload, type KnowledgeEdge, type KnowledgeEdgesPayload } from '../api/graph'
import { colorForEdge, colorForGroup, edgeLabel, groupLabel } from '../utils/graphTheme'

interface NeighborEntry {
  edge: GraphEdge
  node: GraphNode
  direction: 'out' | 'in'
}

const route = useRoute()
const message = useMessage()
const canvasRef = ref<InstanceType<typeof GraphCanvas> | null>(null)
const fitRequest = ref(0)

const loading = ref(false)
const loadError = ref('')
const canvasMounted = ref(false)
let mountRaf = 0
const payload = shallowRef<GraphPayload | null>(null)
const selectedId = ref<string | null>(null)
const focusId = ref<string | null>(null)
const focusDepth = ref<1 | 2>(1)
const hideIsolated = ref(false)
const hiddenGroups = ref<string[]>([])
const disabledTypes = ref<string[]>([])
const appliedQuery = ref('')
const zoomLevel = ref(1)
const layoutSettling = ref(false)
const layoutPaused = ref(false)
const expandedNeighborGroups = ref<Set<string>>(new Set())

const filters = reactive({
  scope: 'all',
  q: '',
  category: null as string | null,
  tags: [] as string[],
  limit: 1000,
})

const nodeLimitPopoverOpen = ref(false)

const nodeLimitPresets = [
  { label: '240', value: 240 },
  { label: '500', value: 500 },
  { label: '1k', value: 1000 },
  { label: '3k', value: 3000 },
  { label: '10k', value: 10000 },
  { label: '全部', value: 0 },
]

const nodeLimitLabel = computed(() => {
  if (filters.limit === 0) return '全部'
  const matched = nodeLimitPresets.find(({ value }) => value === filters.limit)
  if (matched) return matched.label
  if (filters.limit >= 1000) {
    return `${(filters.limit / 1000).toFixed(1).replace(/\.0$/, '')}k`
  }
  return String(filters.limit)
})

const EMPTY_NODES: GraphNode[] = markRaw([])
const EMPTY_EDGES: GraphEdge[] = markRaw([])
const EMPTY_IDS: string[] = markRaw([])

const nodeMap = computed(() => {
  const map = new Map<string, GraphNode>()
  const nodes = payload.value?.nodes
  if (!nodes) return map
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    map.set(node.id, node)
  }
  return map
})
const allEdges = computed(() => payload.value?.edges ?? EMPTY_EDGES)

let prevCategories: string[] | undefined
let prevCategoryOptions: Array<{ label: string; value: string }> = []
const categoryOptions = computed(() => {
  const cats = payload.value?.facets.categories
  if (!cats || cats.length === 0) {
    prevCategories = undefined
    prevCategoryOptions = []
    return prevCategoryOptions
  }
  if (
    prevCategories &&
    prevCategories.length === cats.length &&
    prevCategories.every((v, idx) => v === cats[idx])
  ) {
    return prevCategoryOptions
  }
  prevCategories = cats
  prevCategoryOptions = cats.map((category) => ({
    label: groupLabel('doc', category),
    value: category,
  }))
  return prevCategoryOptions
})

let prevTags: string[] | undefined
let prevTagOptions: Array<{ label: string; value: string }> = []
const tagOptions = computed(() => {
  const tags = payload.value?.facets.tags
  if (!tags || tags.length === 0) {
    prevTags = undefined
    prevTagOptions = []
    return prevTagOptions
  }
  if (prevTags && prevTags.length === tags.length && prevTags.every((v, idx) => v === tags[idx])) {
    return prevTagOptions
  }
  prevTags = tags
  prevTagOptions = tags.map((tag) => ({ label: tag, value: tag }))
  return prevTagOptions
})

const graph = computed(() => {
  let nodes = payload.value?.nodes ?? EMPTY_NODES
  let edges = allEdges.value

  if (focusId.value) {
    let frontier = new Set<string>([focusId.value])
    const keep = new Set<string>([focusId.value])
    for (let hop = 0; hop < focusDepth.value; hop += 1) {
      const next = new Set<string>()
      for (let i = 0; i < edges.length; i += 1) {
        const edge = edges[i]
        if (frontier.has(edge.source) && !keep.has(edge.target)) next.add(edge.target)
        if (frontier.has(edge.target) && !keep.has(edge.source)) next.add(edge.source)
      }
      for (const id of next) keep.add(id)
      frontier = next
    }
    nodes = nodes.filter((node) => keep.has(node.id))
    edges = edges.filter((edge) => keep.has(edge.source) && keep.has(edge.target))
  }

  if (hiddenGroups.value.length > 0) {
    const hidden = new Set(hiddenGroups.value)
    nodes = nodes.filter((node) => !hidden.has(`${node.kind}:${node.group}`))
    const ids = new Set<string>()
    for (let i = 0; i < nodes.length; i += 1) ids.add(nodes[i].id)
    edges = edges.filter((edge) => ids.has(edge.source) && ids.has(edge.target))
  }

  if (disabledTypes.value.length > 0) {
    const disabled = disabledTypeSet.value
    edges = edges.filter((edge) => !disabled.has(edge.type))
  }

  if (hideIsolated.value) {
    const connected = new Set<string>()
    for (let i = 0; i < edges.length; i += 1) {
      connected.add(edges[i].source)
      connected.add(edges[i].target)
    }
    if (focusId.value) connected.add(focusId.value)
    if (selectedId.value) connected.add(selectedId.value)
    nodes = nodes.filter((node) => connected.has(node.id))
  }

  return markRaw({ nodes: markRaw(nodes), edges: markRaw(edges) })
})

const payloadGroupMeta = computed(() => {
  const nodes = payload.value?.nodes
  if (!nodes) return []
  const groups = new Map<string, { key: string; kind: string; group: string; label: string; color: string }>()
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    const key = `${node.kind}:${node.group}`
    if (groups.has(key)) continue
    groups.set(key, {
      key,
      kind: node.kind,
      group: node.group,
      label: groupLabel(node.kind, node.group),
      color: colorForGroup(node.kind, node.group),
    })
  }
  return [...groups.values()]
})

const graphNodeSummary = computed(() => {
  const nodes = graph.value.nodes
  let docCount = 0
  let symbolCount = 0
  const groupCounts = new Map<string, number>()
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    if (node.kind === 'doc') docCount += 1
    else symbolCount += 1
    const key = `${node.kind}:${node.group}`
    groupCounts.set(key, (groupCounts.get(key) ?? 0) + 1)
  }
  return { docCount, symbolCount, groupCounts }
})

const visibleDocCount = computed(() => graphNodeSummary.value.docCount)
const visibleSymbolCount = computed(() => graphNodeSummary.value.symbolCount)

const localMatchIds = computed(() => {
  const q = filters.q.trim().toLowerCase()
  if (!q) return EMPTY_IDS
  const nodes = graph.value.nodes
  const matches: string[] = []
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    if (
      node.label.toLowerCase().includes(q) ||
      node.meta.doc_id?.toLowerCase().includes(q) ||
      node.meta.qualified_name?.toLowerCase().includes(q) ||
      node.meta.file_path?.toLowerCase().includes(q)
    ) {
      matches.push(node.id)
    }
  }
  return matches
})

const visibleGroups = computed(() => {
  const meta = payloadGroupMeta.value
  if (meta.length === 0) return []
  const counts = graphNodeSummary.value.groupCounts
  return meta
    .map((item) => ({
      key: item.key,
      kind: item.kind,
      group: item.group,
      label: item.label,
      color: item.color,
      count: counts.get(item.key) ?? 0,
    }))
    .sort((a, b) => b.count - a.count)
})

const disabledTypeSet = computed(() => new Set(disabledTypes.value))

const typeOptions = computed(() => {
  const counts = new Map<string, number>()
  const edges = allEdges.value
  for (let i = 0; i < edges.length; i += 1) {
    const t = edges[i].type
    counts.set(t, (counts.get(t) ?? 0) + 1)
  }
  return [...counts.entries()]
    .map(([type, count]) => ({ type, count, color: colorForEdge(type), label: edgeLabel(type) }))
    .sort((a, b) => b.count - a.count)
})

const enabledTypes = computed<string[]>({
  get: () => {
    const disabled = disabledTypeSet.value
    return typeOptions.value.filter((option) => !disabled.has(option.type)).map((option) => option.type)
  },
  set: (value) => {
    const selected = new Set(value)
    disabledTypes.value = typeOptions.value.filter((option) => !selected.has(option.type)).map((option) => option.type)
  },
})

const selectedNode = computed(() => (selectedId.value ? nodeMap.value.get(selectedId.value) ?? null : null))
const selectedNodeDetail = ref<GraphNodeMeta | null>(null)
const selectedMeta = computed<GraphNodeMeta | null>(() =>
  selectedNode.value ? { ...selectedNode.value.meta, ...selectedNodeDetail.value } : null,
)
const knowledgeEdges = ref<KnowledgeEdge[]>([])
const knowledgeNodeVersion = ref<KnowledgeEdgesPayload['node_version']>(null)
const knowledgeEdgesReady = ref(false)
const knowledgeEdgesStatus = ref<'idle' | 'loading' | 'ready' | 'error'>('idle')
const knowledgeEdgesError = ref('')
let knowledgeEdgesRequestGeneration = 0
const showAllEvidence = ref(false)
const displayKnowledgeEdges = computed(() => knowledgeEdges.value.filter((edge) => edge.effective_state !== 'rejected'))
const visibleKnowledgeEdges = computed(() =>
  showAllEvidence.value ? displayKnowledgeEdges.value : displayKnowledgeEdges.value.slice(0, 6),
)
const focusedNode = computed(() => (focusId.value ? nodeMap.value.get(focusId.value) ?? null : null))
const selectedColor = computed(() =>
  selectedNode.value ? colorForGroup(selectedNode.value.kind, selectedNode.value.group) : '#258252',
)

const selectedNeighbors = computed<NeighborEntry[]>(() => {
  if (!selectedId.value) return []
  const entries: NeighborEntry[] = []
  for (const edge of allEdges.value) {
    if (edge.source === selectedId.value) {
      const node = nodeMap.value.get(edge.target)
      if (node) entries.push({ edge, node, direction: 'out' })
    } else if (edge.target === selectedId.value) {
      const node = nodeMap.value.get(edge.source)
      if (node) entries.push({ edge, node, direction: 'in' })
    }
  }
  return entries
})

const neighborGroups = computed(() => {
  const groups = new Map<string, NeighborEntry[]>()
  for (const entry of selectedNeighbors.value) {
    const list = groups.get(entry.edge.type)
    if (list) list.push(entry)
    else groups.set(entry.edge.type, [entry])
  }
  return [...groups.entries()].sort((a, b) => b[1].length - a[1].length)
})

const emptyText = computed(() => {
  if (!payload.value) return '暂无数据'
  if (!payload.value.index_ready) return '索引尚未生成：请先运行 kb-cli index 或完成一次同步'
  if (focusId.value) return '该节点没有可见的邻居'
  if (payload.value.stats.edge_count === 0) return '当前范围没有关联边；可在文档详情页的「关联与图谱」中添加关联'
  return '当前筛选条件下没有节点'
})

async function load(): Promise<void> {
  loading.value = true
  loadError.value = ''
  try {
    const fetched = await fetchGraph({
      scope: filters.scope,
      q: appliedQuery.value || undefined,
      category: filters.scope === 'code' ? null : filters.category,
      tags: filters.scope === 'code' ? [] : filters.tags,
      limit: filters.limit,
    })
    markRaw(fetched.nodes)
    markRaw(fetched.edges)
    markRaw(fetched)
    payload.value = fetched
    if (selectedId.value && !nodeMap.value.has(selectedId.value)) selectNode(null)
    if (focusId.value && !nodeMap.value.has(focusId.value)) focusId.value = null
  } catch (error) {
    const errMsg = error instanceof Error ? error.message : String(error)
    loadError.value = `图谱加载失败：${errMsg}`
  } finally {
    loading.value = false
  }
}

function applySearch(): void {
  appliedQuery.value = filters.q.trim()
  void load()
}

function applyNodeLimit(value: number): void {
  if (filters.limit === value) return
  filters.limit = value
  fitRequest.value += 1
  void load()
}

function clearSearch(): void {
  filters.q = ''
  if (appliedQuery.value) {
    appliedQuery.value = ''
    void load()
  }
}

function onScopeChange(): void {
  focusId.value = null
  hiddenGroups.value = []
  disabledTypes.value = []
  void load()
}

function resetTypes(): void {
  disabledTypes.value = []
}

function selectNode(id: string | null): void {
  knowledgeEdgesRequestGeneration += 1
  selectedId.value = id
  expandedNeighborGroups.value = new Set()
  showAllEvidence.value = false
  knowledgeEdges.value = []
  knowledgeNodeVersion.value = null
  selectedNodeDetail.value = null
  knowledgeEdgesReady.value = false
  knowledgeEdgesStatus.value = 'idle'
  knowledgeEdgesError.value = ''
  if (id) void loadKnowledgeEdges(id)
}

function peerNodeId(edge: KnowledgeEdge): string {
  return edge.source_node_id === selectedId.value ? edge.target_node_id : edge.source_node_id
}

function peerNodeLabel(edge: KnowledgeEdge): string {
  const peerId = peerNodeId(edge)
  const node = nodeMap.value.get(peerId)
  if (node) return node.label
  return peerId.replace(/^(doc:|sym:|table:[^:]+:|entity:[^:]+:[^:]+:)/, '')
}

function originLabel(origin: string): string {
  switch (origin) {
    case 'markdown':
      return '正文链接'
    case 'metadata':
    case 'editorial':
      return '人工关联'
    case 'ast':
      return 'AST'
    case 'extraction':
      return '提炼引用'
    case 'metadata_entity':
      return '实体'
    default:
      return origin
  }
}

function evidenceLocatorText(evidence: KnowledgeEdge['evidence'][number]): string {
  const loc = evidence.locator || {}
  const base = String(loc.path || loc.file_path || loc.target_doc_id || loc.entity || loc.doc_id || '')
  const line = loc.line || loc.start_line
  if (base && line) return `${base}:L${line}`
  return base
}

async function loadKnowledgeEdges(nodeId: string): Promise<void> {
  const generation = ++knowledgeEdgesRequestGeneration
  knowledgeEdgesStatus.value = 'loading'
  knowledgeEdgesError.value = ''
  knowledgeEdgesReady.value = false
  try {
    const result = await fetchKnowledgeEdges(nodeId, 'any')
    if (generation !== knowledgeEdgesRequestGeneration || selectedId.value !== nodeId) return
    knowledgeEdges.value = result.edges
    knowledgeEdgesReady.value = true
    knowledgeNodeVersion.value = result.node_version
    selectedNodeDetail.value = result.node_detail ?? null
    knowledgeEdgesStatus.value = 'ready'
  } catch (error) {
    if (generation !== knowledgeEdgesRequestGeneration || selectedId.value !== nodeId) return
    knowledgeEdges.value = []
    knowledgeNodeVersion.value = null
    knowledgeEdgesReady.value = false
    knowledgeEdgesError.value = error instanceof Error ? error.message : String(error)
    knowledgeEdgesStatus.value = 'error'
  }
}

async function refreshSelectedNodeAfterMutation(): Promise<void> {
  const nodeId = selectedId.value
  knowledgeEdgesRequestGeneration += 1
  knowledgeEdges.value = []
  knowledgeNodeVersion.value = null
  selectedNodeDetail.value = null
  knowledgeEdgesReady.value = false
  knowledgeEdgesStatus.value = 'idle'
  knowledgeEdgesError.value = ''
  await load()
  if (nodeId && selectedId.value === nodeId) await loadKnowledgeEdges(nodeId)
}

function selectAndPan(id: string): void {
  selectNode(id)
  canvasRef.value?.panTo(id)
}

function panToNode(id: string): void {
  canvasRef.value?.panTo(id)
}

function jumpToFirstMatch(): void {
  const first = localMatchIds.value[0]
  if (first) selectAndPan(first)
}

function focusNode(id: string): void {
  focusId.value = id
  selectedId.value = id
  void nextTick(() => canvasRef.value?.fit())
}

function clearFocus(): void {
  focusId.value = null
  void nextTick(() => canvasRef.value?.fit())
}

function toggleGroup(key: string): void {
  const index = hiddenGroups.value.indexOf(key)
  if (index >= 0) hiddenGroups.value.splice(index, 1)
  else hiddenGroups.value.push(key)
}

function visibleNeighbors(type: string, items: NeighborEntry[]): NeighborEntry[] {
  return expandedNeighborGroups.value.has(type) ? items : items.slice(0, 8)
}

function toggleExpandGroup(type: string): void {
  const next = new Set(expandedNeighborGroups.value)
  if (next.has(type)) next.delete(type)
  else next.add(type)
  expandedNeighborGroups.value = next
}

function copyText(text?: string): void {
  if (!text) return
  void navigator.clipboard?.writeText(text).then(() => {
    message.success('已复制到剪贴板')
  })
}

function edgeExpectedRevision(edge: KnowledgeEdge): number | undefined {
  if (edge.source_revision !== null && edge.source_revision !== undefined) return edge.source_revision
  // Edges between non-document nodes have no document revision to compare against.
  if (!edge.source_node_id.startsWith('doc:')) return undefined
  throw new Error('Relationship version is not loaded. Refresh this graph node and retry.')
}

function applyEdgeMutation(edge: KnowledgeEdge, revision: number | null | undefined): void {
  if (typeof revision !== 'number') return
  edge.source_revision = revision
  if (knowledgeNodeVersion.value?.node_id === edge.source_node_id) {
    knowledgeNodeVersion.value = { ...knowledgeNodeVersion.value, content_revision: String(revision) }
  }
}

async function handleEdgeMutationError(error: unknown, fallback: string): Promise<void> {
  const conflict = error instanceof ApiError && error.status === 409
  if (conflict && error.detail?.code === 'REVISION_MISMATCH') {
    message.error(`版本冲突：该关联的源文档已被其他会话修改（当前 Rev ${error.detail.current_revision}），已刷新，请重试`)
  } else {
    message.error(error instanceof Error ? error.message : fallback)
  }
  if (conflict) await refreshSelectedNodeAfterMutation()
}

async function deleteEdge(item: NeighborEntry): Promise<void> {
  if (!selectedNode.value) return
  try {
    const existing = knowledgeEdges.value.find((edge) => edge.source_node_id === item.edge.source && edge.target_node_id === item.edge.target && edge.predicate === item.edge.type)
    if (!knowledgeEdgesReady.value || !existing) throw new Error('Relationship version is not loaded. Refresh this graph node and retry.')
    const expectedRevision = edgeExpectedRevision(existing)
    const body: Record<string, unknown> = {
      edge_id: existing.edge_id,
      predicate: item.edge.type,
      action: 'delete',
    }
    if (typeof expectedRevision === 'number') body.expected_revision = expectedRevision
    const result = await apiFetch<{ revision?: number | null }>('/api/knowledge/edges', {
      method: 'POST',
      body: JSON.stringify(body),
    })
    applyEdgeMutation(existing, result.revision)
    message.success('已删除关联')
    await refreshSelectedNodeAfterMutation()
  } catch (error) {
    await handleEdgeMutationError(error, '删除关联失败')
  }
}

function fitView(): void {
  canvasRef.value?.fit()
}

function relayout(event: MouseEvent): void {
  canvasRef.value?.relayout(event.timeStamp)
}

function zoomIn(): void {
  canvasRef.value?.zoomIn()
}

function zoomOut(): void {
  canvasRef.value?.zoomOut()
}

function onZoomChange(k: number): void {
  zoomLevel.value = k
}

function onLayoutState(state: { settling: boolean; paused: boolean }): void {
  layoutSettling.value = state.settling
  layoutPaused.value = state.paused
}

function toggleLayoutPause(): void {
  if (layoutPaused.value) canvasRef.value?.resume()
  else canvasRef.value?.pause()
}

function onKeyDown(event: KeyboardEvent): void {
  if (event.key !== 'Escape') return
  if (focusId.value) {
    clearFocus()
  } else if (selectedId.value) {
    selectNode(null)
  }
}

watch(focusDepth, () => {
  if (focusId.value) {
    void nextTick(() => canvasRef.value?.fit())
  }
})

onMounted(async () => {
  window.addEventListener('keydown', onKeyDown)
  mountRaf = requestAnimationFrame(() => {
    mountRaf = 0
    canvasMounted.value = true
  })
  await load()
  const focus = typeof route.query.focus === 'string' ? route.query.focus : ''
  if (focus && nodeMap.value.has(focus)) {
    focusId.value = focus
    selectNode(focus)
    await nextTick()
    canvasRef.value?.fit()
  }
})

onBeforeUnmount(() => {
  if (mountRaf) {
    cancelAnimationFrame(mountRaf)
    mountRaf = 0
  }
  window.removeEventListener('keydown', onKeyDown)
})
</script>

<style scoped>
.graph-page {
  display: flex;
  flex-direction: column;
  gap: 10px;
  height: calc(100dvh - 88px);
  min-height: 540px;
}

.graph-header {
  align-items: center;
  display: flex;
  flex: 0 0 auto;
  flex-wrap: wrap;
  gap: 10px;
  justify-content: space-between;
}

.graph-header__stats {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.stat-pill {
  align-items: center;
  background: #f4f7f5;
  border: 1px solid #e3ebe6;
  border-radius: 999px;
  color: #4b564f;
  display: inline-flex;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  gap: 6px;
  padding: 4px 12px;
}

.stat-pill b {
  color: #17251e;
}

.stat-sep {
  color: #b8c4bc;
}

.stat-doc {
  color: #258252;
}

.stat-sym {
  color: #2563eb;
}

.graph-toolbar {
  flex: 0 0 auto;
}

.graph-toolbar :deep(.n-card__content) {
  padding: 9px 12px;
}

.toolbar-row {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
}

.node-limit-trigger {
  align-items: center;
  display: inline-flex;
  gap: 4px;
}

.node-limit-caret {
  color: #6b776f;
  transition: transform 0.16s ease;
}

.node-limit-caret.is-open {
  transform: rotate(180deg);
}

.node-limit-popover {
  display: flex;
  flex-direction: column;
  gap: 10px;
  padding: 2px;
}

.node-limit-popover__head {
  align-items: baseline;
  display: flex;
  justify-content: space-between;
}

.node-limit-popover__title {
  color: #1f2922;
  font-size: 13px;
  font-weight: 600;
}

.node-limit-popover__count {
  color: #718076;
  font-size: 11.5px;
  font-variant-numeric: tabular-nums;
}

.node-limit-presets {
  background: #f1f4f2;
  border-radius: 8px;
  display: grid;
  gap: 2px;
  grid-template-columns: repeat(6, 1fr);
  padding: 3px;
}

.node-limit-preset {
  appearance: none;
  background: transparent;
  border: 0;
  border-radius: 6px;
  color: #4f5c54;
  cursor: pointer;
  font: inherit;
  font-size: 12px;
  font-variant-numeric: tabular-nums;
  font-weight: 500;
  line-height: 1;
  padding: 7px 0;
  text-align: center;
  transition: background-color 0.15s ease, color 0.15s ease, box-shadow 0.15s ease;
}

.node-limit-preset:hover:not(.is-active) {
  background: rgba(255, 255, 255, 0.6);
  color: #1f2922;
}

.node-limit-preset.is-active {
  background: #ffffff;
  box-shadow: 0 1px 2px rgba(16, 24, 20, 0.08), 0 0 0 1px rgba(16, 24, 20, 0.04);
  color: #157347;
  font-weight: 600;
}

.search-box {
  display: flex;
  gap: 6px;
}

.type-popover {
  min-width: 220px;
}

.type-popover__head {
  align-items: center;
  display: flex;
  justify-content: space-between;
  margin-bottom: 8px;
}

.type-option-list {
  display: flex;
  flex-direction: column;
  gap: 4px;
}

.type-option {
  align-items: center;
  display: inline-flex;
  gap: 6px;
}

.graph-body {
  display: flex;
  flex: 1;
  gap: 12px;
  min-height: 0;
}

.graph-stage {
  background: #f7faf8;
  border: 1px solid #e2eae5;
  border-radius: 12px;
  flex: 1;
  min-width: 0;
  overflow: hidden;
  position: relative;
}

.graph-overlay {
  position: absolute;
  z-index: 2;
}

.graph-hint {
  align-items: center;
  background: rgba(255, 255, 255, 0.88);
  backdrop-filter: blur(8px);
  border: 1px solid #e2eae5;
  border-radius: 999px;
  box-shadow: 0 2px 8px rgba(23, 37, 30, 0.06);
  color: #55615a;
  display: flex;
  font-size: 11px;
  gap: 8px;
  left: 12px;
  padding: 5px 12px;
  top: 10px;
}

.focus-badge {
  background: #258252;
  border-radius: 4px;
  color: #ffffff;
  font-size: 10px;
  font-weight: 600;
  padding: 1px 5px;
}

.focus-name {
  color: #17251e;
  max-width: 180px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.graph-actions {
  align-items: center;
  background: rgba(255, 255, 255, 0.88);
  backdrop-filter: blur(8px);
  border: 1px solid #e2eae5;
  border-radius: 8px;
  box-shadow: 0 2px 8px rgba(23, 37, 30, 0.06);
  display: flex;
  gap: 4px;
  padding: 3px;
  right: 12px;
  top: 10px;
}

.zoom-group {
  align-items: center;
  border-right: 1px solid #e6ece8;
  display: inline-flex;
  gap: 2px;
  margin-right: 2px;
  padding-right: 4px;
}

.layout-status {
  align-items: center;
  border-right: 1px solid #e6ece8;
  display: inline-flex;
  gap: 5px;
  margin-right: 2px;
  padding-left: 5px;
  padding-right: 4px;
}

.layout-status__dot {
  animation: layout-pulse 1.4s ease-in-out infinite;
  background: #258252;
  border-radius: 50%;
  flex: 0 0 auto;
  height: 6px;
  width: 6px;
}

.layout-status__dot.is-paused {
  animation: none;
  background: #ca8a04;
}

.layout-status__text {
  color: #4b564f;
  font-size: 11px;
  white-space: nowrap;
}

@keyframes layout-pulse {
  0%, 100% { opacity: 1; }
  50% { opacity: 0.35; }
}

.zoom-label {
  color: #4b564f;
  font-size: 11px;
  font-variant-numeric: tabular-nums;
  min-width: 38px;
  text-align: center;
}

.hud-btn {
  background: transparent;
  border: 0;
  border-radius: 5px;
  color: #2c3a32;
  cursor: pointer;
  font-size: 11px;
  height: 24px;
  padding: 0 8px;
  transition: background 0.15s;
}

.hud-btn:hover {
  background: #eef4f0;
  color: #17643b;
}

.graph-legend {
  align-items: center;
  background: rgba(255, 255, 255, 0.86);
  backdrop-filter: blur(8px);
  border: 1px solid #e2eae5;
  border-radius: 10px;
  bottom: 10px;
  box-shadow: 0 2px 10px rgba(23, 37, 30, 0.06);
  display: flex;
  flex-wrap: wrap;
  gap: 5px;
  left: 10px;
  max-width: calc(100% - 20px);
  padding: 5px 8px;
}

.legend-chip {
  align-items: center;
  background: #ffffff;
  border: 1px solid #e2e9e5;
  border-radius: 999px;
  color: #33413a;
  cursor: pointer;
  display: inline-flex;
  font-size: 11px;
  gap: 5px;
  padding: 2px 8px;
  transition: border-color 0.15s, opacity 0.15s;
}

.legend-chip:hover {
  border-color: #9ec5af;
}

.legend-chip.is-off {
  opacity: 0.42;
  text-decoration: line-through;
}

.legend-dot {
  border-radius: 50%;
  display: inline-block;
  flex: 0 0 auto;
  height: 8px;
  width: 8px;
}

.legend-square {
  border-radius: 2px;
  display: inline-block;
  flex: 0 0 auto;
  height: 8px;
  width: 8px;
}

.legend-name {
  white-space: nowrap;
}

.legend-count {
  color: #7a857f;
  font-variant-numeric: tabular-nums;
}

.legend-reset {
  background: transparent;
  border: 0;
  color: #258252;
  cursor: pointer;
  font-size: 11px;
  padding: 2px 6px;
}

.legend-reset:hover {
  text-decoration: underline;
}

.graph-loading {
  align-items: center;
  background: rgba(247, 250, 248, 0.62);
  display: flex;
  inset: 0;
  justify-content: center;
  position: absolute;
  z-index: 3;
}

.graph-empty {
  align-items: center;
  display: flex;
  inset: 0;
  justify-content: center;
  pointer-events: none;
  position: absolute;
  z-index: 2;
}

.graph-notice {
  background: rgba(255, 255, 255, 0.92);
  border: 1px solid #eadfc8;
  border-radius: 8px;
  bottom: 14px;
  color: #8a6a2f;
  font-size: 12px;
  padding: 6px 10px;
  position: absolute;
  right: 14px;
  z-index: 2;
}

.graph-panel {
  background: #ffffff;
  border: 1px solid #e2eae5;
  border-radius: 12px;
  flex: 0 0 340px;
  overflow-y: auto;
  padding: 14px 16px 18px;
}

.panel-head {
  align-items: flex-start;
  display: flex;
  gap: 8px;
  justify-content: space-between;
}

.panel-head__main {
  min-width: 0;
}

.panel-title {
  font-size: 16px;
  line-height: 1.35;
  margin: 6px 0 3px;
  overflow-wrap: anywhere;
}

.panel-sub-row {
  align-items: center;
  display: flex;
  gap: 6px;
}

.panel-sub {
  color: #7a857f;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 11px;
  overflow-wrap: anywhere;
}

.copy-btn {
  background: #f2f6f3;
  border: 0;
  border-radius: 4px;
  color: #4b564f;
  cursor: pointer;
  flex: 0 0 auto;
  font-size: 10px;
  padding: 1px 6px;
}

.copy-btn:hover {
  background: #e3ece6;
  color: #17643b;
}

.panel-facts {
  color: #4b564f;
  display: flex;
  flex-wrap: wrap;
  font-size: 12px;
  gap: 12px;
  margin-top: 10px;
}

.panel-facts b {
  color: #1f2d26;
}

.panel-tags {
  display: flex;
  flex-wrap: wrap;
  gap: 4px;
  margin-top: 10px;
}

.panel-summary {
  color: #55615a;
  display: -webkit-box;
  font-size: 12px;
  -webkit-box-orient: vertical;
  -webkit-line-clamp: 4;
  line-height: 1.6;
  margin: 10px 0 0;
  overflow: hidden;
}

.panel-meta {
  background: #f6f9f7;
  border-radius: 8px;
  color: #4b564f;
  font-size: 11px;
  margin-top: 10px;
  padding: 8px 10px;
}

.panel-meta__row code {
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  overflow-wrap: anywhere;
}

.panel-meta__sub {
  color: #7a857f;
  margin-top: 3px;
}

.panel-actions {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 8px;
  margin-top: 12px;
}

.panel-link {
  color: #17643b;
  font-size: 12px;
  margin-left: auto;
  text-decoration: none;
}

.panel-link:hover {
  text-decoration: underline;
}

.panel-section {
  border-top: 1px solid #eef2ef;
  margin-top: 14px;
  padding-top: 12px;
}

.panel-section__title {
  color: #33413a;
  font-size: 12px;
  font-weight: 650;
  margin-bottom: 8px;
}

.neighbor-group {
  margin-bottom: 10px;
}

.neighbor-group__head {
  align-items: center;
  color: #4b564f;
  display: flex;
  font-size: 11px;
  gap: 6px;
  margin-bottom: 4px;
}

.neighbor-row {
  align-items: center;
  border-radius: 6px;
  display: flex;
  gap: 4px;
}

.neighbor-row:hover {
  background: #f2f6f3;
}

.neighbor-item {
  align-items: center;
  background: transparent;
  border: 0;
  border-radius: 6px;
  color: #2c3a32;
  cursor: pointer;
  display: flex;
  flex: 1;
  font-size: 12px;
  gap: 6px;
  min-width: 0;
  padding: 4px 6px;
  text-align: left;
}

.neighbor-draft {
  background: #fef3c7;
  border-radius: 4px;
  color: #b45309;
  flex: 0 0 auto;
  font-size: 10px;
  padding: 0 4px;
}

.neighbor-ops {
  display: flex;
  flex: 0 0 auto;
  gap: 2px;
  padding-right: 4px;
}

.neighbor-op {
  background: transparent;
  border: 0;
  border-radius: 4px;
  cursor: pointer;
  font-size: 10px;
  padding: 2px 5px;
}

.neighbor-op.is-confirm {
  color: #17643b;
}

.neighbor-op.is-confirm:hover {
  background: #dcfce7;
}

.neighbor-op.is-delete {
  color: #b91c1c;
}

.neighbor-op.is-delete:hover {
  background: #fee2e2;
}

.neighbor-arrow {
  color: #8a958e;
  flex: 0 0 auto;
}

.neighbor-label {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.neighbor-kind {
  color: #8a958e;
  flex: 0 0 auto;
  font-size: 10px;
}

.neighbor-more {
  background: transparent;
  border: 0;
  color: #258252;
  cursor: pointer;
  font-size: 11px;
  margin-top: 2px;
  padding: 2px 6px;
}

.panel-section__head {
  align-items: center;
  display: flex;
  justify-content: space-between;
  margin-bottom: 8px;
}

.evidence-version-pill {
  background: #eef3ef;
  border-radius: 4px;
  color: #4b564f;
  font-size: 10px;
  padding: 1px 6px;
}

.evidence-card {
  background: #f8faf9;
  border: 1px solid #e6ece8;
  border-radius: 8px;
  margin-bottom: 8px;
  padding: 8px 10px;
}

.evidence-card__head {
  align-items: flex-start;
  display: flex;
  gap: 6px;
  justify-content: space-between;
  margin-bottom: 6px;
}

.evidence-card__target {
  align-items: center;
  display: flex;
  flex: 1;
  font-size: 12px;
  gap: 4px;
  min-width: 0;
}

.evidence-peer-link,
.evidence-peer-text {
  color: #1f2d26;
  font-size: 12px;
  font-weight: 600;
  min-width: 0;
  overflow: hidden;
  text-align: left;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.evidence-peer-link {
  background: transparent;
  border: 0;
  color: #1e6b43;
  cursor: pointer;
  padding: 0;
}

.evidence-peer-link:hover {
  text-decoration: underline;
}

.evidence-card__badges {
  align-items: center;
  display: flex;
  flex: 0 0 auto;
  gap: 4px;
}

.evidence-pred {
  background: #e8f1ec;
  border-radius: 4px;
  color: #245c3e;
  font-size: 10px;
  padding: 1px 5px;
}

.evidence-state {
  background: #fef3c7;
  border-radius: 4px;
  color: #b45309;
  font-size: 10px;
  padding: 1px 5px;
}

.evidence-state.is-confirmed {
  background: #dcfce7;
  color: #166534;
}

.evidence-state.is-rejected {
  background: #fee2e2;
  color: #b91c1c;
}

.evidence-item {
  border-top: 1px dashed #e3e9e5;
  padding-top: 5px;
}

.evidence-item + .evidence-item {
  margin-top: 5px;
}

.evidence-item__meta {
  align-items: center;
  display: flex;
  flex-wrap: wrap;
  gap: 4px 6px;
  line-height: 1.4;
}

.evidence-origin {
  background: #eef2f0;
  border-radius: 4px;
  color: #3f4b44;
  font-size: 10px;
  font-weight: 500;
  padding: 0 5px;
}

.evidence-producer {
  color: #6f7c74;
  font-size: 10px;
}

.evidence-locator {
  color: #55635b;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 10.5px;
  overflow-wrap: anywhere;
}

.evidence-item__note {
  color: #37433c;
  font-size: 11.5px;
  line-height: 1.45;
  margin-top: 3px;
  overflow-wrap: anywhere;
  white-space: normal;
}

.evidence-item__actor {
  color: #7b8780;
  font-size: 10px;
  margin-top: 2px;
  overflow-wrap: anywhere;
}

.neighbor-more:hover {
  text-decoration: underline;
}

.muted {
  color: #8a958e;
}

.small {
  font-size: 11px;
}

@media (max-width: 1180px) {
  .graph-panel {
    flex-basis: 300px;
  }
}
</style>

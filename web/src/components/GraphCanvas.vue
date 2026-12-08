<template>
  <div ref="wrapRef" class="graph-canvas">
    <canvas
      ref="canvasRef"
      class="graph-canvas__surface"
      @wheel.prevent="onWheel"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointerleave="onPointerLeave"
      @dblclick="onDoubleClick"
    />
    <div
      v-if="hoverTooltip"
      class="graph-tooltip"
      :style="{ left: `${hoverTooltip.x}px`, top: `${hoverTooltip.y}px` }"
    >
      <div class="graph-tooltip__head">
        <span class="graph-tooltip__dot" :style="{ background: hoverTooltip.color }" />
        <span class="graph-tooltip__kind">{{ hoverTooltip.kindText }}</span>
        <span class="graph-tooltip__deg">连接 {{ hoverTooltip.node.degree }}</span>
      </div>
      <div class="graph-tooltip__title">{{ hoverTooltip.node.label }}</div>
      <div v-if="hoverTooltip.sub" class="graph-tooltip__sub">{{ hoverTooltip.sub }}</div>
    </div>
    <slot />
  </div>
</template>

<script setup lang="ts">
import { computed, onBeforeUnmount, onMounted, ref, watch } from 'vue'
import type { GraphEdge, GraphNode } from '../api/graph'
import { nodeRadius, type SimNode } from '../utils/forceLayout'
import { ForceLayoutRunner, type LayoutRunner } from '../utils/layoutRunner'
import { colorForEdge, colorForGroup, groupLabel } from '../utils/graphTheme'

const props = withDefaults(
  defineProps<{
    nodes: GraphNode[]
    edges: GraphEdge[]
    selectedId?: string | null
    highlightIds?: string[]
  }>(),
  { selectedId: null, highlightIds: () => [] },
)

const emit = defineEmits<{
  select: [id: string | null]
  focus: [id: string]
  zoomChange: [k: number]
}>()

const wrapRef = ref<HTMLDivElement | null>(null)
const canvasRef = ref<HTMLCanvasElement | null>(null)
const hoverId = ref<string | null>(null)
const hoverPos = ref<{ x: number; y: number }>({ x: 0, y: 0 })
const view = ref({ x: 0, y: 0, k: 1 })

let width = 800
let height = 600
let dpr = 1
let raf = 0
let animRaf = 0
let resizeObserver: ResizeObserver | null = null

let dragNode: SimNode | null = null
let panning = false
let lastX = 0
let lastY = 0
let downX = 0
let downY = 0
let moved = false
let hasFitted = false

// Above these edge counts the canvas degrades detail instead of dropping
// frames: fainter strokes, no per-edge widths, no dash phase changes.
const THIN_OVERVIEW_EDGES = 800
const SKIP_INACTIVE_DASH_EDGES = 1500
const STRAIGHT_ONLY_EDGES = 1200
const LABEL_LIMIT = 90
const EMPTY_DASH: number[] = []

interface EdgeSlot {
  color: string
  dashed: boolean
  alphaBase: number
  width: number
  widthThin: number
  /** Edge indices drawn by this slot, in stable paint order. */
  indices: number[]
}

/**
 * Everything derived from props.nodes / props.edges, rebuilt once per graph
 * change. `draw()` only reads it.
 */
interface GraphPrep {
  edgeCount: number
  straightOnly: boolean
  edges: GraphEdge[]
  slots: EdgeSlot[]
  sourceIdx: Int32Array
  targetIdx: Int32Array
  edgeSlot: Int32Array
  edgeColor: string[]
  /** Per-edge parallel-edge curvature offset (already signed, 0 for straight). */
  curveOffset: Float32Array
  /** Node index -> incident edge indices. */
  incident: Map<number, number[]>
  /** Node indices sorted by degree, desc. */
  order: Int32Array
  hasInfo: Uint8Array
  degrees: Int32Array
  nodeColor: string[]
  nodeDoc: Uint8Array
  labels: string[]
}

let runner: LayoutRunner | null = null
let framePrep: GraphPrep | null = null
let pendingFit = false
// False until the first physics frame is available. A fresh seed is only a
// snapshot of the cloud, so it must never reach the screen as if it were a
// simulated state.
let layoutReady = false
// True once a simulated frame has been painted: while a new layout warms up the
// previous frame stays on screen instead of clearing to a blank backdrop.
let painted = false
let neighborCache: { id: string | null; set: Set<string> } | null = null

const infoMap = computed(() => new Map(props.nodes.map((node) => [node.id, node])))
const highlightSet = computed(() => new Set(props.highlightIds))

const hoverTooltip = computed(() => {
  if (!hoverId.value || dragNode || panning) return null
  const node = infoMap.value.get(hoverId.value)
  if (!node) return null
  const sub =
    node.kind === 'doc'
      ? node.meta.doc_id
      : node.meta.file_path
        ? `${node.meta.file_path}${node.meta.start_line ? `:${node.meta.start_line}` : ''}`
        : node.meta.qualified_name
  const tipW = 240
  const tipH = 74
  const x = clamp(hoverPos.value.x + 14, 12, Math.max(12, width - tipW - 12))
  const y =
    hoverPos.value.y + 18 + tipH > height - 12
      ? Math.max(12, hoverPos.value.y - tipH - 12)
      : hoverPos.value.y + 16
  return {
    node,
    x,
    y,
    color: colorForGroup(node.kind, node.group),
    kindText: `${node.kind === 'doc' ? '文档' : '符号'} · ${groupLabel(node.kind, node.group)}`,
    sub,
  }
})

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

function truncateLabel(text: string, max = 24): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}

function setView(next: { x: number; y: number; k: number }): void {
  view.value = next
  emit('zoomChange', next.k)
}

function drawRoundedRectPath(ctx: CanvasRenderingContext2D, cx: number, cy: number, size: number, radius: number): void {
  const half = size / 2
  const x = cx - half
  const y = cy - half
  const r = Math.min(radius, half)
  ctx.beginPath()
  ctx.moveTo(x + r, y)
  ctx.arcTo(x + size, y, x + size, y + size, r)
  ctx.arcTo(x + size, y + size, x, y + size, r)
  ctx.arcTo(x, y + size, x, y, r)
  ctx.arcTo(x, y, x + size, y, r)
  ctx.closePath()
}

function drawGrid(ctx: CanvasRenderingContext2D, k: number): void {
  if (k < 0.4) return
  const step = 48
  const startX = Math.floor(-view.value.x / k / step) * step
  const endX = Math.ceil((width - view.value.x) / k / step) * step
  const startY = Math.floor(-view.value.y / k / step) * step
  const endY = Math.ceil((height - view.value.y) / k / step) * step
  const dotRadius = 1 / Math.max(k, 0.5)
  ctx.fillStyle = 'rgba(148, 168, 156, 0.28)'
  for (let gx = startX; gx <= endX; gx += step) {
    for (let gy = startY; gy <= endY; gy += step) {
      ctx.fillRect(gx - dotRadius * 0.5, gy - dotRadius * 0.5, dotRadius, dotRadius)
    }
  }
}

function buildPrep(edgeList: GraphEdge[], nodeList: GraphNode[]): GraphPrep {
  const nodeCount = nodeList.length
  const indexById = new Map<string, number>()
  const hasInfo = new Uint8Array(nodeCount)
  const degrees = new Int32Array(nodeCount)
  const nodeColor = new Array<string>(nodeCount)
  const nodeDoc = new Uint8Array(nodeCount)
  const labels = new Array<string>(nodeCount)

  for (let i = 0; i < nodeCount; i += 1) {
    const node = nodeList[i]
    indexById.set(node.id, i)
    hasInfo[i] = 1
    degrees[i] = node.degree
    nodeColor[i] = colorForGroup(node.kind, node.group)
    nodeDoc[i] = node.kind === 'doc' ? 1 : 0
    labels[i] = truncateLabel(node.label)
  }

  const order = new Int32Array(nodeCount)
  for (let i = 0; i < nodeCount; i += 1) order[i] = i
  order.sort((a, b) => degrees[b] - degrees[a])

  const edgeCount = edgeList.length
  const sourceIdx = new Int32Array(edgeCount).fill(-1)
  const targetIdx = new Int32Array(edgeCount).fill(-1)
  const edgeSlot = new Int32Array(edgeCount).fill(-1)
  const edgeColor = new Array<string>(edgeCount).fill('#9aa8a0')
  const curveOffset = new Float32Array(edgeCount)
  const incident = new Map<number, number[]>()
  const span = Math.max(nodeCount, 1)

  // Self loops and edges pointing at filtered-out nodes never get painted.
  const pairTotals = new Map<number, number>()
  const painted: number[] = []
  for (let i = 0; i < edgeCount; i += 1) {
    const edge = edgeList[i]
    const si = indexById.get(edge.source)
    const ti = indexById.get(edge.target)
    if (si === undefined || ti === undefined || si === ti) continue
    sourceIdx[i] = si
    targetIdx[i] = ti
    painted.push(i)
    const pairKey = si < ti ? si * span + ti : ti * span + si
    pairTotals.set(pairKey, (pairTotals.get(pairKey) ?? 0) + 1)
  }

  const pairSeen = new Map<number, number>()
  for (const i of painted) {
    const si = sourceIdx[i]
    const ti = targetIdx[i]
    const pairKey = si < ti ? si * span + ti : ti * span + si
    const total = pairTotals.get(pairKey) ?? 1
    const rank = pairSeen.get(pairKey) ?? 0
    pairSeen.set(pairKey, rank + 1)
    if (total > 1) {
      const dirSign = edgeList[i].source < edgeList[i].target ? 1 : -1
      curveOffset[i] = (rank - (total - 1) / 2) * 18 * dirSign
    }
  }

  const skipInactiveDash = edgeCount > SKIP_INACTIVE_DASH_EDGES
  const slotMap = new Map<string, number>()
  const slots: EdgeSlot[] = []
  for (const i of painted) {
    const edge = edgeList[i]
    const color = colorForEdge(edge.type)
    const alphaBase = edge.type === 'declares' ? 0.22 : 0.38
    const width = 0.85 + Math.min(2.0, Math.log2(1 + edge.weight) * 0.65)
    const widthBucket = Math.round(width * 4)
    const dashed = edge.origin === 'inferred' && !skipInactiveDash
    const slotKey = `${color}|${alphaBase}|${dashed ? 1 : 0}|${widthBucket}`
    let slot = slotMap.get(slotKey)
    if (slot === undefined) {
      slot = slots.length
      slotMap.set(slotKey, slot)
      slots.push({ color, dashed, alphaBase, width: widthBucket / 4, widthThin: 0.62, indices: [] })
    }
    slots[slot].indices.push(i)
    edgeSlot[i] = slot
    edgeColor[i] = color

    const si = sourceIdx[i]
    const ti = targetIdx[i]
    const sourceList = incident.get(si)
    if (sourceList) sourceList.push(i)
    else incident.set(si, [i])
    const targetList = incident.get(ti)
    if (targetList) targetList.push(i)
    else incident.set(ti, [i])
  }

  return {
    edgeCount,
    straightOnly: edgeCount > STRAIGHT_ONLY_EDGES,
    edges: edgeList,
    slots,
    sourceIdx,
    targetIdx,
    edgeSlot,
    edgeColor,
    curveOffset,
    incident,
    order,
    hasInfo,
    degrees,
    nodeColor,
    nodeDoc,
    labels,
  }
}

/** Neighbour ids of the active node, memoised per active id. */
function neighborsFor(id: string | null): Set<string> {
  if (neighborCache && neighborCache.id === id) return neighborCache.set
  const set = new Set<string>()
  const prep = framePrep
  if (id && prep) {
    set.add(id)
    const idx = runner?.indexById.get(id)
    const incident = idx === undefined ? undefined : prep.incident.get(idx)
    if (incident) {
      for (const i of incident) {
        const edge = prep.edges[i]
        set.add(edge.source === id ? edge.target : edge.source)
      }
    }
  }
  neighborCache = { id, set }
  return set
}

function controlPoint(
  nodes: SimNode[],
  prep: GraphPrep,
  i: number,
): { sx: number; sy: number; tx: number; ty: number; cx: number; cy: number; curved: boolean } {
  const s = nodes[prep.sourceIdx[i]]
  const t = nodes[prep.targetIdx[i]]
  const offset = prep.straightOnly ? 0 : prep.curveOffset[i]
  const mx = (s.x + t.x) / 2
  const my = (s.y + t.y) / 2
  if (offset === 0) {
    return { sx: s.x, sy: s.y, tx: t.x, ty: t.y, cx: mx, cy: my, curved: false }
  }
  const dx = t.x - s.x
  const dy = t.y - s.y
  const dist = Math.max(Math.hypot(dx, dy), 1)
  return { sx: s.x, sy: s.y, tx: t.x, ty: t.y, cx: mx + (-dy / dist) * offset, cy: my + (dx / dist) * offset, curved: true }
}

function appendEdgePath(ctx: CanvasRenderingContext2D, nodes: SimNode[], prep: GraphPrep, i: number): void {
  const p = controlPoint(nodes, prep, i)
  ctx.moveTo(p.sx, p.sy)
  if (p.curved) ctx.quadraticCurveTo(p.cx, p.cy, p.tx, p.ty)
  else ctx.lineTo(p.tx, p.ty)
}

/** One beginPath() + N sub-paths + one stroke() per colour bucket. */
function appendSlotPath(ctx: CanvasRenderingContext2D, nodes: SimNode[], prep: GraphPrep, slot: EdgeSlot): void {
  const indices = slot.indices
  const sourceIdx = prep.sourceIdx
  const targetIdx = prep.targetIdx
  if (prep.straightOnly) {
    for (let n = 0; n < indices.length; n += 1) {
      const i = indices[n]
      const s = nodes[sourceIdx[i]]
      const t = nodes[targetIdx[i]]
      ctx.moveTo(s.x, s.y)
      ctx.lineTo(t.x, t.y)
    }
    return
  }
  for (let n = 0; n < indices.length; n += 1) {
    const i = indices[n]
    const s = nodes[sourceIdx[i]]
    const t = nodes[targetIdx[i]]
    ctx.moveTo(s.x, s.y)
    const offset = prep.curveOffset[i]
    if (offset === 0) {
      ctx.lineTo(t.x, t.y)
      continue
    }
    const dx = t.x - s.x
    const dy = t.y - s.y
    const dist = Math.max(Math.hypot(dx, dy), 1)
    ctx.quadraticCurveTo((s.x + t.x) / 2 + (-dy / dist) * offset, (s.y + t.y) / 2 + (dx / dist) * offset, t.x, t.y)
  }
}

function appendArrowPath(ctx: CanvasRenderingContext2D, nodes: SimNode[], prep: GraphPrep, i: number, kScale: number): void {
  const p = controlPoint(nodes, prep, i)
  const target = nodes[prep.targetIdx[i]]
  const angle = Math.atan2(p.ty - p.cy, p.tx - p.cx)
  const tipX = target.x - Math.cos(angle) * (target.radius + 1.5)
  const tipY = target.y - Math.sin(angle) * (target.radius + 1.5)
  const size = 5.5 / kScale
  ctx.moveTo(tipX, tipY)
  ctx.lineTo(tipX - Math.cos(angle - 0.38) * size, tipY - Math.sin(angle - 0.38) * size)
  ctx.lineTo(tipX - Math.cos(angle + 0.38) * size, tipY - Math.sin(angle + 0.38) * size)
  ctx.closePath()
}

/**
 * Highlighted edges of the active node. Bounded by that node's degree, so the
 * small per-bucket grouping here stays cheap even on hub nodes.
 */
function drawActiveEdges(
  ctx: CanvasRenderingContext2D,
  nodes: SimNode[],
  prep: GraphPrep,
  activeIdx: number,
  dashPattern: number[],
  kScale: number,
): void {
  const incident = prep.incident.get(activeIdx)
  if (!incident || incident.length === 0) return

  const buckets = new Map<number, number[]>()
  for (const i of incident) {
    const key = prep.edgeSlot[i] * 2 + (prep.edges[i].origin === 'inferred' ? 1 : 0)
    const list = buckets.get(key)
    if (list) list.push(i)
    else buckets.set(key, [i])
  }

  for (const [key, list] of buckets) {
    const slot = prep.slots[key >> 1]
    ctx.globalAlpha = 0.9
    ctx.strokeStyle = slot.color
    ctx.lineWidth = slot.width / kScale
    ctx.setLineDash((key & 1) === 1 ? dashPattern : EMPTY_DASH)
    ctx.beginPath()
    for (const i of list) appendEdgePath(ctx, nodes, prep, i)
    ctx.stroke()
  }
  ctx.setLineDash(EMPTY_DASH)

  const arrowColors = new Map<string, number[]>()
  for (const i of incident) {
    const color = prep.edgeColor[i]
    const list = arrowColors.get(color)
    if (list) list.push(i)
    else arrowColors.set(color, [i])
  }
  for (const [color, list] of arrowColors) {
    ctx.fillStyle = color
    ctx.globalAlpha = 0.92
    ctx.beginPath()
    for (const i of list) appendArrowPath(ctx, nodes, prep, i, kScale)
    ctx.fill()
  }
}

function draw(): void {
  const canvas = canvasRef.value
  const sim = runner
  const prep = framePrep
  if (!canvas || !sim || !prep) return
  const ctx = canvas.getContext('2d')
  if (!ctx) return
  const nodes = sim.nodes

  // While a new layout warms up in the runner, keep the previous frame on
  // screen. Only a cold start (nothing painted yet) shows the empty backdrop.
  if (!layoutReady && painted) return

  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  ctx.clearRect(0, 0, width, height)
  ctx.fillStyle = '#f7faf8'
  ctx.fillRect(0, 0, width, height)

  if (!layoutReady) return
  painted = true

  const k = view.value.k
  const kScale = Math.max(k, 0.35)
  const activeId = hoverId.value ?? props.selectedId
  const activeIdx = activeId ? (sim.indexById.get(activeId) ?? -1) : -1
  const selectedIdx = props.selectedId ? (sim.indexById.get(props.selectedId) ?? -1) : -1
  const activeNeighbors = neighborsFor(activeId)
  const highlights = highlightSet.value
  const edgeCount = prep.edgeCount
  const dashPattern = [4 / kScale, 3 / kScale]

  ctx.save()
  ctx.translate(view.value.x, view.value.y)
  ctx.scale(k, k)

  drawGrid(ctx, k)

  const edgeDensityFade = edgeCount > 2500 ? 0.24 : edgeCount > 800 ? 0.42 : 1.0
  const thinOverview = edgeCount > 800

  // Edges are painted bucket by bucket: each colour/alpha/dash slot builds one
  // path from all of its edges, so a dense graph costs a handful of stroke()
  // calls per frame.
  if (activeId) {
    for (const slot of prep.slots) {
      ctx.globalAlpha = 0.04
      ctx.strokeStyle = slot.color
      ctx.lineWidth = slot.widthThin / kScale
      ctx.setLineDash(slot.dashed ? dashPattern : EMPTY_DASH)
      ctx.beginPath()
      appendSlotPath(ctx, nodes, prep, slot)
      ctx.stroke()
    }
    if (activeIdx >= 0) drawActiveEdges(ctx, nodes, prep, activeIdx, dashPattern, kScale)
  } else {
    for (const slot of prep.slots) {
      ctx.globalAlpha = slot.alphaBase * edgeDensityFade
      ctx.strokeStyle = slot.color
      ctx.lineWidth = (thinOverview ? slot.widthThin : slot.width) / kScale
      ctx.setLineDash(slot.dashed ? dashPattern : EMPTY_DASH)
      ctx.beginPath()
      appendSlotPath(ctx, nodes, prep, slot)
      ctx.stroke()
    }
  }
  ctx.setLineDash(EMPTY_DASH)
  ctx.globalAlpha = 1

  for (let i = 0; i < nodes.length; i += 1) {
    if (prep.hasInfo[i] === 0) continue
    const node = nodes[i]
    const isActive = i === activeIdx
    const isSelected = i === selectedIdx
    const isHighlighted = highlights.has(node.id)
    const dimmed = activeId !== null && !activeNeighbors.has(node.id) && !isHighlighted
    ctx.globalAlpha = dimmed ? 0.16 : 1

    if (prep.nodeDoc[i] === 1) {
      drawRoundedRectPath(ctx, node.x, node.y, node.radius * 1.82, Math.max(3, node.radius * 0.42))
    } else {
      ctx.beginPath()
      ctx.arc(node.x, node.y, node.radius, 0, Math.PI * 2)
    }

    ctx.fillStyle = prep.nodeColor[i]
    ctx.fill()
    ctx.lineWidth = (isSelected ? 2.4 : 1.4) / kScale
    ctx.strokeStyle = isSelected ? '#143d27' : 'rgba(255, 255, 255, 0.94)'
    ctx.stroke()

    if (isHighlighted && !isSelected) {
      ctx.beginPath()
      ctx.arc(node.x, node.y, node.radius + 4.5 / kScale, 0, Math.PI * 2)
      ctx.strokeStyle = '#eab308'
      ctx.lineWidth = 2 / kScale
      ctx.stroke()
    }

    if (isSelected || isActive) {
      const ringR = node.radius + 4 / kScale
      if (prep.nodeDoc[i] === 1) {
        drawRoundedRectPath(ctx, node.x, node.y, ringR * 1.88, Math.max(4, ringR * 0.44))
      } else {
        ctx.beginPath()
        ctx.arc(node.x, node.y, ringR, 0, Math.PI * 2)
      }
      ctx.strokeStyle = isSelected ? '#258252' : 'rgba(37, 130, 82, 0.55)'
      ctx.lineWidth = (isSelected ? 1.8 : 1.3) / kScale
      ctx.stroke()
    }
  }
  ctx.restore()

  // Screen-space labels with smart collision avoidance and pill badges for active/selected nodes
  ctx.textBaseline = 'middle'
  ctx.font = '11px -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif'
  const minDegreeForZoom = k >= 1.8 ? 0 : k >= 1.25 ? 2 : k >= 0.85 ? 5 : 8

  const chosen: number[] = []
  const picked = new Set<number>()
  const pick = (idx: number): void => {
    if (idx < 0 || chosen.length >= LABEL_LIMIT || picked.has(idx) || prep.hasInfo[idx] === 0) return
    picked.add(idx)
    chosen.push(idx)
  }
  pick(selectedIdx)
  pick(activeIdx)
  for (const id of highlights) {
    if (chosen.length >= LABEL_LIMIT) break
    const idx = sim.indexById.get(id)
    if (idx !== undefined) pick(idx)
  }
  const order = prep.order
  for (let n = 0; n < order.length && chosen.length < LABEL_LIMIT; n += 1) pick(order[n])

  const occupied: Array<{ x1: number; y1: number; x2: number; y2: number }> = []

  for (const i of chosen) {
    const node = nodes[i]
    const isActive = i === activeIdx
    const isSelected = i === selectedIdx
    const isHighlighted = highlights.has(node.id)
    const isActiveNeighbor = activeId !== null && activeNeighbors.has(node.id)

    if (!isActive && !isSelected && !isHighlighted && !(isActiveNeighbor && k >= 0.7) && prep.degrees[i] < minDegreeForZoom) {
      continue
    }

    const sx = node.x * k + view.value.x
    const sy = node.y * k + view.value.y
    if (sx < -120 || sx > width + 120 || sy < -24 || sy > height + 24) continue

    const dimmed = activeId !== null && !isActiveNeighbor && !isHighlighted
    const text = prep.labels[i]
    const tx = sx + node.radius * k + 6
    const textWidth = ctx.measureText(text).width
    const box = { x1: tx - 4, y1: sy - 9, x2: tx + textWidth + 6, y2: sy + 9 }

    if (!isActive && !isSelected) {
      const overlaps = occupied.some(
        (item) => box.x1 < item.x2 && box.x2 > item.x1 && box.y1 < item.y2 && box.y2 > item.y1,
      )
      if (overlaps) continue
    }
    occupied.push(box)

    if (isActive || isSelected || isHighlighted) {
      ctx.globalAlpha = 0.96
      ctx.fillStyle = isSelected ? '#ecfdf3' : isHighlighted ? '#fefce8' : 'rgba(255, 255, 255, 0.94)'
      ctx.strokeStyle = isSelected ? '#86efac' : isHighlighted ? '#fde047' : '#d5dfd9'
      ctx.lineWidth = 1
      ctx.beginPath()
      ctx.roundRect(box.x1, box.y1, box.x2 - box.x1, box.y2 - box.y1, 5)
      ctx.fill()
      ctx.stroke()
      ctx.fillStyle = isSelected ? '#14532d' : '#1f2d26'
      ctx.fillText(text, tx + 1, sy)
    } else {
      ctx.globalAlpha = dimmed ? 0.18 : 0.92
      ctx.lineWidth = 3
      ctx.strokeStyle = 'rgba(247, 250, 248, 0.94)'
      ctx.strokeText(text, tx, sy)
      ctx.fillStyle = '#33413a'
      ctx.fillText(text, tx, sy)
    }
  }
  ctx.globalAlpha = 1
}

function rebuild(keepPositions = true, autoFit = false): void {
  const previous =
    keepPositions && runner && runner.nodes.length > 0
      ? new Map(runner.nodes.map((node) => [node.id, { x: node.x, y: node.y }]))
      : undefined

  if (!runner) {
    runner = new ForceLayoutRunner()
    runner.onFrame = () => {
      // The runner only ever reports simulated positions, so the first frame it
      // delivers is safe to paint.
      layoutReady = true
      // Before the initial framing lands, re-frame on every delivered frame so
      // the graph stays in view while it grows.
      if (pendingFit) {
        fit()
        return
      }
      scheduleDraw()
    }
    runner.onReady = () => {
      layoutReady = true
      if (!pendingFit) return
      pendingFit = false
      hasFitted = true
      fit()
    }
  }

  pendingFit = autoFit && props.nodes.length > 0
  // A seeded-from-previous layout is already a physics state, so it may be
  // painted at once; a fresh seed is only a snapshot of the cloud and waits for
  // the first warm-up frame from the runner.
  layoutReady = previous !== undefined
  // Build the frame cache first: the inline fallback can emit a frame while
  // `build` runs, and it must not index the previous graph's arrays.
  framePrep = buildPrep(props.edges, props.nodes)
  neighborCache = null
  hoverId.value = null
  const nodeCount = props.nodes.length
  runner.build({
    nodes: props.nodes.map((node) => ({ id: node.id, radius: nodeRadius(node.degree), degree: node.degree })),
    edges: props.edges.map((edge) => ({ source: edge.source, target: edge.target, weight: edge.weight })),
    width,
    height,
    previous,
    // Warm-up budget: large graphs settle on fewer ticks to reach a first frame.
    preTicks: nodeCount > 2500 ? 60 : nodeCount > 1200 ? 90 : 180,
  })
  // Frame an existing layout right away; a fresh one is framed by `onReady`
  // once the first physics frame lands.
  if (pendingFit && layoutReady) fit()
  scheduleDraw()
}

function resize(): void {
  const wrap = wrapRef.value
  const canvas = canvasRef.value
  if (!wrap || !canvas) return
  const rect = wrap.getBoundingClientRect()
  const previousWidth = width
  const previousHeight = height
  width = Math.max(320, Math.round(rect.width))
  height = Math.max(240, Math.round(rect.height))
  dpr = window.devicePixelRatio || 1
  if (previousWidth !== width || previousHeight !== height) {
    // Resizing the backing store wipes the canvas, so the next draw may not
    // skip a still-blank surface.
    painted = false
  }
  canvas.width = Math.round(width * dpr)
  canvas.height = Math.round(height * dpr)
  canvas.style.width = `${width}px`
  canvas.style.height = `${height}px`
  runner?.setSize(width, height)
  if (previousWidth !== width || previousHeight !== height) {
    setView({
      ...view.value,
      x: view.value.x + (width - previousWidth) / 2,
      y: view.value.y + (height - previousHeight) / 2,
    })
  }
}

// Frames arrive from the layout runner at its own cadence; coalesce them into a
// single paint per animation frame.
function scheduleDraw(): void {
  if (raf !== 0) return
  raf = requestAnimationFrame(() => {
    raf = 0
    draw()
  })
}

function fit(): void {
  const nodes = runner?.nodes
  if (!nodes || nodes.length === 0) return
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (const node of nodes) {
    const left = node.x - node.radius
    const right = node.x + node.radius
    const top = node.y - node.radius
    const bottom = node.y + node.radius
    if (left < minX) minX = left
    if (right > maxX) maxX = right
    if (top < minY) minY = top
    if (bottom > maxY) maxY = bottom
  }
  const pad = 72
  const boxWidth = Math.max(maxX - minX, 1)
  const boxHeight = Math.max(maxY - minY, 1)
  const k = clamp(Math.min((width - pad * 2) / boxWidth, (height - pad * 2) / boxHeight), 0.14, 1.55)
  setView({
    k,
    x: width / 2 - ((minX + maxX) / 2) * k,
    y: height / 2 - ((minY + maxY) / 2) * k,
  })
  draw()
}

function zoomBy(factor: number): void {
  const cx = width / 2
  const cy = height / 2
  const nextK = clamp(view.value.k * factor, 0.12, 4)
  const ratio = nextK / view.value.k
  setView({
    k: nextK,
    x: cx - (cx - view.value.x) * ratio,
    y: cy - (cy - view.value.y) * ratio,
  })
  draw()
}

function panTo(id: string): void {
  const node = runner?.nodeById.get(id)
  if (!node) return
  if (animRaf) cancelAnimationFrame(animRaf)
  const targetK = Math.max(view.value.k, 1.05)
  const targetX = width / 2 - node.x * targetK
  const targetY = height / 2 - node.y * targetK
  const start = { ...view.value }
  const startTime = performance.now()
  const duration = 260

  const animate = (now: number) => {
    const t = Math.min(1, (now - startTime) / duration)
    const ease = 1 - Math.pow(1 - t, 3)
    setView({
      k: start.k + (targetK - start.k) * ease,
      x: start.x + (targetX - start.x) * ease,
      y: start.y + (targetY - start.y) * ease,
    })
    draw()
    if (t < 1) {
      animRaf = requestAnimationFrame(animate)
    } else {
      animRaf = 0
    }
  }
  animRaf = requestAnimationFrame(animate)
}

function pointerPosition(event: PointerEvent | WheelEvent): { px: number; py: number; wx: number; wy: number } {
  const canvas = canvasRef.value
  if (!canvas) return { px: 0, py: 0, wx: 0, wy: 0 }
  const rect = canvas.getBoundingClientRect()
  const px = event.clientX - rect.left
  const py = event.clientY - rect.top
  return {
    px,
    py,
    wx: (px - view.value.x) / view.value.k,
    wy: (py - view.value.y) / view.value.k,
  }
}

function pick(px: number, py: number): SimNode | null {
  const nodes = runner?.nodes
  if (!nodes) return null
  const wx = (px - view.value.x) / view.value.k
  const wy = (py - view.value.y) / view.value.k
  let best: SimNode | null = null
  let bestDistance = Infinity
  for (const node of nodes) {
    const distance = Math.hypot(node.x - wx, node.y - wy)
    const hitRadius = Math.max(node.radius + 4, 9 / view.value.k)
    if (distance < hitRadius && distance < bestDistance) {
      best = node
      bestDistance = distance
    }
  }
  return best
}

function onPointerDown(event: PointerEvent): void {
  if (event.button !== 0) return
  const { px, py } = pointerPosition(event)
  canvasRef.value?.setPointerCapture(event.pointerId)
  downX = px
  downY = py
  lastX = px
  lastY = py
  moved = false
  const hit = pick(px, py)
  if (hit) {
    dragNode = hit
    hit.vx = 0
    hit.vy = 0
    hoverId.value = hit.id
  } else {
    panning = true
    canvasRef.value?.style.setProperty('cursor', 'grabbing')
  }
}

function onPointerMove(event: PointerEvent): void {
  const { px, py, wx, wy } = pointerPosition(event)
  hoverPos.value = { x: px, y: py }
  if (dragNode) {
    if (Math.hypot(px - downX, py - downY) > 3) moved = true
    dragNode.x = wx
    dragNode.y = wy
    dragNode.vx = 0
    dragNode.vy = 0
    runner?.pin(dragNode.id, wx, wy)
    scheduleDraw()
    return
  }
  if (panning) {
    if (Math.hypot(px - downX, py - downY) > 3) moved = true
    setView({ ...view.value, x: view.value.x + (px - lastX), y: view.value.y + (py - lastY) })
    lastX = px
    lastY = py
    draw()
    return
  }
  const hit = pick(px, py)
  const next = hit?.id ?? null
  if (next !== hoverId.value) {
    hoverId.value = next
    draw()
  }
  if (canvasRef.value) canvasRef.value.style.cursor = hit ? 'pointer' : 'grab'
  lastX = px
  lastY = py
}

function onPointerUp(event: PointerEvent): void {
  if (canvasRef.value?.hasPointerCapture(event.pointerId)) {
    canvasRef.value.releasePointerCapture(event.pointerId)
  }
  if (dragNode) {
    if (!moved) emit('select', dragNode.id)
    dragNode = null
  } else if (panning) {
    if (!moved) emit('select', null)
  }
  panning = false
  if (canvasRef.value) canvasRef.value.style.cursor = 'grab'
}

function onPointerLeave(): void {
  if (hoverId.value !== null) {
    hoverId.value = null
    draw()
  }
}

function onDoubleClick(event: MouseEvent): void {
  const canvas = canvasRef.value
  if (!canvas) return
  const rect = canvas.getBoundingClientRect()
  const hit = pick(event.clientX - rect.left, event.clientY - rect.top)
  if (hit) emit('focus', hit.id)
}

function onWheel(event: WheelEvent): void {
  const { px, py } = pointerPosition(event)
  const factor = Math.exp(-event.deltaY * 0.0015)
  const nextK = clamp(view.value.k * factor, 0.12, 4)
  const ratio = nextK / view.value.k
  setView({
    k: nextK,
    x: px - (px - view.value.x) * ratio,
    y: py - (py - view.value.y) * ratio,
  })
  draw()
}

function signature(): string {
  // Edge type/origin feed the prep caches (colour buckets, dash pattern), so a
  // style change with stable ids must still rebuild.
  const nodes = props.nodes.map((node) => node.id).join('|')
  const edges = props.edges.map((edge) => `${edge.id}:${edge.type}:${edge.origin}`).join('|')
  return `${nodes}::${edges}`
}

watch(signature, () => rebuild(true, !hasFitted && props.nodes.length > 0))
watch(
  () => [props.selectedId, props.highlightIds],
  () => draw(),
)

onMounted(() => {
  resize()
  if (wrapRef.value) {
    resizeObserver = new ResizeObserver(() => {
      resize()
      draw()
    })
    resizeObserver.observe(wrapRef.value)
  }
  rebuild(false, true)
})

onBeforeUnmount(() => {
  if (raf) cancelAnimationFrame(raf)
  raf = 0
  if (animRaf) cancelAnimationFrame(animRaf)
  resizeObserver?.disconnect()
  runner?.dispose()
  runner = null
  framePrep = null
  neighborCache = null
})

defineExpose({
  fit,
  panTo,
  zoomIn: () => zoomBy(1.25),
  zoomOut: () => zoomBy(0.8),
  relayout: () => rebuild(false, true),
})
</script>

<style scoped>
.graph-canvas {
  position: relative;
  width: 100%;
  height: 100%;
  min-height: 420px;
  border-radius: 12px;
  overflow: hidden;
  background: #f7faf8;
}

.graph-canvas__surface {
  display: block;
  cursor: grab;
  touch-action: none;
}

.graph-tooltip {
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(8px);
  border: 1px solid #d5e2da;
  border-radius: 8px;
  box-shadow: 0 6px 20px rgba(23, 37, 30, 0.12);
  max-width: 248px;
  padding: 8px 10px;
  pointer-events: none;
  position: absolute;
  z-index: 5;
}

.graph-tooltip__head {
  align-items: center;
  color: #5c6a62;
  display: flex;
  font-size: 11px;
  gap: 6px;
}

.graph-tooltip__dot {
  border-radius: 50%;
  flex: 0 0 auto;
  height: 7px;
  width: 7px;
}

.graph-tooltip__kind {
  flex: 1;
  min-width: 0;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}

.graph-tooltip__deg {
  color: #7a857f;
  flex: 0 0 auto;
  font-variant-numeric: tabular-nums;
}

.graph-tooltip__title {
  color: #17251e;
  font-size: 12px;
  font-weight: 600;
  line-height: 1.35;
  margin-top: 3px;
  overflow-wrap: anywhere;
}

.graph-tooltip__sub {
  color: #7a857f;
  font-family: ui-monospace, SFMono-Regular, Menlo, monospace;
  font-size: 10px;
  margin-top: 2px;
  overflow: hidden;
  text-overflow: ellipsis;
  white-space: nowrap;
}
</style>

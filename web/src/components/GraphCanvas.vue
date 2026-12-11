<template>
  <div ref="wrapRef" class="graph-canvas">
    <canvas
      ref="canvasRef"
      class="graph-canvas__surface"
      @wheel.prevent="onWheel"
      @pointerdown="onPointerDown"
      @pointermove="onPointerMove"
      @pointerup="onPointerUp"
      @pointercancel="onPointerUp"
      @pointerleave="onPointerLeave"
      @dblclick="onDoubleClick"
    />
    <canvas ref="overlayCanvasRef" class="graph-canvas__overlay" />
    <div v-if="hoverTooltip" ref="tooltipRef" class="graph-tooltip">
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
import type { SimNode } from '../utils/forceLayout'
import { buildPrep, collectPreviousPositions, type EdgeSlot, type GraphPrep } from '../utils/graphPrep'
import { ForceLayoutRunner, type LayoutRunner } from '../utils/layoutRunner'
import { colorForGroup, groupLabel } from '../utils/graphTheme'
import { layoutNow, layoutSummary, layoutTraceLevel } from '../utils/layoutTrace'

const props = withDefaults(
  defineProps<{
    nodes: GraphNode[]
    edges: GraphEdge[]
    fitRequest?: number
    selectedId?: string | null
    highlightIds?: string[]
  }>(),
  { fitRequest: 0, selectedId: null, highlightIds: () => [] },
)

const emit = defineEmits<{
  select: [id: string | null]
  focus: [id: string]
  zoomChange: [k: number]
  layoutState: [state: { settling: boolean; paused: boolean }]
}>()

const wrapRef = ref<HTMLDivElement | null>(null)
const canvasRef = ref<HTMLCanvasElement | null>(null)
const overlayCanvasRef = ref<HTMLCanvasElement | null>(null)
const tooltipRef = ref<HTMLDivElement | null>(null)
const hoverId = ref<string | null>(null)
const interacting = ref(false)
const settling = ref(false)
const paused = ref(false)

const view = { x: 0, y: 0, k: 1 }

let width = 800
let height = 600
let dpr = 1
let drawRaf = 0
let animRaf = 0
let dirtyBase = false
let dirtyOverlay = false
let dirtyPick = false
let resizeObserver: ResizeObserver | null = null

let dragNode: SimNode | null = null
let panning = false
let lastX = 0
let lastY = 0
let downX = 0
let downY = 0
let moved = false
let lastPointerX = 0
let lastPointerY = 0
let pendingPin: { id: string; x: number; y: number } | null = null

let lastEmittedK = 1
let lastZoomEmitAt = 0

const LABEL_LIMIT = 90
const EMPTY_DASH: number[] = []
// Zoom range; the lower bound lets the largest supported graph fit the viewport
// at once.
const MIN_ZOOM = 0.04
const MAX_ZOOM = 4
// Smallest on-screen node radius, so an overview zoom still draws a cloud rather
// than letting every node fall below a pixel.
const MIN_NODE_PX = 1
// Stable logical world reference dimensions for the infinite canvas physics
// space: opening/closing the detail panel or resizing the browser window must
// never squeeze or alter the point-cloud layout.
const WORLD_WIDTH = 1280
const WORLD_HEIGHT = 720
// Screen-space radius threshold below which strokes and rounded corners are
// invisible and skipped in base-layer rendering.
const LOD_STROKE_PX = 3

let runner: LayoutRunner | null = null
let framePrep: GraphPrep | null = null
let layoutTiming: {
  startedAt: number
  nodes: number
  edges: number
  receivedFrame: boolean
  firstFrameDrawn: boolean
  ticks?: number
} | null = null
let pendingFit = false
let lastFitRequest = props.fitRequest
// True while a fresh layout is still settling: the camera follows the cloud as
// it contracts and releases the view once the simulation rests.
let followFit = false
// False until the first physics frame is available. A fresh seed is only a
// snapshot of the cloud, so it must never reach the screen as if it were a
// simulated state.
let layoutReady = false
// True once a simulated frame has been painted: while a new layout warms up the
// previous frame stays on screen instead of clearing to a blank backdrop.
let painted = false
let neighborCache: { id: string | null; set: Set<string> } | null = null
let labelWidthCache: { prep: GraphPrep; widths: Float32Array } | null = null
let prevVisibleLabels = new Set<number>()

const positionMemory = new Map<string, { x: number; y: number }>()
let lastNodesRef: GraphNode[] = []
let lastEdgesRef: GraphEdge[] = []
let lastNodeIds: string[] = []

const infoMap = computed(() => {
  const map = new Map<string, GraphNode>()
  const nodes = props.nodes
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    map.set(node.id, node)
  }
  return map
})
const highlightSet = computed(() => new Set(props.highlightIds))

const hoverTooltip = computed(() => {
  if (!hoverId.value || interacting.value) return null
  const node = infoMap.value.get(hoverId.value)
  if (!node) return null
  const sub =
    node.kind === 'doc'
      ? node.meta.doc_id
      : node.meta.file_path
        ? `${node.meta.file_path}${node.meta.start_line ? `:${node.meta.start_line}` : ''}`
        : node.meta.qualified_name
  return {
    node,
    color: colorForGroup(node.kind, node.group),
    kindText: `${node.kind === 'doc' ? '文档' : '符号'} · ${groupLabel(node.kind, node.group)}`,
    sub,
  }
})

function clamp(value: number, min: number, max: number): number {
  return Math.min(max, Math.max(min, value))
}

function updateTooltipPosition(px: number, py: number): void {
  const el = tooltipRef.value
  if (!el) return
  const tipW = 240
  const tipH = 74
  const x = clamp(px + 14, 12, Math.max(12, width - tipW - 12))
  const y = py + 18 + tipH > height - 12 ? Math.max(12, py - tipH - 12) : py + 16
  el.style.transform = `translate3d(${Math.round(x)}px, ${Math.round(y)}px, 0)`
}

watch(
  hoverTooltip,
  (val) => {
    if (val) updateTooltipPosition(lastPointerX, lastPointerY)
  },
  { flush: 'post' },
)

function emitZoomIfChanged(force = false): void {
  if (view.k === lastEmittedK) return
  if (followFit && !force) {
    const now = performance.now()
    if (now - lastZoomEmitAt < 180) return
    lastZoomEmitAt = now
  } else {
    lastZoomEmitAt = performance.now()
  }
  lastEmittedK = view.k
  emit('zoomChange', view.k)
}

function setView(next: { x: number; y: number; k: number }, forceZoomEmit = false): void {
  const kChanged = next.k !== view.k
  view.x = next.x
  view.y = next.y
  view.k = next.k
  if (kChanged) emitZoomIfChanged(forceZoomEmit)
}

function endFollowFit(): void {
  if (!followFit) return
  followFit = false
  emitZoomIfChanged(true)
}

function appendRoundedRectSubpath(
  ctx: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  size: number,
  radius: number,
): void {
  const half = size / 2
  const x = cx - half
  const y = cy - half
  const r = Math.min(radius, half)
  if (typeof ctx.roundRect === 'function') {
    ctx.roundRect(x, y, size, size, r)
    return
  }
  ctx.moveTo(x + r, y)
  ctx.arcTo(x + size, y, x + size, y + size, r)
  ctx.arcTo(x + size, y + size, x, y + size, r)
  ctx.arcTo(x, y + size, x, y, r)
  ctx.arcTo(x, y, x + size, y, r)
  ctx.closePath()
}

function drawRoundedRectPath(
  ctx: CanvasRenderingContext2D,
  cx: number,
  cy: number,
  size: number,
  radius: number,
): void {
  ctx.beginPath()
  appendRoundedRectSubpath(ctx, cx, cy, size, radius)
}

function drawGrid(ctx: CanvasRenderingContext2D, k: number): void {
  if (k < 0.4) return
  const step = 48
  const startX = Math.floor(-view.x / k / step) * step
  const endX = Math.ceil((width - view.x) / k / step) * step
  const startY = Math.floor(-view.y / k / step) * step
  const endY = Math.ceil((height - view.y) / k / step) * step
  const dotRadius = 1 / Math.max(k, 0.5)
  const halfDot = dotRadius * 0.5
  ctx.fillStyle = 'rgba(148, 168, 156, 0.28)'
  ctx.beginPath()
  for (let gx = startX; gx <= endX; gx += step) {
    for (let gy = startY; gy <= endY; gy += step) {
      ctx.rect(gx - halfDot, gy - halfDot, dotRadius, dotRadius)
    }
  }
  ctx.fill()
}

/** Neighbour ids of the active node, memoised per active id. */
function neighborsFor(id: string | null): Set<string> {
  if (neighborCache && neighborCache.id === id) return neighborCache.set
  const set = new Set<string>()
  const prep = framePrep
  if (id && prep) {
    set.add(id)
    const idx = runner?.indexById.get(id)
    if (idx !== undefined) {
      const from = prep.incidentStart[idx]
      const to = prep.incidentStart[idx + 1]
      for (let k = from; k < to; k += 1) {
        const edge = prep.edges[prep.incidentEdges[k]]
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

/** One beginPath() + N visible sub-paths per colour bucket, with same-side viewport culling. */
function appendSlotPath(
  ctx: CanvasRenderingContext2D,
  nodes: SimNode[],
  prep: GraphPrep,
  slot: EdgeSlot,
  worldLeft: number,
  worldTop: number,
  worldRight: number,
  worldBottom: number,
  pad: number,
): number {
  const indices = slot.indices
  const sourceIdx = prep.sourceIdx
  const targetIdx = prep.targetIdx
  const minX = worldLeft - pad
  const maxX = worldRight + pad
  const minY = worldTop - pad
  const maxY = worldBottom + pad
  let appended = 0

  if (prep.straightOnly) {
    for (let n = 0; n < indices.length; n += 1) {
      const i = indices[n]
      const s = nodes[sourceIdx[i]]
      const t = nodes[targetIdx[i]]
      if (!s || !t) continue
      if (
        (s.x < minX && t.x < minX) ||
        (s.x > maxX && t.x > maxX) ||
        (s.y < minY && t.y < minY) ||
        (s.y > maxY && t.y > maxY)
      ) {
        continue
      }
      ctx.moveTo(s.x, s.y)
      ctx.lineTo(t.x, t.y)
      appended += 1
    }
    return appended
  }

  for (let n = 0; n < indices.length; n += 1) {
    const i = indices[n]
    const s = nodes[sourceIdx[i]]
    const t = nodes[targetIdx[i]]
    if (!s || !t) continue
    const offset = prep.curveOffset[i]
    const curvePad = Math.abs(offset) + pad
    if (
      (s.x < worldLeft - curvePad && t.x < worldLeft - curvePad) ||
      (s.x > worldRight + curvePad && t.x > worldRight + curvePad) ||
      (s.y < worldTop - curvePad && t.y < worldTop - curvePad) ||
      (s.y > worldBottom + curvePad && t.y > worldBottom + curvePad)
    ) {
      continue
    }
    ctx.moveTo(s.x, s.y)
    if (offset === 0) {
      ctx.lineTo(t.x, t.y)
    } else {
      const dx = t.x - s.x
      const dy = t.y - s.y
      const dist = Math.max(Math.hypot(dx, dy), 1)
      ctx.quadraticCurveTo((s.x + t.x) / 2 + (-dy / dist) * offset, (s.y + t.y) / 2 + (dx / dist) * offset, t.x, t.y)
    }
    appended += 1
  }
  return appended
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
  worldLeft: number,
  worldTop: number,
  worldRight: number,
  worldBottom: number,
  pad: number,
): void {
  const from = prep.incidentStart[activeIdx]
  const to = prep.incidentStart[activeIdx + 1]
  if (to <= from) return

  const minX = worldLeft - pad
  const maxX = worldRight + pad
  const minY = worldTop - pad
  const maxY = worldBottom + pad

  const buckets = new Map<number, number[]>()
  const drawArrows = to - from <= 250
  const arrowColors = drawArrows ? new Map<string, number[]>() : null
  for (let k = from; k < to; k += 1) {
    const i = prep.incidentEdges[k]
    const s = nodes[prep.sourceIdx[i]]
    const t = nodes[prep.targetIdx[i]]
    if (!s || !t) continue
    const curvePad = prep.straightOnly ? 0 : Math.abs(prep.curveOffset[i])
    if (
      (s.x < minX - curvePad && t.x < minX - curvePad) ||
      (s.x > maxX + curvePad && t.x > maxX + curvePad) ||
      (s.y < minY - curvePad && t.y < minY - curvePad) ||
      (s.y > maxY + curvePad && t.y > maxY + curvePad)
    ) {
      continue
    }
    const key = prep.edgeSlot[i] * 2 + (prep.edges[i].origin === 'inferred' ? 1 : 0)
    const list = buckets.get(key)
    if (list) list.push(i)
    else buckets.set(key, [i])

    if (arrowColors && t.x >= minX - 24 && t.x <= maxX + 24 && t.y >= minY - 24 && t.y <= maxY + 24) {
      const color = prep.edgeColor[i]
      const aList = arrowColors.get(color)
      if (aList) aList.push(i)
      else arrowColors.set(color, [i])
    }
  }

  for (const [key, list] of buckets) {
    const slot = prep.slots[key >> 1]
    ctx.globalAlpha = 0.9
    ctx.strokeStyle = slot.color
    ctx.lineWidth = slot.width / kScale
    ctx.setLineDash((key & 1) === 1 ? dashPattern : EMPTY_DASH)
    ctx.beginPath()
    for (let j = 0; j < list.length; j += 1) appendEdgePath(ctx, nodes, prep, list[j])
    ctx.stroke()
  }
  ctx.setLineDash(EMPTY_DASH)

  if (arrowColors) {
    for (const [color, list] of arrowColors) {
      ctx.fillStyle = color
      ctx.globalAlpha = 0.92
      ctx.beginPath()
      for (let j = 0; j < list.length; j += 1) appendArrowPath(ctx, nodes, prep, list[j], kScale)
      ctx.fill()
    }
  }
  ctx.globalAlpha = 1
}

/**
 * Base canvas: renders background, grid, all edges and all nodes using
 * precomputed color/shape buckets, viewport culling, and zoom-based LOD.
 * Never redrawn on pure hover/selection changes.
 */
function drawBase(): boolean {
  const canvas = canvasRef.value
  const sim = runner
  const prep = framePrep
  if (!canvas || !sim || !prep) return false
  const ctx = canvas.getContext('2d')
  if (!ctx) return false
  const nodes = sim.nodes

  // While a new layout warms up in the runner, keep the previous frame on
  // screen. Only a cold start (nothing painted yet) shows the empty backdrop.
  if (!layoutReady && painted) return false

  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  ctx.fillStyle = '#f7faf8'
  ctx.fillRect(0, 0, width, height)

  if (!layoutReady) return false
  painted = true

  const k = view.k
  const invK = 1 / k
  const kScale = Math.max(k, 0.35)
  const worldLeft = -view.x * invK
  const worldTop = -view.y * invK
  const worldRight = (width - view.x) * invK
  const worldBottom = (height - view.y) * invK
  const edgePad = 3 * invK
  const edgeCount = prep.edgeCount
  const dashPattern = [4 / kScale, 3 / kScale]

  ctx.save()
  ctx.translate(view.x, view.y)
  ctx.scale(k, k)

  drawGrid(ctx, k)

  // During active settling of very dense graphs at overview zoom, skip faint
  // background edges to keep main-thread + GPU rasterization inside the 120 Hz
  // budget; full edges render immediately when settling finishes or user zooms in.
  if (!(settling.value && edgeCount > 35000 && k < 0.45)) {
    const edgeDensityFade = edgeCount > 2500 ? 0.24 : edgeCount > 800 ? 0.42 : 1.0
    const thinOverview = edgeCount > 800

    for (let sIdx = 0; sIdx < prep.slots.length; sIdx += 1) {
      const slot = prep.slots[sIdx]
      ctx.beginPath()
      const appended = appendSlotPath(ctx, nodes, prep, slot, worldLeft, worldTop, worldRight, worldBottom, edgePad)
      if (appended === 0) continue
      ctx.globalAlpha = slot.alphaBase * edgeDensityFade
      ctx.strokeStyle = slot.color
      ctx.lineWidth = (thinOverview ? slot.widthThin : slot.width) / kScale
      ctx.setLineDash(slot.dashed ? dashPattern : EMPTY_DASH)
      ctx.stroke()
    }
    ctx.setLineDash(EMPTY_DASH)
    ctx.globalAlpha = 1
  }

  const minRadius = MIN_NODE_PX * invK
  const nodePad = 4 * invK
  const minWX = worldLeft - nodePad
  const maxWX = worldRight + nodePad
  const minWY = worldTop - nodePad
  const maxWY = worldBottom + nodePad
  const lodWorldThreshold = LOD_STROKE_PX * invK
  const strokeWidth = 1.4 / kScale
  const buckets = prep.nodeBuckets

  for (let b = 0; b < buckets.length; b += 1) {
    const bucket = buckets[b]
    const indices = bucket.indices
    const isDoc = bucket.isDoc
    const bucketMin = Math.max(bucket.minRadius, minRadius)
    const bucketMax = Math.max(bucket.maxRadius, minRadius)
    ctx.fillStyle = bucket.color

    // Pass 1: LOD small nodes (< 3 px screen radius) — fast batched fills,
    // skipping invisible white strokes and rounded corners while preserving
    // square (doc) vs circle (symbol) shape distinction.
    if (bucketMin < lodWorldThreshold) {
      ctx.beginPath()
      let lodCount = 0
      for (let idxPos = 0; idxPos < indices.length; idxPos += 1) {
        const i = indices[idxPos]
        const node = nodes[i]
        if (!node) continue
        const r = node.radius < minRadius ? minRadius : node.radius
        if (r >= lodWorldThreshold) continue
        const nx = node.x
        const ny = node.y
        if (nx + r < minWX || nx - r > maxWX || ny + r < minWY || ny - r > maxWY) continue
        lodCount += 1
        if (isDoc) {
          const size = r * 1.82
          const half = size * 0.5
          ctx.rect(nx - half, ny - half, size, size)
        } else {
          ctx.moveTo(nx + r, ny)
          ctx.arc(nx, ny, r, 0, Math.PI * 2)
        }
      }
      if (lodCount > 0) {
        ctx.fill()
      }
    }

    // Pass 2: Full-detail nodes (>= 3 px screen radius) — crisp rounded
    // corners / circles with batched white strokes.
    if (bucketMax >= lodWorldThreshold) {
      ctx.beginPath()
      let crispCount = 0
      for (let idxPos = 0; idxPos < indices.length; idxPos += 1) {
        const i = indices[idxPos]
        const node = nodes[i]
        if (!node) continue
        const r = node.radius < minRadius ? minRadius : node.radius
        if (r < lodWorldThreshold) continue
        const nx = node.x
        const ny = node.y
        if (nx + r < minWX || nx - r > maxWX || ny + r < minWY || ny - r > maxWY) continue
        crispCount += 1
        if (isDoc) {
          appendRoundedRectSubpath(ctx, nx, ny, r * 1.82, Math.max(3, r * 0.42))
        } else {
          ctx.moveTo(nx + r, ny)
          ctx.arc(nx, ny, r, 0, Math.PI * 2)
        }
      }
      if (crispCount > 0) {
        ctx.fill()
        ctx.lineWidth = strokeWidth
        ctx.strokeStyle = 'rgba(255, 255, 255, 0.94)'
        ctx.stroke()
      }
    }
  }

  ctx.restore()
  return true
}

function drawOverlayNode(
  ctx: CanvasRenderingContext2D,
  node: SimNode,
  prep: GraphPrep,
  i: number,
  radius: number,
  kScale: number,
  isSelected: boolean,
  isActive: boolean,
  isHighlighted: boolean,
): void {
  const isDoc = prep.nodeDoc[i] === 1
  if (isDoc) {
    drawRoundedRectPath(ctx, node.x, node.y, radius * 1.82, Math.max(3, radius * 0.42))
  } else {
    ctx.beginPath()
    ctx.arc(node.x, node.y, radius, 0, Math.PI * 2)
  }
  ctx.fillStyle = prep.nodeColor[i]
  ctx.fill()
  ctx.lineWidth = (isSelected ? 2.4 : 1.4) / kScale
  ctx.strokeStyle = isSelected ? '#143d27' : 'rgba(255, 255, 255, 0.94)'
  ctx.stroke()

  if (isHighlighted && !isSelected) {
    ctx.beginPath()
    ctx.arc(node.x, node.y, radius + 4.5 / kScale, 0, Math.PI * 2)
    ctx.strokeStyle = '#eab308'
    ctx.lineWidth = 2 / kScale
    ctx.stroke()
  }

  if (isSelected || isActive) {
    const ringR = radius + 4 / kScale
    if (isDoc) {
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

function getLabelWidth(ctx: CanvasRenderingContext2D, prep: GraphPrep, idx: number): number {
  if (!labelWidthCache || labelWidthCache.prep !== prep) {
    labelWidthCache = { prep, widths: new Float32Array(prep.ids.length).fill(-1) }
  }
  const cached = labelWidthCache.widths[idx]
  if (cached >= 0) return cached
  const measured = ctx.measureText(prep.labels[idx]).width
  labelWidthCache.widths[idx] = measured
  return measured
}

/**
 * Overlay canvas: renders active dimming wash, active incident edges/arrows,
 * active/selected/neighbor nodes, highlight rings, and screen-space labels.
 */
function drawOverlay(): void {
  const overlay = overlayCanvasRef.value
  const sim = runner
  const prep = framePrep
  if (!overlay) return
  const ctx = overlay.getContext('2d')
  if (!ctx) return

  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  ctx.clearRect(0, 0, width, height)

  if (!layoutReady || !sim || !prep) return

  const nodes = sim.nodes
  const k = view.k
  const invK = 1 / k
  const kScale = Math.max(k, 0.35)
  const worldLeft = -view.x * invK
  const worldTop = -view.y * invK
  const worldRight = (width - view.x) * invK
  const worldBottom = (height - view.y) * invK
  const minRadius = MIN_NODE_PX * invK
  const nodePad = 8 * invK
  const minWX = worldLeft - nodePad
  const maxWX = worldRight + nodePad
  const minWY = worldTop - nodePad
  const maxWY = worldBottom + nodePad

  const activeId = hoverId.value ?? props.selectedId
  const activeIdx = activeId ? (sim.indexById.get(activeId) ?? -1) : -1
  const selectedIdx = props.selectedId ? (sim.indexById.get(props.selectedId) ?? -1) : -1
  const activeNeighbors = neighborsFor(activeId)
  const highlights = highlightSet.value
  const dashPattern = [4 / kScale, 3 / kScale]

  if (activeId !== null) {
    // Single viewport wash dims non-active base graph without redrawing 10k nodes / 54k edges.
    ctx.fillStyle = 'rgba(247, 250, 248, 0.84)'
    ctx.fillRect(0, 0, width, height)
  }

  ctx.save()
  ctx.translate(view.x, view.y)
  ctx.scale(k, k)

  if (activeId !== null) {
    if (activeIdx >= 0) {
      drawActiveEdges(ctx, nodes, prep, activeIdx, dashPattern, kScale, worldLeft, worldTop, worldRight, worldBottom, nodePad)
    }

    const overlayIndices = new Set<number>()
    if (activeIdx >= 0) {
      const from = prep.incidentStart[activeIdx]
      const to = prep.incidentStart[activeIdx + 1]
      for (let edgeCursor = from; edgeCursor < to; edgeCursor += 1) {
        const edgeIdx = prep.incidentEdges[edgeCursor]
        const si = prep.sourceIdx[edgeIdx]
        const ti = prep.targetIdx[edgeIdx]
        if (si !== activeIdx && si >= 0) overlayIndices.add(si)
        if (ti !== activeIdx && ti >= 0) overlayIndices.add(ti)
      }
    }
    for (const id of highlights) {
      const idx = sim.indexById.get(id)
      if (idx !== undefined && idx !== activeIdx && idx !== selectedIdx) {
        overlayIndices.add(idx)
      }
    }

    for (const i of overlayIndices) {
      if (i === activeIdx || i === selectedIdx) continue
      if (prep.hasInfo[i] === 0) continue
      const node = nodes[i]
      if (!node) continue
      const r = node.radius < minRadius ? minRadius : node.radius
      if (node.x + r < minWX || node.x - r > maxWX || node.y + r < minWY || node.y - r > maxWY) continue
      drawOverlayNode(ctx, node, prep, i, r, kScale, false, false, highlights.has(node.id))
    }

    if (selectedIdx >= 0 && selectedIdx !== activeIdx && prep.hasInfo[selectedIdx] !== 0) {
      const node = nodes[selectedIdx]
      if (node) {
        const r = node.radius < minRadius ? minRadius : node.radius
        if (node.x + r >= minWX && node.x - r <= maxWX && node.y + r >= minWY && node.y - r <= maxWY) {
          drawOverlayNode(ctx, node, prep, selectedIdx, r, kScale, true, false, highlights.has(node.id))
        }
      }
    }

    if (activeIdx >= 0 && prep.hasInfo[activeIdx] !== 0) {
      const node = nodes[activeIdx]
      if (node) {
        const r = node.radius < minRadius ? minRadius : node.radius
        if (node.x + r >= minWX && node.x - r <= maxWX && node.y + r >= minWY && node.y - r <= maxWY) {
          drawOverlayNode(
            ctx,
            node,
            prep,
            activeIdx,
            r,
            kScale,
            activeIdx === selectedIdx,
            true,
            highlights.has(node.id),
          )
        }
      }
    }
  } else if (highlights.size > 0) {
    ctx.beginPath()
    let ringCount = 0
    const ringOffset = 4.5 / kScale
    for (const id of highlights) {
      const idx = sim.indexById.get(id)
      if (idx === undefined || prep.hasInfo[idx] === 0) continue
      const node = nodes[idx]
      if (!node) continue
      const r = (node.radius < minRadius ? minRadius : node.radius) + ringOffset
      if (node.x + r < minWX || node.x - r > maxWX || node.y + r < minWY || node.y - r > maxWY) continue
      ctx.moveTo(node.x + r, node.y)
      ctx.arc(node.x, node.y, r, 0, Math.PI * 2)
      ringCount += 1
    }
    if (ringCount > 0) {
      ctx.strokeStyle = '#eab308'
      ctx.lineWidth = 2 / kScale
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
  const pickLabel = (idx: number): void => {
    if (idx < 0 || chosen.length >= LABEL_LIMIT || picked.has(idx) || prep.hasInfo[idx] === 0) return
    picked.add(idx)
    chosen.push(idx)
  }
  pickLabel(selectedIdx)
  pickLabel(activeIdx)
  for (const id of highlights) {
    if (chosen.length >= LABEL_LIMIT) break
    const idx = sim.indexById.get(id)
    if (idx !== undefined) pickLabel(idx)
  }
  const order = prep.order
  for (let n = 0; n < order.length && chosen.length < LABEL_LIMIT; n += 1) pickLabel(order[n])

  const occupied: Array<{ x1: number; y1: number; x2: number; y2: number }> = []
  const nextVisibleLabels = new Set<number>()
  const isSettling = settling.value
  const enterPad = isSettling ? 10 : 4
  const keepPad = isSettling ? -2 : 0

  for (let c = 0; c < chosen.length; c += 1) {
    const i = chosen[c]
    const node = nodes[i]
    if (!node) continue
    const isActive = i === activeIdx
    const isSelected = i === selectedIdx
    const isHighlighted = highlights.has(node.id)
    const isActiveNeighbor = activeId !== null && activeNeighbors.has(node.id)

    if (!isActive && !isSelected && !isHighlighted && !(isActiveNeighbor && k >= 0.7) && prep.degrees[i] < minDegreeForZoom) {
      continue
    }

    const sx = node.x * k + view.x
    const sy = node.y * k + view.y
    if (sx < -120 || sx > width + 120 || sy < -24 || sy > height + 24) continue

    const dimmed = activeId !== null && !isActiveNeighbor && !isHighlighted
    const text = prep.labels[i]
    // Snap text origin to integer CSS pixels to prevent sub-pixel font shimmer.
    const tx = Math.round(sx + node.radius * k + 6)
    const ty = Math.round(sy)
    const textWidth = getLabelWidth(ctx, prep, i)
    const box = { x1: tx - 4, y1: ty - 9, x2: tx + textWidth + 6, y2: ty + 9 }

    if (!isActive && !isSelected) {
      // Hysteresis deadband: a hidden label needs extra clear margin to appear,
      // while an already-visible label stays until a genuine overlap occurs.
      const pad = prevVisibleLabels.has(i) ? keepPad : enterPad
      let overlaps = false
      for (let o = 0; o < occupied.length; o += 1) {
        const item = occupied[o]
        if (
          box.x1 - pad < item.x2 &&
          box.x2 + pad > item.x1 &&
          box.y1 - pad < item.y2 &&
          box.y2 + pad > item.y1
        ) {
          overlaps = true
          break
        }
      }
      if (overlaps) continue
    }
    occupied.push(box)
    nextVisibleLabels.add(i)

    if (isActive || isSelected || isHighlighted) {
      ctx.globalAlpha = 0.96
      ctx.fillStyle = isSelected ? '#ecfdf3' : isHighlighted ? '#fefce8' : 'rgba(255, 255, 255, 0.94)'
      ctx.strokeStyle = isSelected ? '#86efac' : isHighlighted ? '#fde047' : '#d5dfd9'
      ctx.lineWidth = 1
      ctx.beginPath()
      if (typeof ctx.roundRect === 'function') {
        ctx.roundRect(box.x1, box.y1, box.x2 - box.x1, box.y2 - box.y1, 5)
      } else {
        ctx.rect(box.x1, box.y1, box.x2 - box.x1, box.y2 - box.y1)
      }
      ctx.fill()
      ctx.stroke()
      ctx.fillStyle = isSelected ? '#14532d' : '#1f2d26'
      ctx.fillText(text, tx + 1, ty)
    } else {
      ctx.globalAlpha = dimmed ? 0.18 : 0.92
      ctx.lineWidth = 3
      ctx.strokeStyle = 'rgba(247, 250, 248, 0.94)'
      ctx.strokeText(text, tx, ty)
      ctx.fillStyle = '#33413a'
      ctx.fillText(text, tx, ty)
    }
  }
  prevVisibleLabels = nextVisibleLabels
  ctx.globalAlpha = 1
}

function drawLayers(base: boolean, overlay: boolean): void {
  const drewGraph = base && drawBase()
  if (overlay) drawOverlay()

  const timing = layoutTiming
  if (!drewGraph || !timing?.receivedFrame) return
  if (!timing.firstFrameDrawn) {
    timing.firstFrameDrawn = true
    layoutSummary('first frame drawn', timing.startedAt, { nodes: timing.nodes, edges: timing.edges })
  }
  if (runner?.alpha === 0) {
    layoutSummary('settled', timing.startedAt, timing.ticks === undefined ? {} : { ticks: timing.ticks })
    layoutTiming = null
  }
}

function flushFrame(): void {
  drawRaf = 0

  if (pendingPin) {
    runner?.pin(pendingPin.id, pendingPin.x, pendingPin.y)
    pendingPin = null
  }

  if (dirtyPick) {
    dirtyPick = false
    if (!dragNode && !panning) {
      const hit = pick(lastPointerX, lastPointerY)
      if (canvasRef.value) canvasRef.value.style.cursor = hit ? 'pointer' : 'grab'
      const next = hit?.id ?? null
      if (next !== hoverId.value) {
        hoverId.value = next
        dirtyOverlay = true
      }
      if (tooltipRef.value) {
        updateTooltipPosition(lastPointerX, lastPointerY)
      }
    }
  }

  const base = dirtyBase
  const overlay = dirtyOverlay
  dirtyBase = false
  dirtyOverlay = false
  drawLayers(base, overlay)
}

function scheduleDraw(opts: { base?: boolean; overlay?: boolean; pick?: boolean }): void {
  if (opts.base) dirtyBase = true
  if (opts.overlay) dirtyOverlay = true
  if (opts.pick) dirtyPick = true
  if (drawRaf !== 0) return
  drawRaf = requestAnimationFrame(flushFrame)
}

function snapshotPositions(): void {
  if (!runner || !layoutReady) return
  const nodes = runner.nodes
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    positionMemory.set(node.id, { x: node.x, y: node.y })
  }
}

function sameNodeOrderAndIds(prevIds: string[], nextNodes: GraphNode[]): boolean {
  if (prevIds.length !== nextNodes.length) return false
  for (let i = 0; i < prevIds.length; i += 1) {
    if (prevIds[i] !== nextNodes[i].id) return false
  }
  return true
}

function ensureRunner(): LayoutRunner {
  if (runner) return runner
  runner = new ForceLayoutRunner()
  runner.onFrame = (ticks) => {
    // The runner only ever reports simulated positions, so the first frame it
    // delivers is safe to paint.
    layoutReady = true
    if (layoutTiming) {
      layoutTiming.receivedFrame = true
      layoutTiming.ticks = ticks
    }
    if (pendingFit || followFit) {
      updateFitView()
      if (runner?.alpha === 0) {
        endFollowFit()
      }
    }
    scheduleDraw({ base: true, overlay: true })
  }
  runner.onReady = () => {
    layoutReady = true
    if (!pendingFit) return
    pendingFit = false
    followFit = true
    updateFitView()
    scheduleDraw({ base: true, overlay: true })
  }
  runner.onStateChange = (state) => {
    const wasSettling = settling.value
    settling.value = state.settling
    paused.value = state.paused
    emit('layoutState', { settling: state.settling, paused: state.paused })
    if (wasSettling && !state.settling) {
      scheduleDraw({ base: true, overlay: true })
    }
  }
  return runner
}

function rebuild(
  keepPositions = true,
  autoFit = false,
  initialAlpha = 1,
  previousOverride?: Float32Array,
  startedAt = layoutNow(),
): void {
  let previous = previousOverride
  if (previous === undefined && keepPositions && runner && layoutReady) {
    snapshotPositions()
    previous = collectPreviousPositions(runner.nodes, props.nodes, positionMemory).flat
  }

  const activeRunner = ensureRunner()
  pendingFit = autoFit && props.nodes.length > 0
  // A re-layout keeps whatever camera the user has; only the first load follows
  // the simulation from its seed, and only until it rests.
  followFit = false
  // A seeded-from-previous layout is already a physics state, so it may be
  // painted at once; a fresh seed is only a snapshot of the cloud and waits for
  // the first warm-up frame from the runner.
  layoutReady = previous !== undefined

  if (!framePrep || props.nodes !== lastNodesRef || props.edges !== lastEdgesRef) {
    framePrep = buildPrep(props.edges, props.nodes)
  }
  labelWidthCache = null
  prevVisibleLabels.clear()
  neighborCache = null
  hoverId.value = null
  pendingPin = null
  lastNodesRef = props.nodes
  lastEdgesRef = props.edges
  lastNodeIds = framePrep.ids

  const nodeCount = props.nodes.length
  layoutTiming = nodeCount > 0 && layoutTraceLevel() !== 'off'
    ? {
        startedAt,
        nodes: nodeCount,
        edges: framePrep.edgeSrc.length,
        receivedFrame: false,
        firstFrameDrawn: false,
      }
    : null
  activeRunner.build({
    ids: framePrep.ids,
    radius: framePrep.radius,
    degree: framePrep.degrees,
    edgeSrc: framePrep.edgeSrc,
    edgeDst: framePrep.edgeDst,
    edgeWeight: framePrep.edgeWeight,
    width: WORLD_WIDTH,
    height: WORLD_HEIGHT,
    previous,
    initialAlpha,
    clusterId: framePrep.clusterId,
    clusterCount: framePrep.clusterCount,
    // Warm-up budget: the first paint only needs the graph to look like it is
    // already moving, and large graphs cost the most per tick, so they get the
    // shortest budget.
    preTicks: nodeCount > 2500 ? 6 : nodeCount > 1200 ? 8 : 12,
  })
  // Frame an existing layout right away; a fresh one is framed by `onReady`
  // once the first physics frame lands.
  if (pendingFit && layoutReady) {
    updateFitView()
  }
  scheduleDraw({ base: true, overlay: true })
}

function syncGraphProps(): void {
  const startedAt = layoutNow()
  const fitRequested = props.fitRequest !== lastFitRequest
  if (props.nodes === lastNodesRef && props.edges === lastEdgesRef) return
  lastFitRequest = props.fitRequest

  if (runner && lastNodeIds.length > 0 && sameNodeOrderAndIds(lastNodeIds, props.nodes)) {
    // The node set is unchanged, so rebuild GraphPrep and keep the current
    // simulation. A requested fit still applies to this updated graph view.
    framePrep = buildPrep(props.edges, props.nodes)
    labelWidthCache = null
    neighborCache = null
    lastNodesRef = props.nodes
    lastEdgesRef = props.edges
    if (fitRequested) fit()
    scheduleDraw({ base: true, overlay: true })
    return
  }

  // Node set changed (initial load, group toggle, hideIsolated, focus, or payload change).
  snapshotPositions()
  const prevNodes = layoutReady && runner ? runner.nodes : []
  const prevInfo = collectPreviousPositions(prevNodes, props.nodes, positionMemory)
  if (prevInfo.matched === 0) {
    // Fresh dataset (e.g. initial load after empty mount, or disjoint scope).
    rebuild(false, true, 1, undefined, startedAt)
    return
  }
  const coverage = prevInfo.matched / Math.max(1, prevInfo.total)
  if (coverage >= 0.7) {
    // View filter (group toggle / hideIsolated / focus): preserve camera and gently relax.
    const alpha = prevInfo.matched === prevInfo.total ? 0.2 : 0.35
    rebuild(true, fitRequested, alpha, prevInfo.flat, startedAt)
    return
  }
  // Mostly brand-new nodes (e.g. limit raised 1000 -> 10000): clear old positions
  // so initial load and explicit relayout start from the exact same deterministic seed.
  positionMemory.clear()
  rebuild(false, true, 1, undefined, startedAt)
}

function resize(): void {
  const wrap = wrapRef.value
  const canvas = canvasRef.value
  const overlay = overlayCanvasRef.value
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
  const backingW = Math.round(width * dpr)
  const backingH = Math.round(height * dpr)
  canvas.width = backingW
  canvas.height = backingH
  canvas.style.width = `${width}px`
  canvas.style.height = `${height}px`
  if (overlay) {
    overlay.width = backingW
    overlay.height = backingH
    overlay.style.width = `${width}px`
    overlay.style.height = `${height}px`
  }
  if (previousWidth !== width || previousHeight !== height) {
    setView({
      ...view,
      x: view.x + (width - previousWidth) / 2,
      y: view.y + (height - previousHeight) / 2,
    })
  }
}

function updateFitView(): void {
  const nodes = runner?.nodes
  if (!nodes || nodes.length === 0) return
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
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
  const k = clamp(Math.min((width - pad * 2) / boxWidth, (height - pad * 2) / boxHeight), MIN_ZOOM, 1.55)
  setView({
    k,
    x: width / 2 - ((minX + maxX) / 2) * k,
    y: height / 2 - ((minY + maxY) / 2) * k,
  })
}

/**
 * Frame the whole graph: the default view is an overview, so every node lands
 * inside the viewport and the user zooms in from there.
 */
function fit(): void {
  updateFitView()
  scheduleDraw({ base: true, overlay: true })
}

/**
 * Hands the viewport to the user: the layout stops re-framing, so a pan or zoom
 * survives the next physics frame.
 */
function takeView(): void {
  pendingFit = false
  endFollowFit()
}

function zoomBy(factor: number): void {
  takeView()
  const cx = width / 2
  const cy = height / 2
  const nextK = clamp(view.k * factor, MIN_ZOOM, MAX_ZOOM)
  const ratio = nextK / view.k
  setView(
    {
      k: nextK,
      x: cx - (cx - view.x) * ratio,
      y: cy - (cy - view.y) * ratio,
    },
    true,
  )
  scheduleDraw({ base: true, overlay: true })
}

function panTo(id: string): void {
  takeView()
  const node = runner?.nodeById.get(id)
  if (!node) return
  if (animRaf) cancelAnimationFrame(animRaf)
  const targetK = Math.max(view.k, 1.05)
  const targetX = width / 2 - node.x * targetK
  const targetY = height / 2 - node.y * targetK
  const start = { ...view }
  const startTime = performance.now()
  const duration = 260

  const animate = (now: number) => {
    const t = Math.min(1, (now - startTime) / duration)
    const ease = 1 - Math.pow(1 - t, 3)
    setView(
      {
        k: start.k + (targetK - start.k) * ease,
        x: start.x + (targetX - start.x) * ease,
        y: start.y + (targetY - start.y) * ease,
      },
      t >= 1,
    )
    if (drawRaf !== 0) {
      cancelAnimationFrame(drawRaf)
      drawRaf = 0
    }
    dirtyBase = false
    dirtyOverlay = false
    drawLayers(true, true)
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
    wx: (px - view.x) / view.k,
    wy: (py - view.y) / view.k,
  }
}

function pick(px: number, py: number): SimNode | null {
  const nodes = runner?.nodes
  if (!nodes || nodes.length === 0) return null
  const k = view.k
  const wx = (px - view.x) / k
  const wy = (py - view.y) / k
  const minHitRadius = 9 / k
  const maxHitR = Math.max(60, minHitRadius)
  let best: SimNode | null = null
  let bestDistSq = Infinity
  for (let i = 0; i < nodes.length; i += 1) {
    const node = nodes[i]
    const dx = node.x - wx
    if (dx > maxHitR || dx < -maxHitR) continue
    const dy = node.y - wy
    if (dy > maxHitR || dy < -maxHitR) continue
    const hitRadius = node.radius + 4 > minHitRadius ? node.radius + 4 : minHitRadius
    const d2 = dx * dx + dy * dy
    if (d2 < hitRadius * hitRadius && d2 < bestDistSq) {
      best = node
      bestDistSq = d2
    }
  }
  return best
}

function onPointerDown(event: PointerEvent): void {
  if (event.button !== 0) return
  const { px, py } = pointerPosition(event)
  lastPointerX = px
  lastPointerY = py
  canvasRef.value?.setPointerCapture(event.pointerId)
  downX = px
  downY = py
  lastX = px
  lastY = py
  moved = false
  const hit = pick(px, py)
  if (hit) {
    dragNode = hit
    interacting.value = true
    if (hoverId.value !== hit.id) {
      hoverId.value = hit.id
      scheduleDraw({ overlay: true })
    }
  } else {
    panning = true
    interacting.value = true
    canvasRef.value?.style.setProperty('cursor', 'grabbing')
  }
}

function onPointerMove(event: PointerEvent): void {
  const { px, py, wx, wy } = pointerPosition(event)
  lastPointerX = px
  lastPointerY = py
  if (dragNode) {
    if (!moved) {
      if (Math.hypot(px - downX, py - downY) <= 3) return
      moved = true
      takeView()
    }
    dragNode.x = wx
    dragNode.y = wy
    dragNode.vx = 0
    dragNode.vy = 0
    pendingPin = { id: dragNode.id, x: wx, y: wy }
    scheduleDraw({ base: true, overlay: true })
    return
  }
  if (panning) {
    if (!moved && Math.hypot(px - downX, py - downY) > 3) {
      moved = true
      takeView()
    }
    setView({ ...view, x: view.x + (px - lastX), y: view.y + (py - lastY) })
    lastX = px
    lastY = py
    scheduleDraw({ base: true, overlay: true })
    return
  }
  lastX = px
  lastY = py
  if (tooltipRef.value) {
    updateTooltipPosition(px, py)
  }
  scheduleDraw({ pick: true })
}

function onPointerUp(event: PointerEvent): void {
  if (canvasRef.value?.hasPointerCapture(event.pointerId)) {
    canvasRef.value.releasePointerCapture(event.pointerId)
  }
  if (dragNode) {
    const releasedId = dragNode.id
    if (moved) {
      if (pendingPin) {
        runner?.pin(pendingPin.id, pendingPin.x, pendingPin.y)
        pendingPin = null
      }
      runner?.unpin(releasedId)
    } else {
      pendingPin = null
      if (event.type === 'pointerup') emit('select', releasedId)
    }
    dragNode = null
    scheduleDraw({ overlay: true, pick: true })
  } else if (panning) {
    if (!moved && event.type === 'pointerup') emit('select', null)
  }
  panning = false
  interacting.value = false
  if (canvasRef.value) canvasRef.value.style.cursor = 'grab'
}

function onPointerLeave(): void {
  dirtyPick = false
  if (hoverId.value !== null && !dragNode) {
    hoverId.value = null
    scheduleDraw({ overlay: true })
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
  takeView()
  const { px, py } = pointerPosition(event)
  const factor = Math.exp(-event.deltaY * 0.0015)
  const nextK = clamp(view.k * factor, MIN_ZOOM, MAX_ZOOM)
  const ratio = nextK / view.k
  setView({
    k: nextK,
    x: px - (px - view.x) * ratio,
    y: py - (py - view.y) * ratio,
  })
  scheduleDraw({ base: true, overlay: true })
}

function relayout(startedAt = layoutNow()): void {
  if (animRaf) {
    cancelAnimationFrame(animRaf)
    animRaf = 0
  }
  dragNode = null
  pendingPin = null
  positionMemory.clear()
  rebuild(false, true, 1, undefined, startedAt)
}

function pause(): void {
  runner?.pause()
}

function resume(): void {
  runner?.resume()
}

watch(
  () => [props.nodes, props.edges, props.fitRequest] as const,
  () => syncGraphProps(),
)

watch(
  () => [props.selectedId, props.highlightIds],
  () => scheduleDraw({ overlay: true }),
)

onMounted(() => {
  resize()
  if (wrapRef.value) {
    resizeObserver = new ResizeObserver(() => {
      resize()
      scheduleDraw({ base: true, overlay: true })
    })
    resizeObserver.observe(wrapRef.value)
  }
  rebuild(false, true, 1)
})

onBeforeUnmount(() => {
  if (drawRaf) cancelAnimationFrame(drawRaf)
  drawRaf = 0
  if (animRaf) cancelAnimationFrame(animRaf)
  animRaf = 0
  resizeObserver?.disconnect()
  runner?.dispose()
  runner = null
  framePrep = null
  neighborCache = null
  labelWidthCache = null
  prevVisibleLabels.clear()
  positionMemory.clear()
})

defineExpose({
  fit,
  panTo,
  zoomIn: () => zoomBy(1.25),
  zoomOut: () => zoomBy(0.8),
  relayout,
  pause,
  resume,
  settling,
  paused,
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

.graph-canvas__overlay {
  display: block;
  left: 0;
  pointer-events: none;
  position: absolute;
  top: 0;
  z-index: 1;
}

.graph-tooltip {
  background: rgba(255, 255, 255, 0.96);
  backdrop-filter: blur(8px);
  border: 1px solid #d5e2da;
  border-radius: 8px;
  box-shadow: 0 6px 20px rgba(23, 37, 30, 0.12);
  left: 0;
  max-width: 248px;
  padding: 8px 10px;
  pointer-events: none;
  position: absolute;
  top: 0;
  will-change: transform;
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

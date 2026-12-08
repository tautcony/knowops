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
import { computed, onBeforeUnmount, onMounted, ref, shallowRef, watch } from 'vue'
import type { GraphEdge, GraphNode } from '../api/graph'
import { ForceLayout, nodeRadius, type SimNode } from '../utils/forceLayout'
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
const layout = shallowRef<ForceLayout | null>(null)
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

function edgePairKey(a: string, b: string): string {
  return a < b ? `${a}|${b}` : `${b}|${a}`
}

function draw(): void {
  const canvas = canvasRef.value
  const sim = layout.value
  if (!canvas || !sim) return
  const ctx = canvas.getContext('2d')
  if (!ctx) return

  ctx.setTransform(dpr, 0, 0, dpr, 0, 0)
  ctx.clearRect(0, 0, width, height)
  ctx.fillStyle = '#f7faf8'
  ctx.fillRect(0, 0, width, height)

  const infos = infoMap.value
  const nodeMap = new Map(sim.nodes.map((node) => [node.id, node]))
  const activeId = hoverId.value ?? props.selectedId
  const activeNeighbors = new Set<string>()
  if (activeId) {
    activeNeighbors.add(activeId)
    for (const edge of props.edges) {
      if (edge.source === activeId) activeNeighbors.add(edge.target)
      if (edge.target === activeId) activeNeighbors.add(edge.source)
    }
  }
  const k = view.value.k
  const highlights = highlightSet.value

  // Precompute parallel edge offsets
  const pairTotals = new Map<string, number>()
  for (const edge of props.edges) {
    if (edge.source === edge.target) continue
    const key = edgePairKey(edge.source, edge.target)
    pairTotals.set(key, (pairTotals.get(key) ?? 0) + 1)
  }
  const pairSeen = new Map<string, number>()

  ctx.save()
  ctx.translate(view.value.x, view.value.y)
  ctx.scale(k, k)

  drawGrid(ctx, k)

  const edgeDensityFade = props.edges.length > 2500 ? 0.24 : props.edges.length > 800 ? 0.42 : 1.0
  const thinOverview = props.edges.length > 800
  const skipInactiveDash = props.edges.length > 1500

  for (const edge of props.edges) {
    const source = nodeMap.get(edge.source)
    const target = nodeMap.get(edge.target)
    if (!source || !target || source.id === target.id) continue

    const key = edgePairKey(edge.source, edge.target)
    const total = pairTotals.get(key) ?? 1
    const idx = pairSeen.get(key) ?? 0
    pairSeen.set(key, idx + 1)

    const isActive = activeId !== null && (edge.source === activeId || edge.target === activeId)
    const baseAlpha = (edge.type === 'declares' ? 0.22 : 0.38) * edgeDensityFade
    ctx.globalAlpha = activeId ? (isActive ? 0.9 : 0.04) : baseAlpha
    ctx.strokeStyle = colorForEdge(edge.type)
    const baseWidth = thinOverview && !isActive ? 0.62 : 0.85 + Math.min(2.0, Math.log2(1 + edge.weight) * 0.65)
    ctx.lineWidth = baseWidth / Math.max(k, 0.35)

    let ctrlX = (source.x + target.x) / 2
    let ctrlY = (source.y + target.y) / 2
    let curved = false

    if (total > 1) {
      curved = true
      const dx = target.x - source.x
      const dy = target.y - source.y
      const dist = Math.max(Math.hypot(dx, dy), 1)
      const dirSign = edge.source < edge.target ? 1 : -1
      const offsetRank = idx - (total - 1) / 2
      const curveOffset = offsetRank * 18 * dirSign
      ctrlX += (-dy / dist) * curveOffset
      ctrlY += (dx / dist) * curveOffset
    }

    ctx.beginPath()
    if (edge.origin === 'inferred' && (isActive || !skipInactiveDash)) {
      ctx.setLineDash([4 / Math.max(k, 0.35), 3 / Math.max(k, 0.35)])
    } else {
      ctx.setLineDash([])
    }
    ctx.moveTo(source.x, source.y)
    if (curved) {
      ctx.quadraticCurveTo(ctrlX, ctrlY, target.x, target.y)
    } else {
      ctx.lineTo(target.x, target.y)
    }
    ctx.stroke()
    ctx.setLineDash([])

    if (isActive) {
      drawArrow(ctx, curved ? ctrlX : source.x, curved ? ctrlY : source.y, target, colorForEdge(edge.type), k)
    }
  }
  ctx.globalAlpha = 1

  for (const node of sim.nodes) {
    const info = infos.get(node.id)
    if (!info) continue
    const isActive = node.id === activeId
    const isSelected = node.id === props.selectedId
    const isHighlighted = highlights.has(node.id)
    const dimmed = activeId !== null && !activeNeighbors.has(node.id) && !isHighlighted
    ctx.globalAlpha = dimmed ? 0.16 : 1

    const color = colorForGroup(info.kind, info.group)
    if (info.kind === 'doc') {
      const size = node.radius * 1.82
      drawRoundedRectPath(ctx, node.x, node.y, size, Math.max(3, node.radius * 0.42))
    } else {
      ctx.beginPath()
      ctx.arc(node.x, node.y, node.radius, 0, Math.PI * 2)
    }

    ctx.fillStyle = color
    ctx.fill()
    ctx.lineWidth = (isSelected ? 2.4 : 1.4) / Math.max(k, 0.35)
    ctx.strokeStyle = isSelected ? '#143d27' : 'rgba(255, 255, 255, 0.94)'
    ctx.stroke()

    if (isHighlighted && !isSelected) {
      ctx.beginPath()
      ctx.arc(node.x, node.y, node.radius + 4.5 / Math.max(k, 0.35), 0, Math.PI * 2)
      ctx.strokeStyle = '#eab308'
      ctx.lineWidth = 2 / Math.max(k, 0.35)
      ctx.stroke()
    }

    if (isSelected || isActive) {
      const ringR = node.radius + 4 / Math.max(k, 0.35)
      if (info.kind === 'doc') {
        drawRoundedRectPath(ctx, node.x, node.y, ringR * 1.88, Math.max(4, ringR * 0.44))
      } else {
        ctx.beginPath()
        ctx.arc(node.x, node.y, ringR, 0, Math.PI * 2)
      }
      ctx.strokeStyle = isSelected ? '#258252' : 'rgba(37, 130, 82, 0.55)'
      ctx.lineWidth = (isSelected ? 1.8 : 1.3) / Math.max(k, 0.35)
      ctx.stroke()
    }
  }
  ctx.restore()

  // Screen-space labels with smart collision avoidance and pill badges for active/selected nodes
  ctx.textBaseline = 'middle'
  ctx.font = '11px -apple-system, BlinkMacSystemFont, "Segoe UI", Roboto, sans-serif'
  const minDegreeForZoom = k >= 1.8 ? 0 : k >= 1.25 ? 2 : k >= 0.85 ? 5 : 8

  const labels = sim.nodes
    .filter((node) => infos.has(node.id))
    .sort((a, b) => {
      const aPri = a.id === props.selectedId || a.id === activeId ? 10000 : highlights.has(a.id) ? 5000 : 0
      const bPri = b.id === props.selectedId || b.id === activeId ? 10000 : highlights.has(b.id) ? 5000 : 0
      if (aPri !== bPri) return bPri - aPri
      return (infos.get(b.id)?.degree ?? 0) - (infos.get(a.id)?.degree ?? 0)
    })
    .slice(0, 90)

  const occupied: Array<{ x1: number; y1: number; x2: number; y2: number }> = []

  for (const node of labels) {
    const info = infos.get(node.id)
    if (!info) continue
    const isActive = node.id === activeId
    const isSelected = node.id === props.selectedId
    const isHighlighted = highlights.has(node.id)
    const isActiveNeighbor = activeId !== null && activeNeighbors.has(node.id)

    if (!isActive && !isSelected && !isHighlighted && !(isActiveNeighbor && k >= 0.7) && info.degree < minDegreeForZoom) {
      continue
    }

    const sx = node.x * k + view.value.x
    const sy = node.y * k + view.value.y
    if (sx < -120 || sx > width + 120 || sy < -24 || sy > height + 24) continue

    const dimmed = activeId !== null && !activeNeighbors.has(node.id) && !isHighlighted
    const text = truncateLabel(info.label)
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

function drawArrow(
  ctx: CanvasRenderingContext2D,
  fromX: number,
  fromY: number,
  target: SimNode,
  color: string,
  k: number,
): void {
  const angle = Math.atan2(target.y - fromY, target.x - fromX)
  const tipX = target.x - Math.cos(angle) * (target.radius + 1.5)
  const tipY = target.y - Math.sin(angle) * (target.radius + 1.5)
  const size = 5.5 / Math.max(k, 0.35)
  ctx.beginPath()
  ctx.moveTo(tipX, tipY)
  ctx.lineTo(tipX - Math.cos(angle - 0.38) * size, tipY - Math.sin(angle - 0.38) * size)
  ctx.lineTo(tipX - Math.cos(angle + 0.38) * size, tipY - Math.sin(angle + 0.38) * size)
  ctx.closePath()
  ctx.fillStyle = color
  ctx.globalAlpha = 0.92
  ctx.fill()
}

function rebuild(keepPositions = true, autoFit = false): void {
  cancelSliceSettle()
  const previous = keepPositions
    ? new Map((layout.value?.nodes ?? []).map((node) => [node.id, { x: node.x, y: node.y }]))
    : undefined
  const sim = new ForceLayout(
    props.nodes.map((node) => ({ id: node.id, radius: nodeRadius(node.degree), degree: node.degree })),
    props.edges.map((edge) => ({ source: edge.source, target: edge.target, weight: edge.weight })),
    width,
    height,
    previous,
  )
  layout.value = sim
  hoverId.value = null
  if (autoFit && sim.nodes.length > 0) {
    if (sim.nodes.length <= SETTLE_SYNC_MAX_NODES) {
      // Settle the initial layout before framing so nodes don't drift out of view afterward.
      sim.settle(180)
      fit()
      hasFitted = true
      startLoop()
    } else {
      const targetTicks = sim.nodes.length > 2500 ? 60 : 90
      settleInSlices(sim, targetTicks, true, () => {
        fit()
        hasFitted = true
        startLoop()
      })
    }
  } else {
    sim.reheat(0.85)
    startLoop()
  }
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
  canvas.width = Math.round(width * dpr)
  canvas.height = Math.round(height * dpr)
  canvas.style.width = `${width}px`
  canvas.style.height = `${height}px`
  layout.value?.setSize(width, height)
  if (previousWidth !== width || previousHeight !== height) {
    setView({
      ...view.value,
      x: view.value.x + (width - previousWidth) / 2,
      y: view.value.y + (height - previousHeight) / 2,
    })
  }
}

// Graphs above this size are settled across animation frames instead of in one
// synchronous burst, keeping the first paint responsive.
const SETTLE_SYNC_MAX_NODES = 1200
const SETTLE_FRAME_BUDGET_MS = 8
let settleRaf = 0

function cancelSliceSettle(): void {
  if (settleRaf) {
    cancelAnimationFrame(settleRaf)
    settleRaf = 0
  }
}

function settleInSlices(sim: ForceLayout, maxTicks: number, autoFit: boolean, done: () => void): void {
  cancelSliceSettle()
  let ticks = 0
  if (autoFit) {
    fit()
  }
  const run = () => {
    settleRaf = 0
    const startedAt = performance.now()
    while (ticks < maxTicks && sim.alpha > 0.03 && performance.now() - startedAt < SETTLE_FRAME_BUDGET_MS) {
      sim.tick()
      ticks += 1
    }
    if (autoFit) {
      fit()
    } else {
      draw()
    }
    if (ticks < maxTicks && sim.alpha > 0.03) {
      settleRaf = requestAnimationFrame(run)
    } else {
      done()
    }
  }
  settleRaf = requestAnimationFrame(run)
}

function startLoop(): void {
  if (raf === 0) raf = requestAnimationFrame(step)
}

function step(): void {
  raf = 0
  const sim = layout.value
  if (!sim) return
  if (sim.alpha > 0.02) {
    sim.tick()
    if (sim.nodes.length < 500) sim.tick()
    draw()
    raf = requestAnimationFrame(step)
  } else {
    sim.alpha = 0
    draw()
  }
}

function fit(): void {
  const sim = layout.value
  if (!sim || sim.nodes.length === 0) return
  const bounds = sim.bounds()
  const pad = 72
  const boxWidth = Math.max(bounds.maxX - bounds.minX, 1)
  const boxHeight = Math.max(bounds.maxY - bounds.minY, 1)
  const k = clamp(Math.min((width - pad * 2) / boxWidth, (height - pad * 2) / boxHeight), 0.14, 1.55)
  setView({
    k,
    x: width / 2 - ((bounds.minX + bounds.maxX) / 2) * k,
    y: height / 2 - ((bounds.minY + bounds.maxY) / 2) * k,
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
  const sim = layout.value
  if (!sim) return
  const node = sim.nodes.find((n) => n.id === id)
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
  const sim = layout.value
  if (!sim) return null
  const wx = (px - view.value.x) / view.value.k
  const wy = (py - view.value.y) / view.value.k
  let best: SimNode | null = null
  let bestDistance = Infinity
  for (const node of sim.nodes) {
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
    layout.value?.reheat(0.2)
    startLoop()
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
  return `${props.nodes.map((node) => node.id).join('|')}::${props.edges.map((edge) => edge.id).join('|')}`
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
  if (animRaf) cancelAnimationFrame(animRaf)
  cancelSliceSettle()
  resizeObserver?.disconnect()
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

/**
 * Per-graph derived data for the canvas: edge slots, parallel-edge curvature,
 * incident-edge CSR and the compact payload the layout worker consumes. Kept
 * free of Vue so it can be benchmarked on the main-thread cost it adds.
 */
import type { GraphEdge, GraphNode } from '../api/graph'
import { nodeRadius, type SimNode } from './forceLayout'
import { EDGE_COLORS, colorForEdge, colorForGroup } from './graphTheme'

// Above these edge counts the canvas degrades detail instead of dropping frames.
const SKIP_INACTIVE_DASH_EDGES = 1500
const STRAIGHT_ONLY_EDGES = 1200

// Each theme colour owns a fixed code for the slot table: one slot per colour,
// so two colours can never collide. Unknown types share the last code.
const EDGE_COLOR_CODES = new Map<string, number>()
for (const color of Object.values(EDGE_COLORS)) {
  if (!EDGE_COLOR_CODES.has(color)) EDGE_COLOR_CODES.set(color, EDGE_COLOR_CODES.size)
}
const EDGE_COLOR_COUNT = EDGE_COLOR_CODES.size + 1

export interface EdgeSlot {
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
export interface GraphPrep {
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
  /** CSR: incident edges of node i are incidentEdges[incidentStart[i] .. +1). */
  incidentStart: Int32Array
  incidentEdges: Int32Array
  /** Node indices sorted by degree, desc. */
  order: Int32Array
  hasInfo: Uint8Array
  degrees: Int32Array
  radius: Float32Array
  ids: string[]
  nodeColor: string[]
  nodeDoc: Uint8Array
  labels: string[]
  /** Compact edge list for the layout: endpoints as node indices, painted only. */
  edgeSrc: Int32Array
  edgeDst: Int32Array
  edgeWeight: Float64Array
}

function truncateLabel(text: string, max = 24): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}

/**
 * Everything derived from props.nodes / props.edges, rebuilt once per graph
 * change rather than once per frame. Edge bookkeeping stays in flat typed
 * arrays: at tens of thousands of edges a Map per edge costs more than the
 * whole physics step.
 */
export function buildPrep(edgeList: GraphEdge[], nodeList: GraphNode[]): GraphPrep {
  const nodeCount = nodeList.length
  const indexById = new Map<string, number>()
  const hasInfo = new Uint8Array(nodeCount)
  const degrees = new Int32Array(nodeCount)
  const radius = new Float32Array(nodeCount)
  const ids = new Array<string>(nodeCount)
  const nodeColor = new Array<string>(nodeCount)
  const nodeDoc = new Uint8Array(nodeCount)
  const labels = new Array<string>(nodeCount)

  for (let i = 0; i < nodeCount; i += 1) {
    const node = nodeList[i]
    indexById.set(node.id, i)
    ids[i] = node.id
    hasInfo[i] = 1
    degrees[i] = node.degree
    radius[i] = nodeRadius(node.degree)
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
  const edgePairKey = new Float64Array(edgeCount)
  const span = Math.max(nodeCount, 1)

  // Undirected pair table with open addressing over a power-of-two table, so
  // parallel-edge counts need neither a per-edge Map nor a sort.
  const tableSize = 1 << Math.ceil(Math.log2(Math.max(edgeCount, 1) * 2 + 4))
  const tableKey = new Float64Array(tableSize).fill(-1)
  const tableCount = new Int32Array(tableSize)
  const tableRank = new Int32Array(tableSize)
  const tableMask = tableSize - 1
  const slotOf = (key: number): number => {
    let h = key % tableSize
    while (tableKey[h] !== -1 && tableKey[h] !== key) h = (h + 1) & tableMask
    return h
  }

  // Self loops and edges pointing at filtered-out nodes never get painted.
  const incidentCount = new Int32Array(nodeCount)
  let paintedCount = 0
  for (let i = 0; i < edgeCount; i += 1) {
    const edge = edgeList[i]
    const si = indexById.get(edge.source)
    const ti = indexById.get(edge.target)
    if (si === undefined || ti === undefined || si === ti) continue
    sourceIdx[i] = si
    targetIdx[i] = ti
    const pairKey = si < ti ? si * span + ti : ti * span + si
    edgePairKey[i] = pairKey
    const h = slotOf(pairKey)
    if (tableKey[h] === -1) {
      tableKey[h] = pairKey
      tableCount[h] = 1
    } else {
      tableCount[h] += 1
    }
    incidentCount[si] += 1
    incidentCount[ti] += 1
    paintedCount += 1
  }

  // Incident edges in CSR form: one prefix sum over node degrees, then a single
  // flat array instead of a Map of per-node arrays.
  const incidentStart = new Int32Array(nodeCount + 1)
  for (let i = 0; i < nodeCount; i += 1) incidentStart[i + 1] = incidentStart[i] + incidentCount[i]
  const incidentEdges = new Int32Array(incidentStart[nodeCount])
  incidentCount.fill(0)

  const skipInactiveDash = edgeCount > SKIP_INACTIVE_DASH_EDGES
  // Slot identity packs colour, alpha class, dash flag and width bucket into one
  // integer, which a direct-indexed table can look up without string keys.
  const slotCodes = new Int16Array(EDGE_COLOR_COUNT * 2 * 2 * 16).fill(-1)
  const slots: EdgeSlot[] = []
  const edgeSrc = new Int32Array(paintedCount)
  const edgeDst = new Int32Array(paintedCount)
  const edgeWeight = new Float64Array(paintedCount)
  let compact = 0

  for (let i = 0; i < edgeCount; i += 1) {
    const si = sourceIdx[i]
    if (si < 0) continue
    const ti = targetIdx[i]
    const edge = edgeList[i]
    const color = colorForEdge(edge.type)
    const code = EDGE_COLOR_CODES.get(color) ?? EDGE_COLOR_COUNT - 1
    const declares = edge.type === 'declares'
    const alphaBase = declares ? 0.22 : 0.38
    const width = 0.85 + Math.min(2.0, Math.log2(1 + edge.weight) * 0.65)
    const widthBucket = Math.round(width * 4)
    const dashed = edge.origin === 'inferred' && !skipInactiveDash
    const slotKey = ((code * 2 + (declares ? 0 : 1)) * 2 + (dashed ? 1 : 0)) * 16 + widthBucket
    let slot = slotCodes[slotKey]
    if (slot < 0) {
      slot = slots.length
      slotCodes[slotKey] = slot
      slots.push({ color, dashed, alphaBase, width: widthBucket / 4, widthThin: 0.62, indices: [] })
    }
    slots[slot].indices.push(i)
    edgeSlot[i] = slot
    edgeColor[i] = color

    const pairKey = edgePairKey[i]
    const h = slotOf(pairKey)
    const total = tableCount[h]
    if (total > 1) {
      const rank = tableRank[h]
      tableRank[h] = rank + 1
      const dirSign = edge.source < edge.target ? 1 : -1
      curveOffset[i] = (rank - (total - 1) / 2) * 18 * dirSign
    }

    incidentEdges[incidentStart[si] + incidentCount[si]] = i
    incidentCount[si] += 1
    incidentEdges[incidentStart[ti] + incidentCount[ti]] = i
    incidentCount[ti] += 1

    edgeSrc[compact] = si
    edgeDst[compact] = ti
    edgeWeight[compact] = edge.weight
    compact += 1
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
    incidentStart,
    incidentEdges,
    order,
    hasInfo,
    degrees,
    radius,
    ids,
    nodeColor,
    nodeDoc,
    labels,
    edgeSrc,
    edgeDst,
    edgeWeight,
  }
}

/**
 * Previous positions as flat x,y pairs in props order, with NaN for nodes that
 * have no earlier position. Flat so it crosses to the worker without a Map of
 * per-node objects.
 */
export function flattenPreviousPositions(runnerNodes: SimNode[], nodeList: GraphNode[]): Float32Array | undefined {
  if (runnerNodes.length === 0 || nodeList.length === 0) return undefined
  const byId = new Map<string, SimNode>()
  for (const node of runnerNodes) byId.set(node.id, node)
  const flat = new Float32Array(nodeList.length * 2).fill(NaN)
  let found = false
  for (let i = 0; i < nodeList.length; i += 1) {
    const previous = byId.get(nodeList[i].id)
    if (!previous) continue
    flat[i * 2] = previous.x
    flat[i * 2 + 1] = previous.y
    found = true
  }
  return found ? flat : undefined
}

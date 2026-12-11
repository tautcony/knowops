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
const WIDTH_BUCKET_STRIDE = 32
const SLOT_TABLE_SIZE = EDGE_COLOR_COUNT * 2 * 2 * WIDTH_BUCKET_STRIDE

function encodeSlotKey(color: string, declares: boolean, dashed: boolean, widthBucket: number): number {
  const code = EDGE_COLOR_CODES.get(color) ?? EDGE_COLOR_COUNT - 1
  const bucket = Math.min(WIDTH_BUCKET_STRIDE - 1, Math.max(0, widthBucket))
  return ((code * 2 + (declares ? 0 : 1)) * 2 + (dashed ? 1 : 0)) * WIDTH_BUCKET_STRIDE + bucket
}

export interface NodeBucket {
  color: string
  isDoc: boolean
  minRadius: number
  maxRadius: number
  indices: Int32Array
}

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
  /** Precomputed node buckets by (color, isDoc) for zero-allocation batched drawing. */
  nodeBuckets: NodeBucket[]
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
  clusterId: Int32Array
  clusterCount: number
}

function truncateLabel(text: string, max = 24): string {
  return text.length > max ? `${text.slice(0, max - 1)}…` : text
}

function clusterKeyForNode(node: GraphNode): string {
  if (node.kind === 'doc') {
    return `doc:${node.group || 'default'}`
  }
  const rawPath = node.meta?.file_path
  const repo = node.meta?.repo_id
  if (rawPath) {
    const parts = rawPath.replace(/\\/g, '/').replace(/^\.\//, '').split('/').filter(Boolean)
    if (parts.length > 1) {
      parts.pop()
      const prefix = parts.slice(0, Math.min(3, parts.length)).join('/')
      return repo ? `sym:${repo}:${prefix}` : `sym:${prefix}`
    }
    if (parts.length === 1) {
      return repo ? `sym:${repo}:${parts[0]}` : `sym:${parts[0]}`
    }
  }
  if (repo) return `sym:${repo}:${node.group || 'symbol'}`
  return `sym:${node.group || 'symbol'}`
}

interface NodePrep {
  indexById: Map<string, number>
  hasInfo: Uint8Array
  degrees: Int32Array
  radius: Float32Array
  ids: string[]
  nodeColor: string[]
  nodeDoc: Uint8Array
  labels: string[]
  order: Int32Array
  nodeBuckets: NodeBucket[]
  clusterId: Int32Array
  clusterCount: number
}

function prepareNodes(nodeList: GraphNode[]): NodePrep {
  const nodeCount = nodeList.length
  const indexById = new Map<string, number>()
  const hasInfo = new Uint8Array(nodeCount)
  const degrees = new Int32Array(nodeCount)
  const radius = new Float32Array(nodeCount)
  const ids = new Array<string>(nodeCount)
  const nodeColor = new Array<string>(nodeCount)
  const nodeDoc = new Uint8Array(nodeCount)
  const labels = new Array<string>(nodeCount)
  const clusterId = new Int32Array(nodeCount)
  const clusterMap = new Map<string, number>()
  const bucketMap = new Map<
    string,
    { color: string; isDoc: boolean; minRadius: number; maxRadius: number; indices: number[] }
  >()

  for (let i = 0; i < nodeCount; i += 1) {
    const node = nodeList[i]
    indexById.set(node.id, i)
    ids[i] = node.id
    hasInfo[i] = 1
    degrees[i] = node.degree
    const r = nodeRadius(node.degree)
    radius[i] = r
    const color = colorForGroup(node.kind, node.group)
    nodeColor[i] = color
    const isDoc = node.kind === 'doc'
    nodeDoc[i] = isDoc ? 1 : 0
    labels[i] = truncateLabel(node.label)

    const cKey = clusterKeyForNode(node)
    let cid = clusterMap.get(cKey)
    if (cid === undefined) {
      cid = clusterMap.size
      clusterMap.set(cKey, cid)
    }
    clusterId[i] = cid

    const bucketKey = `${isDoc ? '1' : '0'}:${color}`
    let bucket = bucketMap.get(bucketKey)
    if (!bucket) {
      bucket = { color, isDoc, minRadius: r, maxRadius: r, indices: [] }
      bucketMap.set(bucketKey, bucket)
    } else {
      if (r < bucket.minRadius) bucket.minRadius = r
      if (r > bucket.maxRadius) bucket.maxRadius = r
    }
    bucket.indices.push(i)
  }

  const order = new Int32Array(nodeCount)
  for (let i = 0; i < nodeCount; i += 1) order[i] = i
  order.sort((a, b) => degrees[b] - degrees[a])

  const nodeBuckets: NodeBucket[] = []
  for (const entry of bucketMap.values()) {
    nodeBuckets.push({
      color: entry.color,
      isDoc: entry.isDoc,
      minRadius: entry.minRadius,
      maxRadius: entry.maxRadius,
      indices: Int32Array.from(entry.indices),
    })
  }

  return {
    indexById,
    hasInfo,
    degrees,
    radius,
    ids,
    nodeColor,
    nodeDoc,
    labels,
    order,
    nodeBuckets,
    clusterId,
    clusterCount: clusterMap.size,
  }
}

/**
 * Open-addressed hash table over undirected node pairs, used to count and
 * rank parallel edges without allocating a per-edge Map or sorting.
 */
class PairTable {
  private readonly keys: Float64Array
  private readonly counts: Int32Array
  private readonly ranks: Int32Array
  private readonly mask: number

  constructor(edgeCount: number) {
    const size = 1 << Math.ceil(Math.log2(Math.max(edgeCount, 1) * 2 + 4))
    this.keys = new Float64Array(size).fill(-1)
    this.counts = new Int32Array(size)
    this.ranks = new Int32Array(size)
    this.mask = size - 1
  }

  private slotOf(key: number): number {
    let h = key & this.mask
    while (this.keys[h] !== -1 && this.keys[h] !== key) h = (h + 1) & this.mask
    return h
  }

  increment(key: number): void {
    const h = this.slotOf(key)
    if (this.keys[h] === -1) {
      this.keys[h] = key
      this.counts[h] = 1
    } else {
      this.counts[h] += 1
    }
  }

  nextCurveOffset(key: number, dirSign: number): number {
    const h = this.slotOf(key)
    const total = this.counts[h]
    if (total <= 1) return 0
    const rank = this.ranks[h]
    this.ranks[h] = rank + 1
    return (rank - (total - 1) / 2) * 18 * dirSign
  }
}

/**
 * Everything derived from props.nodes / props.edges, rebuilt once per graph
 * change rather than once per frame. Edge bookkeeping stays in flat typed
 * arrays: at tens of thousands of edges a Map per edge costs more than the
 * whole physics step.
 */
export function buildPrep(edgeList: GraphEdge[], nodeList: GraphNode[]): GraphPrep {
  const nodePrep = prepareNodes(nodeList)
  const nodeCount = nodeList.length
  const edgeCount = edgeList.length
  const straightOnly = edgeCount > STRAIGHT_ONLY_EDGES
  const sourceIdx = new Int32Array(edgeCount).fill(-1)
  const targetIdx = new Int32Array(edgeCount).fill(-1)
  const edgeSlot = new Int32Array(edgeCount).fill(-1)
  const edgeColor = new Array<string>(edgeCount).fill('#9aa8a0')
  const curveOffset = new Float32Array(edgeCount)
  const curvature = straightOnly ? null : { pairs: new PairTable(edgeCount), keys: new Float64Array(edgeCount) }
  const span = Math.max(nodeCount, 1)

  // Self loops and edges pointing at filtered-out nodes never get painted.
  const incidentCount = new Int32Array(nodeCount)
  let paintedCount = 0
  for (let i = 0; i < edgeCount; i += 1) {
    const edge = edgeList[i]
    const si = nodePrep.indexById.get(edge.source)
    const ti = nodePrep.indexById.get(edge.target)
    if (si === undefined || ti === undefined || si === ti) continue
    sourceIdx[i] = si
    targetIdx[i] = ti
    if (curvature) {
      const pairKey = si < ti ? si * span + ti : ti * span + si
      curvature.keys[i] = pairKey
      curvature.pairs.increment(pairKey)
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
  const slotCodes = new Int16Array(SLOT_TABLE_SIZE).fill(-1)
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
    const declares = edge.type === 'declares'
    const alphaBase = declares ? 0.22 : 0.38
    const width = 0.85 + Math.min(2.0, Math.log2(1 + edge.weight) * 0.65)
    const widthBucket = Math.round(width * 4)
    const dashed = edge.origin === 'inferred' && !skipInactiveDash
    const slotKey = encodeSlotKey(color, declares, dashed, widthBucket)
    let slot = slotCodes[slotKey]
    if (slot < 0) {
      slot = slots.length
      slotCodes[slotKey] = slot
      slots.push({ color, dashed, alphaBase, width: widthBucket / 4, widthThin: 0.62, indices: [] })
    }
    slots[slot].indices.push(i)
    edgeSlot[i] = slot
    edgeColor[i] = color

    if (curvature) {
      curveOffset[i] = curvature.pairs.nextCurveOffset(curvature.keys[i], edge.source < edge.target ? 1 : -1)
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
    straightOnly,
    edges: edgeList,
    slots,
    sourceIdx,
    targetIdx,
    edgeSlot,
    edgeColor,
    curveOffset,
    incidentStart,
    incidentEdges,
    order: nodePrep.order,
    nodeBuckets: nodePrep.nodeBuckets,
    hasInfo: nodePrep.hasInfo,
    degrees: nodePrep.degrees,
    radius: nodePrep.radius,
    ids: nodePrep.ids,
    nodeColor: nodePrep.nodeColor,
    nodeDoc: nodePrep.nodeDoc,
    labels: nodePrep.labels,
    edgeSrc,
    edgeDst,
    edgeWeight,
    clusterId: nodePrep.clusterId,
    clusterCount: nodePrep.clusterCount,
  }
}

export interface PreviousPositionsResult {
  flat: Float32Array | undefined
  matched: number
  total: number
}

/**
 * Previous positions as flat x,y pairs in props order, with NaN for nodes that
 * have no earlier position. Falls back to `saved` memory for nodes temporarily
 * filtered out of `runnerNodes`.
 */
export function collectPreviousPositions(
  runnerNodes: SimNode[],
  nodeList: GraphNode[],
  saved?: Map<string, { x: number; y: number }>,
): PreviousPositionsResult {
  const total = nodeList.length
  if (total === 0 || (runnerNodes.length === 0 && (!saved || saved.size === 0))) {
    return { flat: undefined, matched: 0, total }
  }
  const byId = new Map<string, { x: number; y: number }>()
  if (saved) {
    for (const [id, pos] of saved) byId.set(id, pos)
  }
  for (const node of runnerNodes) byId.set(node.id, node)
  const flat = new Float32Array(total * 2).fill(NaN)
  let matched = 0
  for (let i = 0; i < total; i += 1) {
    const previous = byId.get(nodeList[i].id)
    if (!previous) continue
    flat[i * 2] = previous.x
    flat[i * 2 + 1] = previous.y
    matched += 1
  }
  return { flat: matched > 0 ? flat : undefined, matched, total }
}

/**
 * Previous positions as flat x,y pairs in props order, with NaN for nodes that
 * have no earlier position. Flat so it crosses to the worker without a Map of
 * per-node objects.
 */
export function flattenPreviousPositions(runnerNodes: SimNode[], nodeList: GraphNode[]): Float32Array | undefined {
  return collectPreviousPositions(runnerNodes, nodeList).flat
}

/**
 * Minimal force-directed layout for the knowledge graph page.
 *
 * Kept dependency-free on purpose: the page must stay usable in the packaged
 * web build without pulling a full graph library into the bundle.
 */

export interface LayoutNodeInput {
  id: string
  radius: number
  degree?: number
}

export interface LayoutEdgeInput {
  source: string
  target: string
  weight: number
}

export interface CompactLayoutSpec {
  ids: string[]
  radius: Float32Array
  degree: Int32Array
  edgeSrc: Int32Array
  edgeDst: Int32Array
  edgeWeight: Float64Array
  width: number
  height: number
  /** x,y pairs per node; NaN marks a node without a previous position. */
  previous?: Float32Array | null
  /** Optional starting alpha (e.g. 0.2 for gentle incremental updates). */
  initialAlpha?: number
  /** Optional per-node dense cluster indices in [0, clusterCount). */
  clusterId?: Int32Array
  clusterCount?: number
  /**
   * Optional hard cap on ticks in this phase (overrides the size-based budget).
   * Used when positions already come from a coarser level and only need a short
   * refinement.
   */
  maxTicks?: number
}

export interface SimNode extends LayoutNodeInput {
  degree: number
  x: number
  y: number
  vx: number
  vy: number
}

/**
 * Deterministic hash -> [0, 1).
 *
 * The seed position of a node is derived from its id, so a workspace always
 * lays out the same way across reloads while the nodes still start at
 * unrelated angles.
 */
function hashUnit(seed: string): number {
  let h = 2166136261
  for (let i = 0; i < seed.length; i += 1) {
    h ^= seed.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  h ^= h >>> 15
  h = Math.imul(h, 2246822507)
  h ^= h >>> 13
  return (h >>> 0) / 4294967296
}

export const MAX_NODE_RADIUS = 56

export function nodeRadius(degree: number): number {
  const d = Math.max(degree, 0)
  if (d === 0) return 4
  // Smooth log-power scale so 30 / 300 / 3000 connections have unmistakable
  // visual hierarchy (~16 / ~32 / ~52 px) without squashing small nodes.
  return Math.min(MAX_NODE_RADIUS, 4 + Math.pow(Math.log10(1 + d), 1.65) * 6.2)
}

// Quadtree cell layout: origin, size, centre of mass, mass and single body at a
// fixed stride (8 Float32s = 32 bytes, two cells per 64-byte cache line).
const Q_STRIDE = 8
const Q_X = 0
const Q_Y = 1
const Q_SIZE = 2
const Q_CX = 3
const Q_CY = 4
const Q_MASS = 5
const Q_BODY = 6
// Nodes larger than this radius are split out of the fine spatial hash so a few
// mega-hubs (up to r=56) do not inflate cellSize for tens of thousands of small nodes.
const LARGE_RADIUS_THRESHOLD = 18

// Nodes per finest lattice cell. One node per cell measured fastest: every
// extra node in a bucket is a full pairwise force in the near field, while an
// extra lattice level only adds cheap aggregate reads.
const HS_TARGET_PER_CELL = 1

/**
 * Temporal-coherence tuning for Barnes-Hut repulsion. Late in a simulation most
 * nodes barely move, so their repulsion force is nearly unchanged between ticks.
 * Once `alpha` drops below `startAlpha`, a node reuses its cached force for up
 * to `period - 1` ticks unless it moved more than `maxDrift` px since the force
 * was computed. Recomputes are staggered by node index to avoid periodic spikes.
 */
export interface AdaptiveRepulsionOptions {
  /** Graphs below this node count always use exact repulsion. */
  minNodes: number
  /** Exact repulsion while alpha is at or above this value. */
  startAlpha: number
  /** Below this alpha the reuse period grows from 2 to 3 ticks. */
  deepAlpha: number
  /** Force a recompute once a node drifted farther than this (px). */
  maxDrift: number
}

export const DEFAULT_ADAPTIVE_REPULSION: AdaptiveRepulsionOptions = {
  minNodes: 2000,
  startAlpha: 0.5,
  deepAlpha: 0.25,
  maxDrift: 2,
}

export class ForceLayout {
  /** Set to `null` to force exact repulsion on every tick (used for A/B benches). */
  adaptiveRepulsion: AdaptiveRepulsionOptions | null = DEFAULT_ADAPTIVE_REPULSION
  /**
   * Repulsion structure: `quadtree` keeps the Barnes-Hut tree, `hash` uses the
   * multi-level uniform grid. Both run the same force law and the same theta
   * acceptance test, so they can be A/B compared tick for tick.
   *
   * The backend covers every repulsion path, including `wakeTick` (drag on a
   * settled graph) and the adaptive cache: switching to `hash` means no tree is
   * ever built. `bench/backendIsolation.bench.ts` traps the tree entry points
   * and fails if one is reached in hash mode.
   */
  repulsionBackend: 'quadtree' | 'hash' = 'hash'
  /**
   * Collision projection. Coarse multilevel levels turn this off: they only need
   * an approximate global arrangement, and at their density the projection pass
   * (twice per tick below 15k nodes) costs more than the whole repulsion query.
   */
  collisionsEnabled = true
  width: number
  height: number
  alpha = 1
  wakeActive = false
  nodeCount = 0
  xs: Float64Array = new Float64Array(0)
  ys: Float64Array = new Float64Array(0)
  vxs: Float64Array = new Float64Array(0)
  vys: Float64Array = new Float64Array(0)
  radii: Float32Array = new Float32Array(0)
  degrees: Int32Array = new Int32Array(0)
  masses: Float32Array = new Float32Array(0)

  private ids: string[] = []
  private _nodes: SimNode[] = []
  private nodesDirty = false
  private maxRadius = 17
  private smallMaxRadius = 17
  private largeNodes: Int32Array = new Int32Array(0)
  private isLarge: Uint8Array = new Uint8Array(0)
  private pinnedIndex = -1
  private ticksInPhase = 0
  private lastAlpha = 1
  private initialAlpha = 1
  private tickBudget: number | null = null

  private clusterId: Int32Array | null = null
  private clusterCount = 0
  private clusterX = new Float64Array(0)
  private clusterY = new Float64Array(0)
  private clusterSizeKey = ''

  // Endpoints and their static rest length / stiffness are resolved once, so a
  // tick walks flat arrays instead of hashing two node ids per edge.
  private edgeSrc: Int32Array = new Int32Array(0)
  private edgeDst: Int32Array = new Int32Array(0)
  private edgeRest: Float64Array = new Float64Array(0)
  private edgeStiff: Float64Array = new Float64Array(0)

  // CSR adjacency for per-node wake propagation along edges during drag.
  private adjStart = new Int32Array(0)
  private adjEdge = new Int32Array(0)
  private adjOther = new Int32Array(0)
  // Per-node energy [0..1] when global alpha === 0: sleeping nodes (0) stay
  // completely still until woken by connected springs or nearby repulsion/collision.
  private nodeEnergy = new Float32Array(0)
  private wakeTicksSinceInput = 0
  private wakeQuadAge = 99

  // Barnes-Hut quadtree stored as one flat Float32 buffer: a cell is an index,
  // and its fields sit at a fixed 32-byte stride for tight L2/L3 cache locality.
  // Q_BODY holds integer node indices (exact up to 16,777,216 in Float32).
  // Children live in `qChild` (4 slots per cell). Rebuilding the tree every
  // tick therefore allocates nothing.
  private qCell = new Float32Array(0)
  private qChild = new Int32Array(0)
  private qCount = 0
  private readonly qStack = new Int32Array(256)

  // Multi-level uniform grid ("mipmap") repulsion, the spatial-hash counterpart
  // to the Barnes-Hut tree above. Level 0 is a single root cell, level
  // `hsLevels` is the finest dim x dim lattice. Every level is a dense slice of
  // one Float32Array with a 4-float stride (mass, cx, cy, pad) built bottom-up
  // from a counting sort, so a tick allocates nothing, recurses nothing and
  // walks contiguous memory instead of a tree.
  private hsCell = new Float32Array(0)
  private hsStart = new Int32Array(0)
  private hsLevelSizeSq = new Float64Array(0)
  private hsLevels = 0
  private hsCellStart = new Int32Array(0)
  private hsCounts = new Int32Array(0)
  private hsCursor = new Int32Array(0)
  private hsNodes = new Int32Array(0)
  private readonly hsStack = new Int32Array(512)
  private readonly hsLevelOf = new Int32Array(512)
  // Force accumulated by the last `hashForceForNode` call (x, y). The helper
  // serves the wake path only, so the buffer is allocated once and reused
  // across however many nodes are awake.
  private readonly hsOut = new Float64Array(2)

  // Cached raw (unscaled by alpha) repulsion per node plus the position it was
  // computed at and its age in ticks; see AdaptiveRepulsionOptions.
  private repFx = new Float64Array(0)
  private repFy = new Float64Array(0)
  private repRefX = new Float64Array(0)
  private repRefY = new Float64Array(0)
  private repAge = new Int32Array(0)
  private repCacheValid = false
  private repCacheRepulsion = 0
  private repCacheBackend: 'quadtree' | 'hash' = 'quadtree'

  // Collision buckets as a hash grid: `gridHead` is the bucket table, `gridNext`
  // chains the nodes of a bucket, and the cell coordinates are kept so a hash
  // collision never pairs nodes from different cells.
  private gridHead = new Int32Array(0)
  private gridNext = new Int32Array(0)
  private gridGx = new Int32Array(0)
  private gridGy = new Int32Array(0)

  private ellipseRatio(): number {
    const n = this.nodeCount
    if (n <= 120) return 1
    const aspect = Math.max(1.25, Math.min(2.4, this.width / Math.max(this.height, 1)))
    const t = Math.min(1, (n - 120) / 880)
    return 1 + (aspect - 1) * t * 0.9
  }

  constructor(
    nodes: LayoutNodeInput[],
    edges: LayoutEdgeInput[],
    width: number,
    height: number,
    previous?: Map<string, { x: number; y: number }>,
  ) {
    this.width = Math.max(width, 320)
    this.height = Math.max(height, 240)
    if (nodes.length === 0) return

    const count = nodes.length
    const indexById = new Map<string, number>()
    const ids = new Array<string>(count)
    for (let i = 0; i < count; i += 1) {
      ids[i] = nodes[i].id
      indexById.set(nodes[i].id, i)
    }
    this.seedNodes(
      count,
      ids,
      (i) => nodes[i].radius,
      (i) => nodes[i].degree ?? 0,
      (i) => previous?.get(nodes[i].id),
    )

    const pairs = edges.filter((edge) => edge.source !== edge.target)
    const src = new Int32Array(pairs.length)
    const dst = new Int32Array(pairs.length)
    const weights = new Float64Array(pairs.length)
    let kept = 0
    for (const edge of pairs) {
      const si = indexById.get(edge.source)
      const ti = indexById.get(edge.target)
      if (si === undefined || ti === undefined) continue
      src[kept] = si
      dst[kept] = ti
      weights[kept] = edge.weight
      kept += 1
    }
    this.edgeSrc = src.subarray(0, kept)
    this.edgeDst = dst.subarray(0, kept)
    const tables = ForceLayout.buildSpringTable(
      this.nodeCount,
      this.radii,
      this.degrees,
      this.edgeSrc,
      this.edgeDst,
      weights,
    )
    this.edgeRest = tables.rest
    this.edgeStiff = tables.stiff
    this.buildAdjacency()
  }

  /**
   * Construct a layout directly from compact typed-array buffers without
   * allocating intermediate per-node/per-edge objects.
   */
  static fromCompact(spec: CompactLayoutSpec): ForceLayout {
    const sim = new ForceLayout([], [], spec.width, spec.height)
    const count = spec.ids.length
    if (count === 0) return sim

    const previous = spec.previous
    sim.seedNodes(
      count,
      spec.ids,
      (i) => spec.radius[i],
      (i) => spec.degree[i],
      previous
        ? (i) => {
            const x = previous[i * 2]
            return Number.isNaN(x) ? undefined : { x, y: previous[i * 2 + 1] }
          }
        : () => undefined,
    )

    if (spec.clusterId && spec.clusterCount && spec.clusterCount > 1 && spec.clusterId.length === count) {
      sim.clusterId = spec.clusterId
      sim.clusterCount = spec.clusterCount
    }

    const edgeCount = spec.edgeSrc.length
    const src = new Int32Array(edgeCount)
    const dst = new Int32Array(edgeCount)
    const weights = new Float64Array(edgeCount)
    let kept = 0
    for (let e = 0; e < edgeCount; e += 1) {
      const si = spec.edgeSrc[e]
      const ti = spec.edgeDst[e]
      if (si < 0 || ti < 0 || si >= count || ti >= count || si === ti) continue
      src[kept] = si
      dst[kept] = ti
      weights[kept] = spec.edgeWeight[e]
      kept += 1
    }
    sim.edgeSrc = src.subarray(0, kept)
    sim.edgeDst = dst.subarray(0, kept)
    const tables = ForceLayout.buildSpringTable(
      sim.nodeCount,
      sim.radii,
      sim.degrees,
      sim.edgeSrc,
      sim.edgeDst,
      weights,
    )
    sim.edgeRest = tables.rest
    sim.edgeStiff = tables.stiff
    sim.buildAdjacency()
    const initAlpha = spec.initialAlpha !== undefined ? Math.max(0, Math.min(1, spec.initialAlpha)) : 1
    sim.alpha = initAlpha
    sim.initialAlpha = initAlpha
    sim.lastAlpha = initAlpha
    if (spec.maxTicks !== undefined && spec.maxTicks > 0) sim.tickBudget = spec.maxTicks
    return sim
  }

  get nodes(): SimNode[] {
    if (this._nodes.length !== this.nodeCount) {
      const n = this.nodeCount
      const list: SimNode[] = new Array(n)
      const ids = this.ids
      const radii = this.radii
      const degrees = this.degrees
      const xs = this.xs
      const ys = this.ys
      const vxs = this.vxs
      const vys = this.vys
      for (let i = 0; i < n; i += 1) {
        list[i] = {
          id: ids[i],
          radius: radii[i],
          degree: degrees[i],
          x: xs[i],
          y: ys[i],
          vx: vxs[i],
          vy: vys[i],
        }
      }
      this._nodes = list
      this.nodesDirty = false
      return list
    }
    if (this.nodesDirty) this.syncNodes()
    return this._nodes
  }

  syncNodes(): void {
    if (!this.nodesDirty || this._nodes.length !== this.nodeCount) return
    const nodes = this._nodes
    const xs = this.xs
    const ys = this.ys
    const vxs = this.vxs
    const vys = this.vys
    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i]
      node.x = xs[i]
      node.y = ys[i]
      node.vx = vxs[i]
      node.vy = vys[i]
    }
    this.nodesDirty = false
  }

  writePositionsTo(out: Float32Array): void {
    const n = Math.min(this.nodeCount, out.length >> 1)
    const xs = this.xs
    const ys = this.ys
    for (let i = 0; i < n; i += 1) {
      out[i * 2] = xs[i]
      out[i * 2 + 1] = ys[i]
    }
  }

  private seedNodes(
    count: number,
    ids: string[],
    radiusAt: (i: number) => number,
    degreeAt: (i: number) => number,
    prevAt: (i: number) => { x: number; y: number } | undefined,
  ): void {
    this.nodeCount = count
    this.ids = ids
    this._nodes = []
    this.nodesDirty = false

    const xs = new Float64Array(count)
    const ys = new Float64Array(count)
    const vxs = new Float64Array(count)
    const vys = new Float64Array(count)
    const radii = new Float32Array(count)
    const degrees = new Int32Array(count)
    const masses = new Float32Array(count)

    const cx = this.width / 2
    const cy = this.height / 2
    const densityScale = count <= 160 ? 1 : Math.sqrt(count / 160)
    const minGapSeed = count > 400 ? 22 : 14
    let packedArea = 0
    for (let i = 0; i < count; i += 1) {
      const effR = radiusAt(i) + minGapSeed * 0.5
      packedArea += Math.PI * effR * effR
    }
    // Start near the natural non-overlapping footprint so large graphs do not
    // have to spend late ticks slowly inflating outward.
    const areaBase = Math.sqrt(packedArea / Math.PI) * 1.15
    const base = Math.max(Math.min(this.width, this.height) * 0.36 * densityScale, areaBase)

    const order = new Int32Array(count)
    for (let i = 0; i < count; i += 1) order[i] = i
    order.sort((a, b) => degreeAt(b) - degreeAt(a))
    const rankOf = new Int32Array(count)
    for (let rank = 0; rank < count; rank += 1) rankOf[order[rank]] = rank

    const aspect = Math.max(1.25, Math.min(2.4, this.width / Math.max(this.height, 1)))
    const scaleT = count <= 120 ? 0 : Math.min(1, (count - 120) / 880)
    const ex = 1 + (aspect - 1) * scaleT * 0.9
    const ey = 1 / Math.sqrt(ex)
    const total = Math.max(count, 1)

    let maxR = 4.5
    let smallMaxR = 4.5
    const largeList: number[] = []
    const isLarge = new Uint8Array(count)
    for (let i = 0; i < count; i += 1) {
      const id = ids[i]
      const degree = degreeAt(i)
      const r = radiusAt(i)
      const prev = prevAt(i)
      const rank = rankOf[i]
      // Degree rank drives the radius so hubs start near the centre; the angle
      // comes from the node id, so the seed is a scattered cloud rather than a
      // regular spiral.
      const angle = hashUnit(id) * Math.PI * 2
      const radialJitter = (hashUnit(`${id}#r`) - 0.5) * 0.8
      const u = Math.min(1, Math.max(0.5 / total, (rank + 0.5 + radialJitter) / total))
      // A log-normal radial wobble gives the seed clumps and voids, so the
      // first painted frame reads as a simulation in motion instead of a
      // uniform disc with a hard rim.
      const wobble = Math.exp((hashUnit(`${id}#w`) - 0.5) * 0.7)
      const spread = base * Math.sqrt(u) * wobble

      radii[i] = r
      degrees[i] = degree
      masses[i] = 1 + Math.min(1.2, (r - 5) * 0.08)
      xs[i] = prev?.x ?? cx + Math.cos(angle) * spread * ex
      ys[i] = prev?.y ?? cy + Math.sin(angle) * spread * ey
      if (r > maxR) maxR = r
      if (r > LARGE_RADIUS_THRESHOLD) {
        isLarge[i] = 1
        largeList.push(i)
      } else if (r > smallMaxR) {
        smallMaxR = r
      }
    }

    this.xs = xs
    this.ys = ys
    this.vxs = vxs
    this.vys = vys
    this.radii = radii
    this.degrees = degrees
    this.masses = masses
    this.maxRadius = maxR
    this.smallMaxRadius = smallMaxR
    this.largeNodes = Int32Array.from(largeList)
    this.isLarge = isLarge
  }

  private static buildSpringTable(
    nodeCount: number,
    radii: Float32Array,
    degrees: Int32Array,
    edgeSrc: Int32Array,
    edgeDst: Int32Array,
    weights: Float64Array,
  ): { rest: Float64Array; stiff: Float64Array } {
    // Spring length and stiffness depend only on the two endpoints, so they are
    // resolved once here instead of per tick per edge.
    const count = edgeSrc.length
    const restBase = nodeCount > 400 ? 84 : 56
    const rest = new Float64Array(count)
    const stiff = new Float64Array(count)
    for (let e = 0; e < count; e += 1) {
      const si = edgeSrc[e]
      const ti = edgeDst[e]
      const minDeg = Math.min(degrees[si], degrees[ti])
      const isPeripheral = minDeg <= 2
      rest[e] =
        (isPeripheral ? 42 : restBase) +
        12 * Math.log2(1 + Math.min(weights[e], 12)) +
        (radii[si] + radii[ti]) * 1.25
      stiff[e] = isPeripheral ? 0.028 : 0.015 * Math.max(0.35, 1 / Math.sqrt(Math.max(1, minDeg * 0.3)))
    }
    return { rest, stiff }
  }

  private buildAdjacency(): void {
    const n = this.nodeCount
    const m = this.edgeSrc.length
    const counts = new Int32Array(n)
    for (let e = 0; e < m; e += 1) {
      counts[this.edgeSrc[e]] += 1
      counts[this.edgeDst[e]] += 1
    }
    const start = new Int32Array(n + 1)
    for (let i = 0; i < n; i += 1) start[i + 1] = start[i] + counts[i]
    const adjEdge = new Int32Array(start[n])
    const adjOther = new Int32Array(start[n])
    counts.fill(0)
    for (let e = 0; e < m; e += 1) {
      const s = this.edgeSrc[e]
      const t = this.edgeDst[e]
      const ps = start[s] + counts[s]
      adjEdge[ps] = e
      adjOther[ps] = t
      counts[s] += 1
      const pt = start[t] + counts[t]
      adjEdge[pt] = e
      adjOther[pt] = s
      counts[t] += 1
    }
    this.adjStart = start
    this.adjEdge = adjEdge
    this.adjOther = adjOther
    this.nodeEnergy = new Float32Array(n)
  }

  private ensureClusterAnchors(): void {
    const count = this.clusterCount
    if (count <= 1 || !this.clusterId) return
    const key = `${count}:${this.width}:${this.height}`
    if (this.clusterSizeKey === key && this.clusterX.length === count) return
    this.clusterSizeKey = key
    if (this.clusterX.length !== count) {
      this.clusterX = new Float64Array(count)
      this.clusterY = new Float64Array(count)
    }
    const cx = this.width / 2
    const cy = this.height / 2
    const n = this.nodeCount
    const densityScale = n <= 160 ? 1 : Math.sqrt(n / 160)
    const base = Math.min(this.width, this.height) * 0.36 * densityScale
    const ex = this.ellipseRatio()
    const ey = 1 / Math.sqrt(ex)
    const goldenAngle = 2.399963229728653

    for (let c = 0; c < count; c += 1) {
      const angle = c * goldenAngle
      const radial = base * (0.45 + 0.85 * Math.sqrt((c + 0.5) / count))
      this.clusterX[c] = cx + Math.cos(angle) * radial * ex
      this.clusterY[c] = cy + Math.sin(angle) * radial * ey
    }
  }

  reheat(value = 0.55): void {
    this.alpha = Math.max(this.alpha, value)
    this.wakeActive = false
    this.nodeEnergy.fill(0)
    this.initialAlpha = Math.max(this.initialAlpha, this.alpha)
    this.ticksInPhase = 0
    this.lastAlpha = this.alpha
  }

  pin(index: number, x: number, y: number): boolean {
    if (index < 0 || index >= this.nodeCount) return false
    const xs = this.xs
    const ys = this.ys
    const vxs = this.vxs
    const vys = this.vys
    const dx = x - xs[index]
    const dy = y - ys[index]
    const dist = Math.hypot(dx, dy)
    this.pinnedIndex = index
    xs[index] = x
    ys[index] = y
    vxs[index] = 0
    vys[index] = 0
    if (this._nodes.length === this.nodeCount) {
      const node = this._nodes[index]
      node.x = x
      node.y = y
      node.vx = 0
      node.vy = 0
    }
    if (dist <= 0.01) return false

    // If global simulation is still running, keep running normally with pinnedIndex fixed.
    if (this.alpha > 0) return true

    // Global simulation is settled: wake ONLY nodes physically coupled to the
    // dragged node via (1) incident edges or (2) close spatial proximity
    // (collision / strong repulsion). An isolated node far from other nodes
    // wakes nobody.
    const energy = this.nodeEnergy
    energy[index] = 0
    let wokeAny = this.wakeActive

    // Channel 1: connected edges (stronger/more edges -> stronger coupling).
    const from = this.adjStart[index]
    const to = this.adjStart[index + 1]
    const baseEdgeWake = Math.min(0.28, 0.08 + dist * 0.004)
    for (let k = from; k < to; k += 1) {
      const e = this.adjEdge[k]
      const v = this.adjOther[k]
      const w = Math.min(0.32, baseEdgeWake * (0.75 + this.edgeStiff[e] * 20))
      if (w > energy[v]) {
        energy[v] = w
        wokeAny = true
      }
    }

    // Channel 2: spatial proximity (collision / close repulsion).
    const wakeRadius = Math.max(110, (this.radii[index] + 18) * 3.5)
    const wakeR2 = wakeRadius * wakeRadius
    const n = this.nodeCount
    for (let j = 0; j < n; j += 1) {
      if (j === index) continue
      const rx = xs[j] - x
      const ry = ys[j] - y
      const d2 = rx * rx + ry * ry
      if (d2 >= wakeR2) continue
      const falloff = 1 - Math.sqrt(d2) / wakeRadius
      const w = Math.min(0.28, (0.09 + dist * 0.003) * falloff)
      if (w > energy[j]) {
        energy[j] = w
        wokeAny = true
      }
    }

    this.wakeActive = wokeAny
    if (wokeAny) this.wakeTicksSinceInput = 0
    return wokeAny
  }

  unpin(index?: number): boolean {
    if (index === undefined || this.pinnedIndex === index) {
      const released = this.pinnedIndex
      this.pinnedIndex = -1
      // If a node with incident edges is released on a settled graph, wake it
      // (and its direct neighbors) so stretched edges elastically pull it back.
      // An isolated node (0 edges) stays right where the user placed it.
      if (this.alpha <= 0 && released >= 0 && released < this.nodeCount) {
        const from = this.adjStart[released]
        const to = this.adjStart[released + 1]
        if (to > from) {
          const energy = this.nodeEnergy
          energy[released] = Math.max(energy[released], 0.5)
          for (let k = from; k < to; k += 1) {
            const v = this.adjOther[k]
            energy[v] = Math.max(energy[v], 0.22)
          }
          this.wakeActive = true
          this.wakeTicksSinceInput = 0
          return true
        }
      }
    }
    return false
  }

  /** How many nodes currently hold wake energy, for progress tracing. */
  awakeCount(): number {
    const energy = this.nodeEnergy
    let count = 0
    for (let i = 0; i < this.nodeCount; i += 1) if (energy[i] > 0.005) count += 1
    return count
  }

  /**
   * Single-node physics tick restricted to awake nodes (`nodeEnergy[i] > 0.005`),
   * using the exact same force equations as `tick()`. Energy propagates only
   * through stretched edges and actual collisions, then decays smoothly to rest.
   */
  wakeTick(): void {
    if (this.alpha > 0 || !this.wakeActive) {
      this.wakeActive = false
      return
    }
    const n = this.nodeCount
    const xs = this.xs
    const ys = this.ys
    const vxs = this.vxs
    const vys = this.vys
    const radii = this.radii
    const degrees = this.degrees
    const energy = this.nodeEnergy
    const pinned = this.pinnedIndex
    const WAKE_FLOOR = 0.005

    const awake: number[] = []
    for (let i = 0; i < n; i += 1) {
      if (i === pinned) {
        energy[i] = 0
        continue
      }
      if (energy[i] > WAKE_FLOOR) awake.push(i)
    }
    if (awake.length === 0) {
      this.wakeActive = false
      return
    }
    if (pinned < 0) {
      this.wakeTicksSinceInput += 1
      if (this.wakeTicksSinceInput > 160) {
        energy.fill(0)
        vxs.fill(0)
        vys.fill(0)
        this.wakeActive = false
        return
      }
    } else {
      this.wakeTicksSinceInput = 0
    }

    const cx = this.width / 2
    const cy = this.height / 2
    const ideal = Math.max(46, Math.sqrt((this.width * this.height) / n) * 0.85)
    const repulsion = ideal * ideal * 5.2
    const ex = this.ellipseRatio()
    const rxBoost = Math.pow(ex, 0.45)
    const ryBoost = 1 / Math.pow(ex, 0.25)
    const minGap = n > 400 ? 18 : 12

    // 1. Repulsion on awake nodes (against all n nodes), on the same backend as
    // the full tick: a hash workspace must never build a quadtree here.
    const theta = n > 15000 ? 1.2 : n > 5000 ? 1.05 : 0.85
    const thetaSq = theta * theta
    const useHash = this.repulsionBackend === 'hash'
    let qRoot = 0
    if (useHash) {
      // Rebuilding the lattice is ~6x cheaper than rebuilding the tree, so it is
      // rebuilt every wake tick instead of being reused across 3 of them.
      this.buildGridPyramid()
    } else if (this.qCount === 0 || this.wakeQuadAge >= 3) {
      qRoot = this.buildQuadtree()
      this.wakeQuadAge = 0
    } else {
      this.wakeQuadAge += 1
    }
    const q = this.qCell
    const child = this.qChild
    const stack = this.qStack
    const hsOut = this.hsOut
    for (let idx = 0; idx < awake.length; idx += 1) {
      const i = awake[idx]
      const ax = xs[i]
      const ay = ys[i]
      const ei = energy[i]
      let fx = 0
      let fy = 0
      if (useHash) {
        this.hashForceForNode(i, ax, ay, repulsion, thetaSq)
        fx = hsOut[0]
        fy = hsOut[1]
      } else {
        let top = 0
        stack[top] = qRoot
        top += 1
        while (top > 0) {
          top -= 1
          const cell = stack[top]
          const base = cell * Q_STRIDE
          const mass = q[base + Q_MASS]
          if (mass === 0 || q[base + Q_BODY] === i) continue
          const dx = q[base + Q_CX] - ax
          const dy = q[base + Q_CY] - ay
          const d2 = Math.max(dx * dx + dy * dy, 1)
          const c = cell * 4
          const size = q[base + Q_SIZE]
          const nw = child[c]
          const ne = child[c + 1]
          const sw = child[c + 2]
          const se = child[c + 3]
          const isLeaf = nw < 0 && ne < 0 && sw < 0 && se < 0
          if (isLeaf || size * size < thetaSq * d2) {
            const force = Math.min(110, (repulsion * mass) / d2)
            const invD = 1 / Math.sqrt(d2)
            const scale = force * invD
            fx += dx * scale
            fy += dy * scale
          } else {
            if (nw >= 0) {
              stack[top] = nw
              top += 1
            }
            if (ne >= 0) {
              stack[top] = ne
              top += 1
            }
            if (sw >= 0) {
              stack[top] = sw
              top += 1
            }
            if (se >= 0) {
              stack[top] = se
              top += 1
            }
          }
        }
      }
      vxs[i] -= fx * rxBoost * ei
      vys[i] -= fy * ryBoost * ei
    }

    // 2. Exact spatial-hash collisions for awake nodes against all n nodes,
    // waking sleeping nodes on actual physical collision. Small nodes use a fine
    // spatial hash while large hubs (r > LARGE_RADIUS_THRESHOLD) are checked via
    // bounding-box cell scans and direct large-node pairs.
    if (this.gridNext.length < n) {
      this.gridNext = new Int32Array(n)
      this.gridGx = new Int32Array(n)
      this.gridGy = new Int32Array(n)
    }
    let buckets = 1
    while (buckets < n * 2) buckets <<= 1
    if (this.gridHead.length !== buckets) this.gridHead = new Int32Array(buckets)
    const gHead = this.gridHead
    const gNext = this.gridNext
    const gxOf = this.gridGx
    const gyOf = this.gridGy
    const gMask = buckets - 1
    const isLarge = this.isLarge
    const large = this.largeNodes
    const largeLen = large.length
    const smallMaxR = this.smallMaxRadius
    const cellSize = Math.max(32, smallMaxR * 2 + minGap)
    const invCell = 1 / cellSize
    gHead.fill(-1)
    for (let i = 0; i < n; i += 1) {
      if (isLarge[i] !== 0) continue
      const gx = Math.floor(xs[i] * invCell)
      const gy = Math.floor(ys[i] * invCell)
      gxOf[i] = gx
      gyOf[i] = gy
      const h = (Math.imul(gx, 73856093) ^ Math.imul(gy, 19349663)) & gMask
      gNext[i] = gHead[h]
      gHead[h] = i
    }

    for (let idx = 0; idx < awake.length; idx += 1) {
      const i = awake[idx]
      const ax = xs[i]
      const ay = ys[i]
      const ar = radii[i] + minGap
      const ei = energy[i]
      let minGx: number
      let maxGx: number
      let minGy: number
      let maxGy: number
      if (isLarge[i] !== 0) {
        const reach = ar + smallMaxR
        minGx = Math.floor((ax - reach) * invCell)
        maxGx = Math.floor((ax + reach) * invCell)
        minGy = Math.floor((ay - reach) * invCell)
        maxGy = Math.floor((ay + reach) * invCell)
      } else {
        const gx = gxOf[i]
        const gy = gyOf[i]
        minGx = gx - 1
        maxGx = gx + 1
        minGy = gy - 1
        maxGy = gy + 1
      }
      for (let keyX = minGx; keyX <= maxGx; keyX += 1) {
        for (let keyY = minGy; keyY <= maxGy; keyY += 1) {
          const h = (Math.imul(keyX, 73856093) ^ Math.imul(keyY, 19349663)) & gMask
          for (let j = gHead[h]; j >= 0; j = gNext[j]) {
            if (j === i || gxOf[j] !== keyX || gyOf[j] !== keyY) continue
            const ej = energy[j]
            if (ej > WAKE_FLOOR && j < i) continue
            let dx = xs[j] - ax
            let dy = ys[j] - ay
            let d2 = dx * dx + dy * dy
            if (d2 < 0.01) {
              dx = (i % 7) - 3 + 0.5
              dy = (j % 11) - 5 + 0.5
              d2 = dx * dx + dy * dy
            }
            const minDist = ar + radii[j]
            if (d2 < minDist * minDist) {
              const d = Math.sqrt(d2)
              const basePush = ((minDist - d) / d) * 0.65
              vxs[i] -= dx * basePush * ei
              vys[i] -= dy * basePush * ei
              if (j !== pinned) {
                const nextEj = Math.max(ej, ei * 0.7)
                if (nextEj > energy[j]) energy[j] = nextEj
                vxs[j] += dx * basePush * nextEj
                vys[j] += dy * basePush * nextEj
              }
            }
          }
        }
      }
      // Also check awake node i against all large hubs.
      for (let b = 0; b < largeLen; b += 1) {
        const j = large[b]
        if (j === i) continue
        const ej = energy[j]
        if (ej > WAKE_FLOOR && j < i) continue
        let dx = xs[j] - ax
        let dy = ys[j] - ay
        let d2 = dx * dx + dy * dy
        if (d2 < 0.01) {
          dx = (i % 7) - 3 + 0.5
          dy = (j % 11) - 5 + 0.5
          d2 = dx * dx + dy * dy
        }
        const minDist = ar + radii[j]
        if (d2 < minDist * minDist) {
          const d = Math.sqrt(d2)
          const basePush = ((minDist - d) / d) * 0.65
          vxs[i] -= dx * basePush * ei
          vys[i] -= dy * basePush * ei
          if (j !== pinned) {
            const nextEj = Math.max(ej, ei * 0.7)
            if (nextEj > energy[j]) energy[j] = nextEj
            vxs[j] += dx * basePush * nextEj
            vys[j] += dy * basePush * nextEj
          }
        }
      }
    }

    // 3. Exact springs on edges incident to awake nodes, propagating energy
    // along stretched/compressed edges.
    const rest = this.edgeRest
    const stiff = this.edgeStiff
    for (let idx = 0; idx < awake.length; idx += 1) {
      const i = awake[idx]
      const ax = xs[i]
      const ay = ys[i]
      const ei = energy[i]
      const from = this.adjStart[i]
      const to = this.adjStart[i + 1]
      for (let k = from; k < to; k += 1) {
        const e = this.adjEdge[k]
        const j = this.adjOther[k]
        const dx = xs[j] - ax
        const dy = ys[j] - ay
        const d = Math.max(Math.sqrt(dx * dx + dy * dy), 0.01)
        const stretch = d - rest[e]
        const scale = (stretch * stiff[e] * ei) / d
        vxs[i] += dx * scale
        vys[i] += dy * scale
        if (j !== pinned && Math.abs(stretch) > 16) {
          const prop = ei * 0.62
          if (prop > energy[j]) energy[j] = prop
        }
      }
    }

    // 4. Gravity + integration + smooth energy decay on awake nodes.
    const gxFactor = 1 / (ex * ex)
    const gyFactor = Math.min(1.4, Math.sqrt(ex))
    let stillAwake = false
    for (let idx = 0; idx < awake.length; idx += 1) {
      const i = awake[idx]
      const ei = energy[i]
      const gravity = degrees[i] <= 1 ? 0.024 : 0.005
      let vx = (vxs[i] + (cx - xs[i]) * gravity * gxFactor * ei) * 0.84
      let vy = (vys[i] + (cy - ys[i]) * gravity * gyFactor * ei) * 0.84
      const speed = Math.sqrt(vx * vx + vy * vy)
      const maxWakeSpeed = 28
      let step = speed
      if (speed > maxWakeSpeed) {
        const scale = maxWakeSpeed / speed
        vx *= scale
        vy *= scale
        step = maxWakeSpeed
      }
      xs[i] += vx
      ys[i] += vy

      // Strict decay (no non-zero floor) so oscillating pockets can never keep
      // the simulation running forever; accelerate cooling after 100 idle ticks.
      const cooling = pinned < 0 && this.wakeTicksSinceInput > 100
      const decayRate = cooling ? 0.82 : step > 3 ? 0.96 : step > 1 ? 0.91 : 0.85
      const nextE = ei * decayRate
      if (nextE <= WAKE_FLOOR) {
        energy[i] = 0
        vxs[i] = 0
        vys[i] = 0
      } else {
        vxs[i] = vx
        vys[i] = vy
        energy[i] = nextE
        stillAwake = true
      }
    }
    // Also check if any newly woken node (propagated this tick) is above floor.
    if (!stillAwake) {
      for (let i = 0; i < n; i += 1) {
        if (i !== pinned && energy[i] > WAKE_FLOOR) {
          stillAwake = true
          break
        }
      }
    }
    this.wakeActive = stillAwake
    this.nodesDirty = true
  }

  setSize(width: number, height: number): void {
    this.width = Math.max(width, 320)
    this.height = Math.max(height, 240)
  }

  settle(maxTicks?: number): void {
    const n = this.nodeCount
    const defaultTicks = n > 2500 ? 800 : n > 1000 ? 500 : n > 400 ? 320 : 260
    const ticks = maxTicks !== undefined ? maxTicks : defaultTicks
    for (let i = 0; i < ticks && this.alpha > 0; i += 1) {
      this.tick()
    }
  }

  private applyRepulsionAndCollision(ideal: number, ex: number): void {
    const n = this.nodeCount
    const repulsion = ideal * ideal * 5.2
    const alpha = this.alpha
    const rxBoost = Math.pow(ex, 0.45)
    const ryBoost = 1 / Math.pow(ex, 0.25)
    const minGap = n > 400 ? 18 : 12

    if (n <= 180) {
      const xs = this.xs
      const ys = this.ys
      const vxs = this.vxs
      const vys = this.vys
      const radii = this.radii
      for (let i = 0; i < n; i += 1) {
        const ax = xs[i]
        const ay = ys[i]
        const ar = radii[i]
        for (let j = i + 1; j < n; j += 1) {
          let dx = xs[j] - ax
          let dy = ys[j] - ay
          let d2 = dx * dx + dy * dy
          if (d2 < 0.01) {
            dx = (i % 7) - 3 + 0.5
            dy = (j % 11) - 5 + 0.5
            d2 = dx * dx + dy * dy
          }
          const d = Math.sqrt(d2)
          const degreeBoost = 1 + Math.min(1.2, (ar + radii[j] - 10) * 0.04)
          const force = Math.min(68, (repulsion * degreeBoost) / d2)
          const ux = dx / d
          const uy = dy / d
          vxs[i] -= ux * force * alpha
          vys[i] -= uy * force * alpha
          vxs[j] += ux * force * alpha
          vys[j] += uy * force * alpha

          const minDist = ar + radii[j] + 10
          if (d < minDist) {
            const push = ((minDist - d) / d) * 0.55 * alpha
            vxs[i] -= dx * push
            vys[i] -= dy * push
            vxs[j] += dx * push
            vys[j] += dy * push
          }
        }
      }
      return
    }

    if (this.repulsionBackend === 'hash') {
      this.buildGridPyramid()
      this.applyHashRepulsion(repulsion, alpha, rxBoost, ryBoost)
      return
    }
    const root = this.buildQuadtree()
    this.applyQuadtreeRepulsion(root, repulsion, alpha, rxBoost, ryBoost)
  }

  private buildQuadtree(): number {
    const n = this.nodeCount
    const xs = this.xs
    const ys = this.ys
    const masses = this.masses
    let minX = Infinity
    let minY = Infinity
    let maxX = -Infinity
    let maxY = -Infinity
    for (let i = 0; i < n; i += 1) {
      const x = xs[i]
      const y = ys[i]
      if (x < minX) minX = x
      if (y < minY) minY = y
      if (x > maxX) maxX = x
      if (y > maxY) maxY = y
    }
    const span = Math.max(maxX - minX, maxY - minY, 1) + 2

    const need = n * 3 + 256
    if (this.qCell.length < need * Q_STRIDE) {
      let capacity = Math.max(1024, this.qCell.length / Q_STRIDE)
      while (capacity < need) capacity *= 2
      this.qCell = new Float32Array(capacity * Q_STRIDE)
      this.qChild = new Int32Array(capacity * 4)
    }
    this.qCount = 0
    const q = this.qCell
    const childArr = this.qChild
    const qCap = q.length / Q_STRIDE

    const root = this.createCell(minX - 1, minY - 1, span)
    for (let i = 0; i < n; i += 1) {
      const bx = xs[i]
      const by = ys[i]
      const bw = masses[i]
      let cell = root
      let depth = 0
      while (true) {
        const base = cell * Q_STRIDE
        const mass = q[base + Q_MASS]
        if (mass === 0) {
          q[base + Q_CX] = bx
          q[base + Q_CY] = by
          q[base + Q_MASS] = bw
          q[base + Q_BODY] = i
          break
        }
        const oldIdx = q[base + Q_BODY]
        if (oldIdx >= 0 && depth < 16) {
          q[base + Q_BODY] = -1
          if (this.qCount < qCap) {
            const half = q[base + Q_SIZE] * 0.5
            const ox = xs[oldIdx]
            const oy = ys[oldIdx]
            const east = ox >= q[base + Q_X] + half
            const south = oy >= q[base + Q_Y] + half
            const slot = cell * 4 + (south ? 2 : 0) + (east ? 1 : 0)
            const oc = this.createCell(
              q[base + Q_X] + (east ? half : 0),
              q[base + Q_Y] + (south ? half : 0),
              half,
            )
            childArr[slot] = oc
            const ocBase = oc * Q_STRIDE
            q[ocBase + Q_CX] = ox
            q[ocBase + Q_CY] = oy
            q[ocBase + Q_MASS] = masses[oldIdx]
            q[ocBase + Q_BODY] = oldIdx
          }
        }
        const total = mass + bw
        q[base + Q_CX] = (q[base + Q_CX] * mass + bx * bw) / total
        q[base + Q_CY] = (q[base + Q_CY] * mass + by * bw) / total
        q[base + Q_MASS] = total
        if (depth >= 16 || this.qCount >= qCap) break

        const half = q[base + Q_SIZE] * 0.5
        const east = bx >= q[base + Q_X] + half
        const south = by >= q[base + Q_Y] + half
        const slot = cell * 4 + (south ? 2 : 0) + (east ? 1 : 0)
        let nextCell = childArr[slot]
        if (nextCell < 0) {
          nextCell = this.createCell(
            q[base + Q_X] + (east ? half : 0),
            q[base + Q_Y] + (south ? half : 0),
            half,
          )
          childArr[slot] = nextCell
        }
        cell = nextCell
        depth += 1
      }
    }
    return root
  }

  private createCell(x: number, y: number, size: number): number {
    const cell = this.qCount
    this.qCount += 1
    const base = cell * Q_STRIDE
    const q = this.qCell
    q[base + Q_X] = x
    q[base + Q_Y] = y
    q[base + Q_SIZE] = size
    q[base + Q_CX] = 0
    q[base + Q_CY] = 0
    q[base + Q_MASS] = 0
    q[base + Q_BODY] = -1
    const c = cell * 4
    this.qChild[c] = -1
    this.qChild[c + 1] = -1
    this.qChild[c + 2] = -1
    this.qChild[c + 3] = -1
    return cell
  }

  private applyQuadtreeRepulsion(root: number, repulsion: number, alpha: number, rxBoost: number, ryBoost: number): void {
    const n = this.nodeCount
    const xs = this.xs
    const ys = this.ys
    const vxs = this.vxs
    const vys = this.vys
    const q = this.qCell
    const child = this.qChild
    const theta = n > 15000 ? 1.2 : n > 5000 ? 1.05 : 0.85
    const thetaSq = theta * theta
    const stack = this.qStack
    const pinned = this.pinnedIndex
    const rxAlpha = rxBoost * alpha
    const ryAlpha = ryBoost * alpha

    const period = this.adaptivePeriod(n, alpha, pinned, repulsion)
    const adaptive = period > 1
    // A cached force was produced by one structure; switching backends must not
    // reuse it.
    if (this.repCacheBackend !== 'quadtree') {
      this.repCacheBackend = 'quadtree'
      this.repCacheValid = false
    }
    const maxDriftSq = (this.adaptiveRepulsion?.maxDrift ?? 0) ** 2
    const fresh = !this.repCacheValid
    const cacheFx = this.repFx
    const cacheFy = this.repFy
    const refX = this.repRefX
    const refY = this.repRefY
    const age = this.repAge

    for (let i = 0; i < n; i += 1) {
      if (i === pinned) continue
      const ax = xs[i]
      const ay = ys[i]
      if (adaptive && !fresh) {
        const a = age[i] + 1
        const ddx = ax - refX[i]
        const ddy = ay - refY[i]
        if (a < period && ddx * ddx + ddy * ddy <= maxDriftSq) {
          age[i] = a
          vxs[i] -= cacheFx[i] * rxAlpha
          vys[i] -= cacheFy[i] * ryAlpha
          continue
        }
      }
      let fx = 0
      let fy = 0
      let top = 0
      stack[top] = root
      top += 1
      while (top > 0) {
        top -= 1
        const cell = stack[top]
        const base = cell * Q_STRIDE
        const mass = q[base + Q_MASS]
        if (mass === 0 || q[base + Q_BODY] === i) continue
        const dx = q[base + Q_CX] - ax
        const dy = q[base + Q_CY] - ay
        const d2 = Math.max(dx * dx + dy * dy, 1)
        const c = cell * 4
        const size = q[base + Q_SIZE]
        const nw = child[c]
        const ne = child[c + 1]
        const sw = child[c + 2]
        const se = child[c + 3]
        const isLeaf = nw < 0 && ne < 0 && sw < 0 && se < 0
        if (isLeaf || size * size < thetaSq * d2) {
          const force = Math.min(110, (repulsion * mass) / d2)
          const invD = 1 / Math.sqrt(d2)
          const scale = force * invD
          fx += dx * scale
          fy += dy * scale
        } else {
          if (nw >= 0) {
            stack[top] = nw
            top += 1
          }
          if (ne >= 0) {
            stack[top] = ne
            top += 1
          }
          if (sw >= 0) {
            stack[top] = sw
            top += 1
          }
          if (se >= 0) {
            stack[top] = se
            top += 1
          }
        }
      }
      vxs[i] -= fx * rxAlpha
      vys[i] -= fy * ryAlpha
      if (adaptive) {
        cacheFx[i] = fx
        cacheFy[i] = fy
        refX[i] = ax
        refY[i] = ay
        // First adaptive tick computes everyone; stagger ages so later
        // recomputes spread across the period instead of spiking together.
        age[i] = fresh ? i % period : 0
      }
    }
    if (adaptive) this.repCacheValid = true
  }

  /**
   * Build the multi-level uniform grid used by `applyHashRepulsion`.
   *
   * Level `k` is a dense 2^k x 2^k lattice covering the same square the quadtree
   * would use, stored as one contiguous slice; level 0 is the root cell. The
   * finest level is filled by a counting sort (histogram -> prefix sum ->
   * scatter) and every coarser level is a 4-child mass/centre-of-mass reduction.
   * Buffers are reused across ticks, so a steady-state tick performs no
   * allocation and no pointer walk.
   */
  private buildGridPyramid(): void {
    const n = this.nodeCount
    const xs = this.xs
    const ys = this.ys
    let minX = Infinity
    let minY = Infinity
    let maxX = -Infinity
    let maxY = -Infinity
    for (let i = 0; i < n; i += 1) {
      const x = xs[i]
      const y = ys[i]
      if (x < minX) minX = x
      if (y < minY) minY = y
      if (x > maxX) maxX = x
      if (y > maxY) maxY = y
    }
    const span = Math.max(maxX - minX, maxY - minY, 1) + 2
    const originX = minX - 1
    const originY = minY - 1

    // Cap the lattice at 256^2: the coordinate packing below uses one byte per
    // axis, and past that only the near field shrinks.
    let dim = 16
    while (dim < 256 && dim * dim * HS_TARGET_PER_CELL < n) dim <<= 1
    let levels = 0
    while ((1 << levels) < dim) levels += 1

    if (this.hsStart.length < levels + 2) this.hsStart = new Int32Array(levels + 2)
    if (this.hsLevelSizeSq.length < levels + 1) this.hsLevelSizeSq = new Float64Array(levels + 1)
    if (this.hsCellStart.length < dim * dim + 1) {
      this.hsCellStart = new Int32Array(dim * dim + 1)
      this.hsCounts = new Int32Array(dim * dim)
      this.hsCursor = new Int32Array(dim * dim)
    }
    if (this.hsNodes.length < n) this.hsNodes = new Int32Array(n)

    let total = 0
    for (let k = 0; k <= levels; k += 1) {
      const w = 1 << k
      this.hsStart[k] = total
      this.hsLevelSizeSq[k] = (span / w) * (span / w)
      total += w * w
    }
    this.hsStart[levels + 1] = total
    if (this.hsCell.length < total * 4) this.hsCell = new Float32Array(total * 4)
    this.hsCell.fill(0, 0, total * 4)

    const W = dim
    const cells = W * W
    const inv = W / span
    const counts = this.hsCounts
    counts.fill(0, 0, cells)
    for (let i = 0; i < n; i += 1) {
      let cx = ((xs[i] - originX) * inv) | 0
      let cy = ((ys[i] - originY) * inv) | 0
      if (cx < 0) cx = 0
      else if (cx >= W) cx = W - 1
      if (cy < 0) cy = 0
      else if (cy >= W) cy = W - 1
      counts[cy * W + cx] += 1
    }

    const cellStart = this.hsCellStart
    let sum = 0
    for (let c = 0; c < cells; c += 1) {
      cellStart[c] = sum
      sum += counts[c]
    }
    cellStart[cells] = sum

    const cursor = this.hsCursor
    for (let c = 0; c < cells; c += 1) cursor[c] = cellStart[c]

    const grid = this.hsCell
    const masses = this.masses
    const cellNodes = this.hsNodes
    const finest = this.hsStart[levels]
    for (let i = 0; i < n; i += 1) {
      let cx = ((xs[i] - originX) * inv) | 0
      let cy = ((ys[i] - originY) * inv) | 0
      if (cx < 0) cx = 0
      else if (cx >= W) cx = W - 1
      if (cy < 0) cy = 0
      else if (cy >= W) cy = W - 1
      const c = cy * W + cx
      cellNodes[cursor[c]] = i
      cursor[c] += 1
      const m = masses[i]
      const base = (finest + c) * 4
      grid[base] += m
      grid[base + 1] += xs[i] * m
      grid[base + 2] += ys[i] * m
    }
    for (let c = 0; c < cells; c += 1) {
      const base = (finest + c) * 4
      const m = grid[base]
      if (m > 0) {
        grid[base + 1] /= m
        grid[base + 2] /= m
      }
    }

    // Bottom-up reduction: each coarse cell absorbs its four children.
    for (let k = levels - 1; k >= 0; k -= 1) {
      const w = 1 << k
      const w2 = w * 2
      const rowFloats = w2 * 4
      const startK = this.hsStart[k]
      const startK1 = this.hsStart[k + 1]
      for (let y = 0; y < w; y += 1) {
        for (let x = 0; x < w; x += 1) {
          const b0 = (startK1 + (y * 2) * w2 + x * 2) * 4
          const b1 = b0 + 4
          const b2 = b0 + rowFloats
          const b3 = b2 + 4
          const m0 = grid[b0]
          const m1 = grid[b1]
          const m2 = grid[b2]
          const m3 = grid[b3]
          const m = m0 + m1 + m2 + m3
          const out = (startK + y * w + x) * 4
          grid[out] = m
          if (m > 0) {
            grid[out + 1] = (grid[b0 + 1] * m0 + grid[b1 + 1] * m1 + grid[b2 + 1] * m2 + grid[b3 + 1] * m3) / m
            grid[out + 2] = (grid[b0 + 2] * m0 + grid[b1 + 2] * m1 + grid[b2 + 2] * m2 + grid[b3 + 2] * m3) / m
          }
        }
      }
    }

    this.hsLevels = levels
  }

  /**
   * Grid repulsion for a single node, used by the wake (drag) path where only a
   * handful of nodes are awake. `applyHashRepulsion` keeps its own inlined copy
   * of this descent: at 30k nodes the per-node call plus the `hsOut` round-trip
   * costs ~1.9ms per tick, so the hot path does not pay for the factoring.
   */
  private hashForceForNode(i: number, ax: number, ay: number, repulsion: number, thetaSq: number): void {
    const xs = this.xs
    const ys = this.ys
    const masses = this.masses
    const grid = this.hsCell
    const levelStart = this.hsStart
    const levelSizeSq = this.hsLevelSizeSq
    const levels = this.hsLevels
    const cellStart = this.hsCellStart
    const cellNodes = this.hsNodes
    const stack = this.hsStack
    const levelOf = this.hsLevelOf
    const out = this.hsOut

    let fx = 0
    let fy = 0
    let top = 0
    stack[top] = 0
    levelOf[top] = 0
    top += 1
    while (top > 0) {
      top -= 1
      const cell = stack[top]
      const level = levelOf[top]
      const base = cell * 4
      const mass = grid[base]
      if (mass === 0) continue
      if (level === levels) {
        // `cell` is absolute in the shared buffer; the bucket offsets are
        // indexed by the finest lattice's local id.
        const local = cell - levelStart[levels]
        const from = cellStart[local]
        const to = cellStart[local + 1]
        for (let k = from; k < to; k += 1) {
          const j = cellNodes[k]
          if (j === i) continue
          const ex = xs[j] - ax
          const ey = ys[j] - ay
          let e2 = ex * ex + ey * ey
          if (e2 < 1) e2 = 1
          const eScale = Math.min(110, (repulsion * masses[j]) / e2) / Math.sqrt(e2)
          fx += ex * eScale
          fy += ey * eScale
        }
        continue
      }
      const dx = grid[base + 1] - ax
      const dy = grid[base + 2] - ay
      let d2 = dx * dx + dy * dy
      if (d2 < 1) d2 = 1
      if (levelSizeSq[level] < thetaSq * d2) {
        const scale = Math.min(110, (repulsion * mass) / d2) / Math.sqrt(d2)
        fx += dx * scale
        fy += dy * scale
      } else {
        // Child cells of local id `l` (with x = l & (w-1)) sit at
        // 4*l - 2*x, +1, +2w, +2w+1: pure index arithmetic, no coordinate
        // unpacking.
        const local = cell - levelStart[level]
        const x = local & ((1 << level) - 1)
        const row = 1 << (level + 1)
        const child = levelStart[level + 1] + (local << 2) - (x << 1)
        const nextLevel = level + 1
        stack[top] = child
        levelOf[top] = nextLevel
        top += 1
        stack[top] = child + 1
        levelOf[top] = nextLevel
        top += 1
        stack[top] = child + row
        levelOf[top] = nextLevel
        top += 1
        stack[top] = child + row + 1
        levelOf[top] = nextLevel
        top += 1
      }
    }
    out[0] = fx
    out[1] = fy
  }

  /**
   * Barnes-Hut equivalent on the uniform grid: same force law, same theta
   * acceptance test, same distance clamp and cap. Far cells contribute as one
   * (mass, centre of mass) body; the finest level is resolved node by node so a
   * bucket never folds a node into its own aggregate.
   */
  private applyHashRepulsion(repulsion: number, alpha: number, rxBoost: number, ryBoost: number): void {
    const n = this.nodeCount
    const xs = this.xs
    const ys = this.ys
    const vxs = this.vxs
    const vys = this.vys
    const masses = this.masses
    const grid = this.hsCell
    const levelStart = this.hsStart
    const levelSizeSq = this.hsLevelSizeSq
    const levels = this.hsLevels
    const cellStart = this.hsCellStart
    const cellNodes = this.hsNodes
    const stack = this.hsStack
    const levelOf = this.hsLevelOf
    const theta = n > 15000 ? 1.2 : n > 5000 ? 1.05 : 0.85
    const thetaSq = theta * theta
    const pinned = this.pinnedIndex
    const rxAlpha = rxBoost * alpha
    const ryAlpha = ryBoost * alpha

    const period = this.adaptivePeriod(n, alpha, pinned, repulsion)
    const adaptive = period > 1
    if (this.repCacheBackend !== 'hash') {
      this.repCacheBackend = 'hash'
      this.repCacheValid = false
    }
    const maxDriftSq = (this.adaptiveRepulsion?.maxDrift ?? 0) ** 2
    const fresh = !this.repCacheValid
    const cacheFx = this.repFx
    const cacheFy = this.repFy
    const refX = this.repRefX
    const refY = this.repRefY
    const age = this.repAge

    for (let i = 0; i < n; i += 1) {
      if (i === pinned) continue
      const ax = xs[i]
      const ay = ys[i]
      if (adaptive && !fresh) {
        const a = age[i] + 1
        const ddx = ax - refX[i]
        const ddy = ay - refY[i]
        if (a < period && ddx * ddx + ddy * ddy <= maxDriftSq) {
          age[i] = a
          vxs[i] -= cacheFx[i] * rxAlpha
          vys[i] -= cacheFy[i] * ryAlpha
          continue
        }
      }
      let fx = 0
      let fy = 0
      let top = 0
      stack[top] = 0
      levelOf[top] = 0
      top += 1
      while (top > 0) {
        top -= 1
        const cell = stack[top]
        const level = levelOf[top]
        const base = cell * 4
        const mass = grid[base]
        if (mass === 0) continue
        if (level === levels) {
          // `cell` is absolute in the shared buffer; the bucket offsets are
          // indexed by the finest lattice's local id.
          const local = cell - levelStart[levels]
          const from = cellStart[local]
          const to = cellStart[local + 1]
          for (let k = from; k < to; k += 1) {
            const j = cellNodes[k]
            if (j === i) continue
            const ex = xs[j] - ax
            const ey = ys[j] - ay
            let e2 = ex * ex + ey * ey
            if (e2 < 1) e2 = 1
            const eScale = Math.min(110, (repulsion * masses[j]) / e2) / Math.sqrt(e2)
            fx += ex * eScale
            fy += ey * eScale
          }
          continue
        }
        const dx = grid[base + 1] - ax
        const dy = grid[base + 2] - ay
        let d2 = dx * dx + dy * dy
        if (d2 < 1) d2 = 1
        if (levelSizeSq[level] < thetaSq * d2) {
          const scale = Math.min(110, (repulsion * mass) / d2) / Math.sqrt(d2)
          fx += dx * scale
          fy += dy * scale
        } else {
          // Child cells of local id `l` (with x = l & (w-1)) sit at
          // 4*l - 2*x, +1, +2w, +2w+1: pure index arithmetic, no coordinate
          // unpacking.
          const local = cell - levelStart[level]
          const x = local & ((1 << level) - 1)
          const row = 1 << (level + 1)
          const child = levelStart[level + 1] + (local << 2) - (x << 1)
          const nextLevel = level + 1
          stack[top] = child
          levelOf[top] = nextLevel
          top += 1
          stack[top] = child + 1
          levelOf[top] = nextLevel
          top += 1
          stack[top] = child + row
          levelOf[top] = nextLevel
          top += 1
          stack[top] = child + row + 1
          levelOf[top] = nextLevel
          top += 1
        }
      }
      vxs[i] -= fx * rxAlpha
      vys[i] -= fy * ryAlpha
      if (adaptive) {
        cacheFx[i] = fx
        cacheFy[i] = fy
        refX[i] = ax
        refY[i] = ay
        age[i] = fresh ? i % period : 0
      }
    }
    if (adaptive) this.repCacheValid = true
  }

  /**
   * Reuse period (in ticks) for cached repulsion: 1 means exact. Also owns the
   * cache lifecycle (allocation and invalidation).
   */
  private adaptivePeriod(n: number, alpha: number, pinned: number, repulsion: number): number {
    const opts = this.adaptiveRepulsion
    if (!opts || n < opts.minNodes || pinned >= 0 || alpha >= opts.startAlpha) {
      this.repCacheValid = false
      return 1
    }
    if (this.repFx.length < n) {
      this.repFx = new Float64Array(n)
      this.repFy = new Float64Array(n)
      this.repRefX = new Float64Array(n)
      this.repRefY = new Float64Array(n)
      this.repAge = new Int32Array(n)
      this.repCacheValid = false
    }
    // The cached force embeds `repulsion` (size-dependent); a resize invalidates it.
    if (this.repCacheRepulsion !== repulsion) {
      this.repCacheRepulsion = repulsion
      this.repCacheValid = false
    }
    return alpha < opts.deepAlpha ? 3 : 2
  }

  private applyCollisions(minGap: number, alpha: number): void {
    const n = this.nodeCount
    const xs = this.xs
    const ys = this.ys
    const vxs = this.vxs
    const vys = this.vys
    const radii = this.radii
    if (this.gridNext.length < n) {
      this.gridNext = new Int32Array(n)
      this.gridGx = new Int32Array(n)
      this.gridGy = new Int32Array(n)
    }
    let buckets = 1
    while (buckets < n * 2) buckets <<= 1
    if (this.gridHead.length !== buckets) this.gridHead = new Int32Array(buckets)

    const head = this.gridHead
    const next = this.gridNext
    const gxOf = this.gridGx
    const gyOf = this.gridGy
    const mask = buckets - 1
    const isLarge = this.isLarge
    const large = this.largeNodes
    const largeLen = large.length
    const smallMaxR = this.smallMaxRadius
    const cellSize = Math.max(32, smallMaxR * 2 + minGap)
    const invCell = 1 / cellSize
    // Critically-damped position-based collision projection: kept <= 0.38 so
    // nodes surrounded by 4-6 neighbors never over-relax or wobble in place.
    const posStrength = Math.max(0.24, Math.min(0.38, 0.24 + alpha * 0.18))
    const pinned = this.pinnedIndex

    head.fill(-1)
    for (let i = 0; i < n; i += 1) {
      if (isLarge[i] !== 0) continue
      const gx = Math.floor(xs[i] * invCell)
      const gy = Math.floor(ys[i] * invCell)
      gxOf[i] = gx
      gyOf[i] = gy
      const h = (Math.imul(gx, 73856093) ^ Math.imul(gy, 19349663)) & mask
      next[i] = head[h]
      head[h] = i
    }

    // 1. Large-vs-large and large-vs-small collisions first so small nodes
    // pushed outward by mega-hubs are immediately resolved in the small-vs-small pass.
    for (let a = 0; a < largeLen; a += 1) {
      const i = large[a]
      let ax = xs[i]
      let ay = ys[i]
      const ri = radii[i]
      const ar = ri + minGap

      // Large-vs-large pairs (O(L^2), negligible for a few dozen hubs).
      for (let b = a + 1; b < largeLen; b += 1) {
        const j = large[b]
        let dx = xs[j] - ax
        let dy = ys[j] - ay
        let d2 = dx * dx + dy * dy
        if (d2 < 0.01) {
          dx = (i % 7) - 3 + 0.5
          dy = (j % 11) - 5 + 0.5
          d2 = dx * dx + dy * dy
        }
        const rj = radii[j]
        const minDist = ar + rj
        if (d2 < minDist * minDist) {
          const d = Math.sqrt(d2)
          const corr = ((minDist - d) / d) * posStrength
          const rSum = ri + rj
          const wi = i === pinned ? 0 : j === pinned ? 1 : rj / rSum
          const wj = j === pinned ? 0 : i === pinned ? 1 : ri / rSum
          const cx = dx * corr
          const cy = dy * corr
          ax -= cx * wi
          ay -= cy * wi
          xs[j] += cx * wj
          ys[j] += cy * wj
          vxs[j] *= 0.9
          vys[j] *= 0.9
        }
      }

      // Large-vs-small: scan only the fine spatial-hash cells overlapped by
      // this hub's bounding box [ax - reach, ax + reach] x [ay - reach, ay + reach].
      const reach = ar + smallMaxR
      const minGx = Math.floor((ax - reach) * invCell)
      const maxGx = Math.floor((ax + reach) * invCell)
      const minGy = Math.floor((ay - reach) * invCell)
      const maxGy = Math.floor((ay + reach) * invCell)
      for (let keyX = minGx; keyX <= maxGx; keyX += 1) {
        for (let keyY = minGy; keyY <= maxGy; keyY += 1) {
          const h = (Math.imul(keyX, 73856093) ^ Math.imul(keyY, 19349663)) & mask
          for (let j = head[h]; j >= 0; j = next[j]) {
            if (gxOf[j] !== keyX || gyOf[j] !== keyY) continue
            let dx = xs[j] - ax
            let dy = ys[j] - ay
            let d2 = dx * dx + dy * dy
            if (d2 < 0.01) {
              dx = (i % 7) - 3 + 0.5
              dy = (j % 11) - 5 + 0.5
              d2 = dx * dx + dy * dy
            }
            const rj = radii[j]
            const minDist = ar + rj
            if (d2 < minDist * minDist) {
              const d = Math.sqrt(d2)
              const corr = ((minDist - d) / d) * posStrength
              const rSum = ri + rj
              const wi = i === pinned ? 0 : j === pinned ? 1 : rj / rSum
              const wj = j === pinned ? 0 : i === pinned ? 1 : ri / rSum
              const cx = dx * corr
              const cy = dy * corr
              ax -= cx * wi
              ay -= cy * wi
              xs[j] += cx * wj
              ys[j] += cy * wj
              vxs[j] *= 0.9
              vys[j] *= 0.9
            }
          }
        }
      }

      xs[i] = ax
      ys[i] = ay
    }

    // 2. Small-vs-small collisions in the fine spatial hash.
    for (let i = 0; i < n; i += 1) {
      if (isLarge[i] !== 0) continue
      let ax = xs[i]
      let ay = ys[i]
      const ri = radii[i]
      const ar = ri + minGap
      const gx = gxOf[i]
      const gy = gyOf[i]

      // Same-cell pairs: `next[i]` only visits nodes j < i in this bucket.
      for (let j = next[i]; j >= 0; j = next[j]) {
        if (gxOf[j] !== gx || gyOf[j] !== gy) continue
        let dx = xs[j] - ax
        let dy = ys[j] - ay
        let d2 = dx * dx + dy * dy
        if (d2 < 0.01) {
          dx = (i % 7) - 3 + 0.5
          dy = (j % 11) - 5 + 0.5
          d2 = dx * dx + dy * dy
        }
        const rj = radii[j]
        const minDist = ar + rj
        if (d2 < minDist * minDist) {
          const d = Math.sqrt(d2)
          const corr = ((minDist - d) / d) * posStrength
          const rSum = ri + rj
          const wi = i === pinned ? 0 : j === pinned ? 1 : rj / rSum
          const wj = j === pinned ? 0 : i === pinned ? 1 : ri / rSum
          const cx = dx * corr
          const cy = dy * corr
          ax -= cx * wi
          ay -= cy * wi
          xs[j] += cx * wj
          ys[j] += cy * wj
          vxs[j] *= 0.9
          vys[j] *= 0.9
        }
      }

      // Four forward neighbor cells cover every adjacent cell pair once.
      for (let dir = 0; dir < 4; dir += 1) {
        const keyX = dir === 0 ? gx + 1 : dir === 1 ? gx - 1 : dir === 2 ? gx : gx + 1
        const keyY = dir === 0 ? gy : gy + 1
        const h = (Math.imul(keyX, 73856093) ^ Math.imul(keyY, 19349663)) & mask
        for (let j = head[h]; j >= 0; j = next[j]) {
          if (gxOf[j] !== keyX || gyOf[j] !== keyY) continue
          let dx = xs[j] - ax
          let dy = ys[j] - ay
          let d2 = dx * dx + dy * dy
          if (d2 < 0.01) {
            dx = (i % 7) - 3 + 0.5
            dy = (j % 11) - 5 + 0.5
            d2 = dx * dx + dy * dy
          }
          const rj = radii[j]
          const minDist = ar + rj
          if (d2 < minDist * minDist) {
            const d = Math.sqrt(d2)
            const corr = ((minDist - d) / d) * posStrength
            const rSum = ri + rj
            const wi = i === pinned ? 0 : j === pinned ? 1 : rj / rSum
            const wj = j === pinned ? 0 : i === pinned ? 1 : ri / rSum
            const cx = dx * corr
            const cy = dy * corr
            ax -= cx * wi
            ay -= cy * wi
            xs[j] += cx * wj
            ys[j] += cy * wj
            vxs[j] *= 0.9
            vys[j] *= 0.9
          }
        }
      }

      xs[i] = ax
      ys[i] = ay
    }
  }

  tick(): void {
    const n = this.nodeCount
    if (n === 0 || this.alpha <= 0) {
      this.alpha = 0
      this.lastAlpha = 0
      return
    }
    if (this.alpha > this.lastAlpha) {
      this.ticksInPhase = 0
      this.initialAlpha = Math.max(this.alpha, 0.2)
      this.repCacheValid = false
    }
    const cx = this.width / 2
    const cy = this.height / 2
    const ideal = Math.max(46, Math.sqrt((this.width * this.height) / n) * 0.85)
    const alpha = this.alpha
    const ex = this.ellipseRatio()

    this.applyRepulsionAndCollision(ideal, ex)

    const xs = this.xs
    const ys = this.ys
    const vxs = this.vxs
    const vys = this.vys
    const degrees = this.degrees

    const src = this.edgeSrc
    const dst = this.edgeDst
    const rest = this.edgeRest
    const stiff = this.edgeStiff
    for (let e = 0; e < src.length; e += 1) {
      const s = src[e]
      const t = dst[e]
      const dx = xs[t] - xs[s]
      const dy = ys[t] - ys[s]
      const d = Math.max(Math.sqrt(dx * dx + dy * dy), 0.01)
      const invD = ((d - rest[e]) * stiff[e] * alpha) / d
      const fx = dx * invD
      const fy = dy * invD
      vxs[s] += fx
      vys[s] += fy
      vxs[t] -= fx
      vys[t] -= fy
    }

    const densityScale = n <= 160 ? 1 : Math.sqrt(n / 160)
    const highAlphaRamp = Math.max(0, (alpha - 0.2) / 0.8)
    const speedBoost = n <= 160 ? 1 : Math.min(3.5, 1 + (densityScale - 1) * 0.45 * highAlphaRamp)
    const maxSpeed = 14 * speedBoost

    const hasClusters = this.clusterCount > 1 && this.clusterId !== null
    if (hasClusters) this.ensureClusterAnchors()
    const clusterId = this.clusterId
    const clusterCount = this.clusterCount
    const clusterX = this.clusterX
    const clusterY = this.clusterY

    const gxFactor = 1 / (ex * ex)
    const gyFactor = Math.min(1.4, Math.sqrt(ex))
    const pinned = this.pinnedIndex
    const damping = alpha < 0.08 ? 0.78 : 0.85
    let sumDisp = 0
    let movingCount = 0
    let movedCount = 0
    for (let i = 0; i < n; i += 1) {
      if (i === pinned) {
        vxs[i] = 0
        vys[i] = 0
        continue
      }
      const x = xs[i]
      const y = ys[i]
      const deg = degrees[i]
      const gravity = deg <= 1 ? 0.024 : 0.005
      let vx = vxs[i] + (cx - x) * gravity * gxFactor * alpha
      let vy = vys[i] + (cy - y) * gravity * gyFactor * alpha

      if (hasClusters) {
        const cid = clusterId![i]
        if (cid >= 0 && cid < clusterCount) {
          const clusterPull = deg <= 1 ? 0.006 : 0.004
          vx += (clusterX[cid] - x) * clusterPull * alpha
          vy += (clusterY[cid] - y) * clusterPull * alpha
        }
      }

      vx *= damping
      vy *= damping
      const speed = Math.sqrt(vx * vx + vy * vy)
      let step = speed
      if (speed > maxSpeed) {
        const scale = maxSpeed / speed
        vx *= scale
        vy *= scale
        step = maxSpeed
      }
      vxs[i] = vx
      vys[i] = vy
      xs[i] = x + vx
      ys[i] = y + vy
      sumDisp += step
      if (step > 1.0) movingCount += 1
      movedCount += 1
    }

    // Post-integration position-based collision projection: run a second pass
    // during early formation (alpha >= 0.35) for graphs <= 15k nodes so
    // decompression finishes upfront; for > 15k nodes a single fine-grid pass
    // per tick avoids doubling collision cost while preserving ~0% visual overlap.
    if (n > 180 && this.collisionsEnabled) {
      const minGap = n > 400 ? 22 : 14
      this.applyCollisions(minGap, alpha)
      if (alpha >= 0.35 && n <= 15000) {
        this.applyCollisions(minGap, alpha)
      }
    }

    this.nodesDirty = true

    const decay = n > 2500 ? 0.99 : n > 400 ? 0.986 : 0.978
    this.alpha *= decay
    this.ticksInPhase += 1

    const avgDisp = movedCount > 0 ? sumDisp / movedCount : 0
    const movingRatio = movedCount > 0 ? movingCount / movedCount : 0
    const isGentle = this.initialAlpha <= 0.3
    const lowAlpha = isGentle ? this.alpha <= 0.05 && this.ticksInPhase >= 24 : this.alpha <= 0.035
    // Stop once the bulk of the graph is visually still (sub-pixel avg motion
    // and < 2% of nodes moving > 1 px/tick) instead of letting 1-2 pinched
    // outliers keep the whole simulation trembling until maxBudget.
    const dispSettled = isGentle
      ? avgDisp <= 0.3 && movingRatio <= 0.03
      : avgDisp <= 0.4 && movingRatio <= 0.025
    const maxBudget =
      this.tickBudget ?? (n > 2500 ? Math.min(600, Math.round(380 + n * 0.008)) : n > 400 ? 340 : 210)
    if ((lowAlpha && dispSettled) || this.ticksInPhase >= maxBudget || this.alpha < 0.008) {
      this.alpha = 0
      vxs.fill(0)
      vys.fill(0)
    }
    this.lastAlpha = this.alpha
  }

  bounds(): { minX: number; minY: number; maxX: number; maxY: number } {
    const n = this.nodeCount
    if (n === 0) {
      return { minX: 0, minY: 0, maxX: this.width, maxY: this.height }
    }
    const xs = this.xs
    const ys = this.ys
    const radii = this.radii
    let minX = Infinity
    let minY = Infinity
    let maxX = -Infinity
    let maxY = -Infinity
    for (let i = 0; i < n; i += 1) {
      const x = xs[i]
      const y = ys[i]
      const r = radii[i]
      if (x - r < minX) minX = x - r
      if (y - r < minY) minY = y - r
      if (x + r > maxX) maxX = x + r
      if (y + r > maxY) maxY = y + r
    }
    return { minX, minY, maxX, maxY }
  }
}

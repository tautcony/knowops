/**
 * Multilevel layout scaffold.
 *
 * Multilevel layout (as in sfdp / FM3) lays out a coarsened graph first, then
 * prolongs positions onto the next finer level and refines them. `ForceLayout`
 * is the refiner at every level: it already accepts `previous` coordinates and a
 * low `initialAlpha`, so the only missing pieces are a coarsener and the
 * prolongation step.
 *
 * Today `identityCoarsener` returns one level, so `layoutMultilevel` is exactly
 * `ForceLayout.fromCompact`. A real coarsener (e.g. heavy-edge matching) plugs in
 * by returning coarse -> fine `LayoutLevel`s without touching the refiner.
 */
import { ForceLayout, MAX_NODE_RADIUS, type CompactLayoutSpec } from './forceLayout.ts'

export interface LayoutLevel {
  /** Graph at this level; `previous` is filled in by prolongation. */
  spec: CompactLayoutSpec
  /**
   * For every node of this level, the index of its parent in the next coarser
   * level. Absent on the coarsest level.
   */
  parentOf?: Int32Array
}

/** Returns levels ordered coarse -> fine; the last one must be `spec` itself. */
export type Coarsener = (spec: CompactLayoutSpec) => LayoutLevel[]

export const identityCoarsener: Coarsener = (spec) => [{ spec }]

export interface HeavyEdgeOptions {
  /** Stop coarsening once a level has at most this many nodes. */
  minNodes?: number
  /** Stop when a level keeps more than this fraction of the finer level's nodes. */
  maxRatio?: number
  maxLevels?: number
}

/**
 * Heavy-edge matching coarsener. Each pass pairs a node with its unmatched
 * neighbour over the heaviest edge (light nodes first, ties by index, so the
 * result is deterministic) and merges the pair. Coarse radius conserves area,
 * degree sums, parallel edges merge with summed weights and self-loops vanish.
 */
export function heavyEdgeCoarsener(options: HeavyEdgeOptions = {}): Coarsener {
  const minNodes = options.minNodes ?? 400
  const maxRatio = options.maxRatio ?? 0.85
  const maxLevels = options.maxLevels ?? 8
  return (spec) => {
    const chain: LayoutLevel[] = [{ spec }]
    while (chain.length <= maxLevels) {
      const fine = chain[0].spec
      const n = fine.ids.length
      if (n <= minNodes) break
      const step = coarsenOnce(fine, chain.length)
      if (step.spec.ids.length > n * maxRatio) break
      // `step.parentOf` belongs to the finer level it was derived from.
      chain[0] = { spec: fine, parentOf: step.parentOf }
      chain.unshift({ spec: step.spec })
    }
    return chain
  }
}

function coarsenOnce(fine: CompactLayoutSpec, depth: number): { spec: CompactLayoutSpec; parentOf: Int32Array } {
  const n = fine.ids.length
  const m = fine.edgeSrc.length
  const start = new Int32Array(n + 1)
  for (let e = 0; e < m; e += 1) {
    start[fine.edgeSrc[e] + 1] += 1
    start[fine.edgeDst[e] + 1] += 1
  }
  for (let i = 0; i < n; i += 1) start[i + 1] += start[i]
  const fill = start.slice(0, n)
  const adj = new Int32Array(m * 2)
  for (let e = 0; e < m; e += 1) {
    adj[fill[fine.edgeSrc[e]]++] = e
    adj[fill[fine.edgeDst[e]]++] = e
  }

  const order = Int32Array.from({ length: n }, (_, i) => i)
  order.sort((a, b) => fine.degree[a] - fine.degree[b] || a - b)
  const parentOf = new Int32Array(n).fill(-1)
  let coarseCount = 0
  for (let oi = 0; oi < n; oi += 1) {
    const u = order[oi]
    if (parentOf[u] >= 0) continue
    let best = -1
    let bestW = -Infinity
    for (let k = start[u]; k < start[u + 1]; k += 1) {
      const e = adj[k]
      const v = fine.edgeSrc[e] === u ? fine.edgeDst[e] : fine.edgeSrc[e]
      if (v === u || parentOf[v] >= 0) continue
      const w = fine.edgeWeight[e]
      if (w > bestW || (w === bestW && v < best)) {
        bestW = w
        best = v
      }
    }
    parentOf[u] = coarseCount
    if (best >= 0) parentOf[best] = coarseCount
    coarseCount += 1
  }

  const radiusSq = new Float64Array(coarseCount)
  const degree = new Int32Array(coarseCount)
  const clusterId = fine.clusterId ? new Int32Array(coarseCount).fill(-1) : undefined
  for (let i = 0; i < n; i += 1) {
    const p = parentOf[i]
    radiusSq[p] += fine.radius[i] * fine.radius[i]
    degree[p] += fine.degree[i]
    if (clusterId && clusterId[p] < 0) clusterId[p] = fine.clusterId![i]
  }
  const radius = new Float32Array(coarseCount)
  for (let p = 0; p < coarseCount; p += 1) radius[p] = Math.min(MAX_NODE_RADIUS, Math.sqrt(radiusSq[p]))

  const merged = new Map<number, number>()
  for (let e = 0; e < m; e += 1) {
    const a = parentOf[fine.edgeSrc[e]]
    const b = parentOf[fine.edgeDst[e]]
    if (a === b) continue
    const key = Math.min(a, b) * coarseCount + Math.max(a, b)
    merged.set(key, (merged.get(key) ?? 0) + fine.edgeWeight[e])
  }
  const edgeSrc = new Int32Array(merged.size)
  const edgeDst = new Int32Array(merged.size)
  const edgeWeight = new Float64Array(merged.size)
  let k = 0
  for (const [key, w] of merged) {
    edgeSrc[k] = Math.floor(key / coarseCount)
    edgeDst[k] = key % coarseCount
    edgeWeight[k] = w
    k += 1
  }
  const ids = new Array<string>(coarseCount)
  for (let p = 0; p < coarseCount; p += 1) ids[p] = `L${depth}:${p}`
  return {
    parentOf,
    spec: {
      ids,
      radius,
      degree,
      edgeSrc,
      edgeDst,
      edgeWeight,
      width: fine.width,
      height: fine.height,
      clusterId,
      clusterCount: clusterId ? fine.clusterCount : undefined,
    },
  }
}

export interface MultilevelOptions {
  coarsen?: Coarsener
  /** Ticks spent refining each coarse level before prolonging. */
  ticksPerLevel?: number
  /** Initial alpha for refinement levels after the coarsest. */
  refineAlpha?: number
  /** Tick budget of the finest level (the caller's tick loop runs it). */
  fineTicks?: number
}

/**
 * Below this size a direct layout is as fast and keeps the existing animation;
 * measured gains start around a few thousand nodes.
 */
export const MULTILEVEL_MIN_NODES = 3000

/**
 * Spread children around their parent so they do not start stacked. The offset
 * is a deterministic function of the child index, keeping layouts reproducible.
 */
export function prolongPositions(
  parentPositions: Float32Array,
  parentOf: Int32Array,
  jitter: number,
): Float32Array {
  const out = new Float32Array(parentOf.length * 2)
  for (let i = 0; i < parentOf.length; i += 1) {
    const p = parentOf[i]
    const angle = ((i * 2654435761) >>> 0) / 4294967296 * Math.PI * 2
    out[i * 2] = parentPositions[p * 2] + Math.cos(angle) * jitter
    out[i * 2 + 1] = parentPositions[p * 2 + 1] + Math.sin(angle) * jitter
  }
  return out
}

/**
 * Lay out coarse levels first and return the finest-level `ForceLayout`, seeded
 * from the previous level and ready for the caller's normal tick loop.
 */
export function layoutMultilevel(spec: CompactLayoutSpec, options: MultilevelOptions = {}): ForceLayout {
  const levels = (options.coarsen ?? identityCoarsener)(spec)
  const ticksPerLevel = options.ticksPerLevel ?? 40
  const refineAlpha = options.refineAlpha ?? 0.3
  const fineTicks = options.fineTicks ?? 80
  let previous: Float32Array | undefined
  let sim: ForceLayout | null = null
  for (let li = 0; li < levels.length; li += 1) {
    const level = levels[li]
    const isFinest = li === levels.length - 1
    const levelSpec: CompactLayoutSpec = {
      ...level.spec,
      previous: previous ?? level.spec.previous,
      initialAlpha: li === 0 ? level.spec.initialAlpha : refineAlpha,
      maxTicks: isFinest && li > 0 ? fineTicks : level.spec.maxTicks,
    }
    sim = ForceLayout.fromCompact(levelSpec)
    if (isFinest) break
    sim.settle(ticksPerLevel)
    const positions = new Float32Array(sim.nodeCount * 2)
    sim.writePositionsTo(positions)
    const next = levels[li + 1]
    if (!next.parentOf) throw new Error('multilevel: finer level is missing parentOf')
    previous = prolongPositions(positions, next.parentOf, 12)
  }
  return sim ?? ForceLayout.fromCompact(spec)
}

/**
 * Entry point for building a layout. Large graphs without prior positions use
 * the multilevel path; small graphs and incremental updates (previous positions
 * present) keep the direct path so their behavior is unchanged.
 */
export function createLayout(spec: CompactLayoutSpec): ForceLayout {
  const hasPrevious = spec.previous ? spec.previous.some((v) => !Number.isNaN(v)) : false
  if (hasPrevious || spec.ids.length < MULTILEVEL_MIN_NODES) return ForceLayout.fromCompact(spec)
  return layoutMultilevel(spec, { coarsen: heavyEdgeCoarsener() })
}

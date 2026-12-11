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
import type { ParallelRepulsion } from './hashRepulsion.ts'
import { layoutElapsed, layoutNow, layoutStage, layoutTraceReset } from './layoutTrace.ts'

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

  // Keep insertion order in dense arrays and use the table only for lookup.
  // Both the order of springs and the order of weight additions affect the
  // floating-point results in the next level.
  const capacity = 2 ** Math.ceil(Math.log2(Math.max(1, m * 2)))
  const slots = new Int32Array(capacity)
  const keys = new Float64Array(m)
  const weights = new Float64Array(m)
  const mask = capacity - 1
  let mergedCount = 0
  for (let e = 0; e < m; e += 1) {
    const a = parentOf[fine.edgeSrc[e]]
    const b = parentOf[fine.edgeDst[e]]
    if (a === b) continue
    const key = Math.min(a, b) * coarseCount + Math.max(a, b)
    const bits = (key | 0) ^ Math.imul(Math.floor(key / 4294967296), 0x8da6b343)
    const hash = Math.imul(bits ^ (bits >>> 16), 0x85ebca6b)
    let slot = (hash ^ (hash >>> 13)) & mask
    let index = slots[slot] - 1
    while (index >= 0 && keys[index] !== key) {
      slot = (slot + 1) & mask
      index = slots[slot] - 1
    }
    if (index < 0) {
      index = mergedCount
      mergedCount += 1
      slots[slot] = mergedCount
      keys[index] = key
    }
    weights[index] += fine.edgeWeight[e]
  }
  const edgeSrc = new Int32Array(mergedCount)
  const edgeDst = new Int32Array(mergedCount)
  const edgeWeight = weights.slice(0, mergedCount)
  for (let k = 0; k < mergedCount; k += 1) {
    const key = keys[k]
    edgeSrc[k] = Math.floor(key / coarseCount)
    edgeDst[k] = key % coarseCount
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
  parallelRepulsion?: ParallelRepulsion
  /** Fixed ticks spent on every coarse level; ignored when `budgetMs` is set. */
  ticksPerLevel?: number
  /**
   * Wall-clock budget (ms) for settling *all* coarse levels before the finest
   * level is handed to the caller. The per-level tick count is then derived from
   * the measured cost of the previous level, so a slow machine automatically
   * spends fewer ticks instead of blocking the first frame for seconds.
   * Omitted: `ticksPerLevel` is used as before.
   */
  budgetMs?: number
  /** Floor / ceiling for the derived per-level tick count. */
  minTicksPerLevel?: number
  maxTicksPerLevel?: number
  /**
   * Collision projection on coarse levels (default on). Coarse levels are packed
   * by construction, so the projection spends most of their tick budget moving
   * nodes apart for a seed that the finest level recomputes anyway.
   */
  coarseCollisions?: boolean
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
 * Wall-clock budget for settling the coarse chain before the finest level is
 * built. This is the latency between "graph loaded" and "first frame painted", so
 * it is deliberately a time budget and not a tick count: 33k nodes used to spend
 * 5.4s here because every level ran a fixed 40 ticks.
 *
 * Measured at 33k nodes (M4 Pro, 214k edges) against the old fixed 8x40 chain
 * (5.4s of coarse settling):
 *   - 500ms -> build 0.50s, final layout ~18% denser
 *   - 600ms -> build 0.60s, ~14% denser
 *   - 800ms -> build 0.80s, ~5% denser (visually the same as before)
 * 600ms is the default: the first frame lands around 0.7s including warm-up.
 */
export const MULTILEVEL_BUDGET_MS = 600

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

/** Reference point for the logarithmic tick budget. */
const FINE_TICKS_REFERENCE_NODES = 3000
const FINE_TICKS_REFERENCE = 179
/** Calibrated to reach the 400-tick ceiling at about 500k nodes. */
const FINE_TICKS_LOG2_SLOPE = 30
const FINE_TICKS_MAX = 400

/**
 * Tick budget grows logarithmically with node count, with a larger slope below
 * 100k nodes and a 400-tick ceiling reached near 500k nodes.
 */
export function fineTicksFor(nodeCount: number): number {
  const nodes = Math.max(nodeCount, 1)
  const rawTicks =
    FINE_TICKS_REFERENCE +
    FINE_TICKS_LOG2_SLOPE * Math.log2(nodes / FINE_TICKS_REFERENCE_NODES)
  return Math.max(60, Math.min(FINE_TICKS_MAX, Math.ceil(rawTicks)))
}

/**
 * Warm-up ticks the canvas requests exist to spread a random seed before the
 * first paint. A multilevel build already hands over an arranged seed, so paying
 * a handful of full-size ticks (6 x ~30ms at 33k nodes) only delays the frame.
 */
export function presettleTicks(spec: {
  ids: readonly string[]
  previous?: Float32Array | null
  preTicks: number
}): number {
  const hasPrevious = spec.previous ? spec.previous.some((v) => !Number.isNaN(v)) : false
  if (!hasPrevious && spec.ids.length >= MULTILEVEL_MIN_NODES) return Math.min(spec.preTicks, 2)
  return spec.preTicks
}

/**
 * Lay out coarse levels first and return the finest-level `ForceLayout`, seeded
 * from the previous level and ready for the caller's normal tick loop.
 */
export function layoutMultilevel(spec: CompactLayoutSpec, options: MultilevelOptions = {}): ForceLayout {
  const coarsenAt = layoutNow()
  const levels = (options.coarsen ?? identityCoarsener)(spec)
  const budgetMs = options.budgetMs
  const ticksPerLevel = options.ticksPerLevel ?? 40
  const minTicks = options.minTicksPerLevel ?? 6
  const maxTicks = options.maxTicksPerLevel ?? 40
  const refineAlpha = options.refineAlpha ?? 0.3
  const fineTicks = options.fineTicks ?? 80
  const coarseLevels = levels.length - 1
  layoutStage(
    'coarsened',
    {
      nodes: spec.ids.length,
      edges: spec.edgeSrc.length,
      levels: levels.length,
      coarsest: levels[0]?.spec.ids.length ?? 0,
      budgetMs: budgetMs ?? 'none',
    },
    coarsenAt,
  )
  let previous: Float32Array | undefined
  let sim: ForceLayout | null = null
  // Time actually spent on coarse settling, and the marginal cost of a tick on
  // the last settled level (per node), so the next level can be sized from
  // measurement instead of a hard-coded 40.
  let spentMs = 0
  let referenceSpentMs = 0
  let msPerTick = 0
  let msPerTickNodes = 0
  for (let li = 0; li < levels.length; li += 1) {
    const level = levels[li]
    const isFinest = li === levels.length - 1
    const levelSpec: CompactLayoutSpec = {
      ...level.spec,
      previous: previous ?? level.spec.previous,
      initialAlpha: li === 0 ? level.spec.initialAlpha : refineAlpha,
      maxTicks: isFinest && (li > 0 || options.fineTicks !== undefined) ? fineTicks : level.spec.maxTicks,
    }
    const levelAt = layoutNow()
    sim = ForceLayout.fromCompact(levelSpec)
    sim.parallelRepulsion = options.parallelRepulsion
    if (!isFinest) sim.collisionsEnabled = options.coarseCollisions ?? true
    const built = layoutNow()
    if (isFinest) {
      layoutStage('refine start', {
        level: li,
        nodes: levelSpec.ids.length,
        alpha: levelSpec.initialAlpha ?? 0,
        tickBudget: levelSpec.maxTicks ?? 0,
        buildMs: +(built - levelAt).toFixed(1),
      })
      break
    }
    // Budget mode: divide what is left of the coarse budget over the levels that
    // still have to run, using the previous level's measured cost per tick.
    // Without a measurement yet (coarsest level), start at the ceiling: it is
    // the cheapest level, so a full run there is affordable.
    let ticks = ticksPerLevel
    if (budgetMs !== undefined) {
      const scaled = msPerTickNodes > 0 ? msPerTick * (sim.nodeCount / msPerTickNodes) : 0
      const remaining = Math.max(coarseLevels - li, 1)
      const slice = Math.max(budgetMs - referenceSpentMs, 8) / remaining
      ticks = scaled > 0 ? Math.round(Math.min(maxTicks, Math.max(minTicks, slice / scaled))) : maxTicks
    }
    const settleAt = layoutNow()
    sim.settle(ticks)
    const settleMs = layoutNow() - settleAt
    spentMs += settleMs + (built - levelAt)
    const referenceSettleMs = settleMs + sim.serialRepulsionOverheadMs
    referenceSpentMs += referenceSettleMs + (built - levelAt)
    if (ticks > 0) {
      msPerTick = referenceSettleMs / ticks
      msPerTickNodes = sim.nodeCount
    }
    const positions = new Float32Array(sim.nodeCount * 2)
    sim.writePositionsTo(positions)
    layoutStage(
      'level settled',
      {
        level: li,
        nodes: sim.nodeCount,
        ticks,
        alpha: +sim.alpha.toFixed(4),
        buildMs: +(built - levelAt).toFixed(1),
        settleMs: +settleMs.toFixed(0),
        msPerTick: +msPerTick.toFixed(2),
        spentMs: +spentMs.toFixed(0),
      },
      built,
    )
    const next = levels[li + 1]
    if (!next.parentOf) throw new Error('multilevel: finer level is missing parentOf')
    const prolongAt = layoutNow()
    previous = prolongPositions(positions, next.parentOf, 12)
    layoutStage('prolonged', { level: li, nodes: next.spec.ids.length }, prolongAt)
  }
  const result = sim ?? ForceLayout.fromCompact(spec)
  layoutStage('multilevel done', {
    nodes: result.nodeCount,
    elapsedMs: +layoutElapsed().toFixed(1),
    coarseMs: +spentMs.toFixed(0),
    backend: result.repulsionBackend,
  })
  return result
}

/**
 * Entry point for building a layout. Large graphs without prior positions use
 * the multilevel path; small graphs and incremental updates (previous positions
 * present) keep the direct path so their behavior is unchanged.
 */
export function createLayout(spec: CompactLayoutSpec, parallelRepulsion?: ParallelRepulsion): ForceLayout {
  layoutTraceReset()
  const builtAt = layoutNow()
  const fineTickBudget = spec.maxTicks ?? fineTicksFor(spec.ids.length)
  const layoutSpec: CompactLayoutSpec = { ...spec, maxTicks: fineTickBudget }
  const hasPrevious = layoutSpec.previous ? layoutSpec.previous.some((v) => !Number.isNaN(v)) : false
  const multilevel = !hasPrevious && layoutSpec.ids.length >= MULTILEVEL_MIN_NODES
  layoutStage('build start', {
    nodes: layoutSpec.ids.length,
    edges: layoutSpec.edgeSrc.length,
    mode: multilevel ? 'multilevel' : 'direct',
    previous: hasPrevious,
    initialAlpha: +(layoutSpec.initialAlpha ?? 1).toFixed(3),
    tickBudget: layoutSpec.maxTicks ?? 0,
  })
  const refineAlpha = 0.3
  const sim = multilevel
    ? layoutMultilevel(layoutSpec, {
        coarsen: heavyEdgeCoarsener(),
        budgetMs: MULTILEVEL_BUDGET_MS,
        refineAlpha,
        // The finest phase budget scales with the graph: a flat tick count either
        // freezes big layouts mid-flight or wastes seconds on small ones.
        fineTicks: layoutSpec.maxTicks,
        // Coarse levels only need a rough global arrangement; collision
        // projection at their density costs more than the repulsion query.
        coarseCollisions: false,
        parallelRepulsion,
      })
    : ForceLayout.fromCompact(layoutSpec)
  sim.parallelRepulsion = parallelRepulsion
  layoutStage(
    'layout built',
    { nodes: sim.nodeCount, backend: sim.repulsionBackend, alpha: +sim.alpha.toFixed(4) },
    builtAt,
  )
  return sim
}

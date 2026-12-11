/**
 * Repulsion backend A/B: Barnes-Hut quadtree vs multi-level uniform grid.
 *
 * Both backends run the same force law and the same theta acceptance test, so
 * the comparison covers three things per graph size:
 *   1. tick cost and the repulsion phase inside it,
 *   2. how far the two force fields deviate on identical positions,
 *   3. whether the laid-out graph ends up equally readable (overlap, edges).
 *
 * Run: `node --expose-gc bench/spatialHash.bench.ts [nodes]`.
 */
import { ForceLayout, type LayoutEdgeInput, type LayoutNodeInput } from '../src/utils/forceLayout.ts'
import { HEIGHT, WIDTH, makeGraph, selectSizes } from './graph.ts'
import { printTable, type Column } from './table.ts'

type Backend = 'quadtree' | 'hash'
const BACKENDS: Backend[] = ['quadtree', 'hash']

const proto = ForceLayout.prototype as unknown as Record<string, (...a: unknown[]) => unknown>
const phases = { build: 0, repulse: 0 }

const wrap = (name: string, phase: 'build' | 'repulse'): void => {
  const orig = proto[name]
  proto[name] = function (this: unknown, ...args: unknown[]) {
    const t = performance.now()
    const r = orig.apply(this, args)
    phases[phase] += performance.now() - t
    return r
  }
}
wrap('buildQuadtree', 'build')
wrap('applyQuadtreeRepulsion', 'repulse')
wrap('buildGridPyramid', 'build')
wrap('applyHashRepulsion', 'repulse')

interface Profile {
  tickMs: number
  buildMs: number
  repulseMs: number
}

function medianOf(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b)
  return sorted[Math.floor(sorted.length / 2)]
}

/**
 * Median of three short batches: a single 30-tick window at 30k nodes is long
 * enough for one GC pause to land inside it and double the reading.
 */
function profile(n: number, m: number, backend: Backend, warmup = 8, perBatch = 20): Profile {
  const { nodes, edges } = makeGraph(n, m)
  const sim = new ForceLayout(nodes, edges, WIDTH, HEIGHT)
  sim.repulsionBackend = backend
  sim.adaptiveRepulsion = null
  for (let i = 0; i < warmup; i += 1) sim.tick()

  const ticks: number[] = []
  const builds: number[] = []
  const applies: number[] = []
  for (let batch = 0; batch < 3; batch += 1) {
    if (typeof globalThis.gc === 'function') globalThis.gc!()
    phases.build = 0
    phases.repulse = 0
    const t0 = performance.now()
    for (let i = 0; i < perBatch; i += 1) sim.tick()
    const ms = performance.now() - t0
    ticks.push(ms / perBatch)
    builds.push(phases.build / perBatch)
    applies.push(phases.repulse / perBatch)
  }
  return { tickMs: medianOf(ticks), buildMs: medianOf(builds), repulseMs: medianOf(applies) }
}

/**
 * Repulsion-only force sample in the units the tick applies to velocity.
 * `apply*Repulsion` only writes velocities, so the same positions can be sampled
 * with both backends back to back.
 */
function sampleForces(sim: ForceLayout): { fx: Float64Array; fy: Float64Array } {
  const inner = sim as unknown as {
    buildQuadtree(): number
    applyQuadtreeRepulsion(r: number, rep: number, a: number, rx: number, ry: number): void
    buildGridPyramid(): void
    applyHashRepulsion(rep: number, a: number, rx: number, ry: number): void
    ellipseRatio(): number
  }
  const n = sim.nodeCount
  const ideal = Math.max(46, Math.sqrt((WIDTH * HEIGHT) / n) * 0.85)
  const repulsion = ideal * ideal * 5.2
  const ex = inner.ellipseRatio()
  const rxBoost = Math.pow(ex, 0.45)
  const ryBoost = 1 / Math.pow(ex, 0.25)

  sim.vxs.fill(0)
  sim.vys.fill(0)
  sim.adaptiveRepulsion = null
  if (sim.repulsionBackend === 'quadtree') {
    const root = inner.buildQuadtree()
    inner.applyQuadtreeRepulsion(root, repulsion, 1, rxBoost, ryBoost)
  } else {
    inner.buildGridPyramid()
    inner.applyHashRepulsion(repulsion, 1, rxBoost, ryBoost)
  }
  return { fx: sim.vxs.slice(), fy: sim.vys.slice() }
}

function forceDeviation(
  reference: { fx: Float64Array; fy: Float64Array },
  sample: { fx: Float64Array; fy: Float64Array },
): { magnitude: number; angle: number } {
  let sumRef = 0
  let sumErr = 0
  let sumAngle = 0
  let counted = 0
  for (let i = 0; i < reference.fx.length; i += 1) {
    const ax = reference.fx[i]
    const ay = reference.fy[i]
    const bx = sample.fx[i]
    const by = sample.fy[i]
    const la = Math.hypot(ax, ay)
    const lb = Math.hypot(bx, by)
    if (la < 1e-9) continue
    sumRef += la
    sumErr += Math.abs(lb - la)
    const dot = (ax * bx + ay * by) / Math.max(la * lb, 1e-12)
    sumAngle += Math.acos(Math.max(-1, Math.min(1, dot)))
    counted += 1
  }
  return {
    magnitude: sumRef > 0 ? (sumErr / sumRef) * 100 : 0,
    angle: counted > 0 ? (sumAngle / counted) * (180 / Math.PI) : 0,
  }
}

/** Node pairs closer than their radii plus the 18px collision gap, as a ratio. */
function overlapRatio(sim: ForceLayout): number {
  const nodes = sim.nodes
  const cell = 64
  const buckets = new Map<string, number[]>()
  for (let i = 0; i < nodes.length; i += 1) {
    const key = `${Math.floor(nodes[i].x / cell)}:${Math.floor(nodes[i].y / cell)}`
    const bucket = buckets.get(key)
    if (bucket) bucket.push(i)
    else buckets.set(key, [i])
  }
  let close = 0
  let pairs = 0
  for (let i = 0; i < nodes.length; i += 1) {
    const a = nodes[i]
    const gx = Math.floor(a.x / cell)
    const gy = Math.floor(a.y / cell)
    for (let ox = -1; ox <= 1; ox += 1) {
      for (let oy = -1; oy <= 1; oy += 1) {
        for (const j of buckets.get(`${gx + ox}:${gy + oy}`) ?? []) {
          if (j <= i) continue
          const b = nodes[j]
          if (Math.hypot(b.x - a.x, b.y - a.y) < a.radius + b.radius + 18) close += 1
          pairs += 1
        }
      }
    }
  }
  return pairs === 0 ? 0 : (close / pairs) * 100
}

function medianEdge(nodes: LayoutNodeInput[], edges: LayoutEdgeInput[], sim: ForceLayout): number {
  const at = new Map(sim.nodes.map((node) => [node.id, node]))
  const lengths: number[] = []
  for (const edge of edges) {
    const s = at.get(edge.source)
    const t = at.get(edge.target)
    if (s && t) lengths.push(Math.hypot(t.x - s.x, t.y - s.y))
  }
  lengths.sort((a, b) => a - b)
  return lengths[Math.floor(lengths.length / 2)] ?? 0
}

interface CostRow {
  size: string
  quadTick: number
  hashTick: number
  speedup: number
  quadBuild: number
  quadApply: number
  hashBuild: number
  hashApply: number
  repSpeedup: number
}

interface QualityRow {
  size: string
  magErr: number
  angleErr: number
  quadTicks: number
  hashTicks: number
  quadOverlap: number
  hashOverlap: number
  quadEdge: number
  hashEdge: number
}

const cost: CostRow[] = []
const quality: QualityRow[] = []

for (const [n, m] of selectSizes(process.argv)) {
  const q = profile(n, m, 'quadtree')
  const h = profile(n, m, 'hash')

  // Same graph, same seed: run to a realistic mid-layout, then compare the two
  // force fields on identical positions.
  const { nodes, edges } = makeGraph(n, m)
  const probe = new ForceLayout(nodes, edges, WIDTH, HEIGHT)
  for (let i = 0; i < 25; i += 1) probe.tick()
  probe.repulsionBackend = 'quadtree'
  const ref = sampleForces(probe)
  probe.repulsionBackend = 'hash'
  const dev = forceDeviation(ref, sampleForces(probe))

  // Settle both from the same seed and compare what the user actually sees.
  const settled: Record<Backend, { ticks: number; ms: number; sim: ForceLayout }> = {} as never
  for (const backend of BACKENDS) {
    const graph = makeGraph(n, m)
    const sim = new ForceLayout(graph.nodes, graph.edges, WIDTH, HEIGHT)
    sim.repulsionBackend = backend
    const t0 = performance.now()
    let ticks = 0
    while (sim.alpha > 0 && ticks < 2000) {
      sim.tick()
      ticks += 1
    }
    settled[backend] = { ticks, ms: performance.now() - t0, sim }
  }

  cost.push({
    size: `${n} / ${m}`,
    quadTick: q.tickMs,
    hashTick: h.tickMs,
    speedup: q.tickMs / h.tickMs,
    quadBuild: q.buildMs,
    quadApply: q.repulseMs,
    hashBuild: h.buildMs,
    hashApply: h.repulseMs,
    repSpeedup: (q.buildMs + q.repulseMs) / (h.buildMs + h.repulseMs),
  })
  quality.push({
    size: `${n} / ${m}`,
    magErr: dev.magnitude,
    angleErr: dev.angle,
    quadTicks: settled.quadtree.ticks,
    hashTicks: settled.hash.ticks,
    quadOverlap: overlapRatio(settled.quadtree.sim),
    hashOverlap: overlapRatio(settled.hash.sim),
    quadEdge: medianEdge(nodes, edges, settled.quadtree.sim),
    hashEdge: medianEdge(nodes, edges, settled.hash.sim),
  })
}

console.log('\nrepulsion backend: tick cost\n')
const costColumns: Column<CostRow>[] = [
  { header: 'nodes / edges', left: true, value: (r) => r.size },
  { header: 'tree tick', value: (r) => r.quadTick.toFixed(2) },
  { header: 'grid tick', value: (r) => r.hashTick.toFixed(2) },
  { header: 'speedup', value: (r) => `${r.speedup.toFixed(2)}x` },
  { header: 'tree build', value: (r) => r.quadBuild.toFixed(2) },
  { header: 'tree apply', value: (r) => r.quadApply.toFixed(2) },
  { header: 'grid build', value: (r) => r.hashBuild.toFixed(2) },
  { header: 'grid apply', value: (r) => r.hashApply.toFixed(2) },  { header: 'rep speedup', value: (r) => `${r.repSpeedup.toFixed(2)}x` },
]
printTable(costColumns, cost)

console.log('\nrepulsion backend: fidelity and layout quality\n')
const qualityColumns: Column<QualityRow>[] = [
  { header: 'nodes / edges', left: true, value: (r) => r.size },
  { header: 'force err', value: (r) => `${r.magErr.toFixed(1)}%` },
  { header: 'angle err', value: (r) => `${r.angleErr.toFixed(1)}deg` },
  { header: 'tree ticks', value: (r) => String(r.quadTicks) },
  { header: 'grid ticks', value: (r) => String(r.hashTicks) },
  { header: 'tree overlap', value: (r) => `${r.quadOverlap.toFixed(1)}%` },
  { header: 'grid overlap', value: (r) => `${r.hashOverlap.toFixed(1)}%` },
  { header: 'tree med edge', value: (r) => r.quadEdge.toFixed(0) },
  { header: 'grid med edge', value: (r) => r.hashEdge.toFixed(0) },
]
printTable(qualityColumns, quality)

/**
 * Force-layout benchmark.
 *
 * Runs the real layout source against synthetic graphs shaped like the
 * knowledge graph API output (degree-skewed edges), so per-tick cost and
 * layout quality can be compared across changes. Run with `npm run bench`;
 * pass `--expose-gc` through `node` to also report allocation churn.
 */
import { ForceLayout, nodeRadius, type LayoutEdgeInput, type LayoutNodeInput } from '../src/utils/forceLayout.ts'

// Six edges per node at every size, so per-tick cost can be compared across
// rows without the edge density changing underneath the measurement.
const SIZES: Array<[number, number]> = [
  [1000, 6000],
  [3000, 18000],
  [10000, 60000],
  [30000, 180000],
]
const WIDTH = 1400
const HEIGHT = 860
const CAN_GC = typeof globalThis.gc === 'function'

function rng(seed: number): () => number {
  let s = seed >>> 0
  return () => {
    s = (Math.imul(s, 1664525) + 1013904223) >>> 0
    return s / 4294967296
  }
}

function makeGraph(n: number, m: number): { nodes: LayoutNodeInput[]; edges: LayoutEdgeInput[] } {
  const rand = rng(42)
  const degree = new Array<number>(n).fill(0)
  const pairs: Array<[number, number]> = []
  // Self-pairs are rejected, so retry instead of dropping them: a row then
  // holds exactly the edge count it reports.
  let guard = m * 4
  while (pairs.length < m && guard > 0) {
    guard -= 1
    const a = Math.min(n - 1, Math.floor(n * rand() * rand()))
    const b = Math.min(n - 1, Math.floor(n * rand()))
    if (a === b) continue
    pairs.push([a, b])
    degree[a] += 1
    degree[b] += 1
  }
  return {
    nodes: degree.map((d, i) => ({ id: `n${i}`, radius: nodeRadius(d), degree: d })),
    edges: pairs.map(([a, b]) => ({ source: `n${a}`, target: `n${b}`, weight: 1 })),
  }
}

/** Node pairs closer than their radii plus the collision gap, as a ratio. */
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
          const d = Math.hypot(b.x - a.x, b.y - a.y)
          pairs += 1
          if (d < a.radius + b.radius + 18) close += 1
        }
      }
    }
  }
  return pairs === 0 ? 0 : (close / pairs) * 100
}

function edgeStats(
  nodes: LayoutNodeInput[],
  edges: LayoutEdgeInput[],
  sim: ForceLayout,
): { min: number; median: number } {
  const positions = new Map(sim.nodes.map((node) => [node.id, node]))
  const lengths: number[] = []
  for (const edge of edges) {
    const s = positions.get(edge.source)
    const t = positions.get(edge.target)
    if (!s || !t) continue
    lengths.push(Math.hypot(t.x - s.x, t.y - s.y))
  }
  lengths.sort((a, b) => a - b)
  return {
    min: lengths[0] ?? 0,
    median: lengths[Math.floor(lengths.length / 2)] ?? 0,
  }
}

function heapMB(): number {
  return process.memoryUsage().heapUsed / (1024 * 1024)
}

interface Row {
  size: string
  tickMs: number
  settleMs: number
  ticks: number
  overlap: number
  minEdge: number
  medianEdge: number
  churnMB: number | null
}

function measure(n: number, m: number): Row {
  const { nodes, edges } = makeGraph(n, m)
  const sim = new ForceLayout(nodes, edges, WIDTH, HEIGHT)

  // Warm up so JIT and typed-array buffers are in steady state before timing.
  for (let i = 0; i < 6; i += 1) sim.tick()

  const timed = 30
  const tickStart = performance.now()
  for (let i = 0; i < timed; i += 1) sim.tick()
  const tickMs = (performance.now() - tickStart) / timed

  // Heap churn is sampled over several windows and the median is reported:
  // a single window can land on the ramp before a minor GC and overstate the
  // allocation rate by an order of magnitude. Each window spans more than one
  // scavenge cycle, so a GC boundary cannot dominate the reading.
  const canGc = CAN_GC
  let churn: number | null = null
  if (canGc) {
    const window = 60
    const samples: number[] = []
    for (let k = 0; k < 3; k += 1) {
      globalThis.gc!()
      const heapBefore = heapMB()
      for (let i = 0; i < window; i += 1) sim.tick()
      samples.push((heapMB() - heapBefore) / window)
    }
    samples.sort((a, b) => a - b)
    churn = samples[Math.floor(samples.length / 2)]
  }

  sim.alpha = 1
  const settleStart = performance.now()
  let ticks = 0
  while (sim.alpha > 0 && ticks < 2000) {
    sim.tick()
    ticks += 1
  }
  const settleMs = performance.now() - settleStart

  const stats = edgeStats(nodes, edges, sim)
  return {
    size: `${n} / ${edges.length}`,
    tickMs,
    settleMs,
    ticks,
    overlap: overlapRatio(sim),
    minEdge: stats.min,
    medianEdge: stats.median,
    churnMB: churn,
  }
}

const only = Number(process.argv[2] ?? NaN)
const sizes = Number.isFinite(only) ? SIZES.filter(([n]) => n === only) : SIZES
if (sizes.length === 0) {
  console.error(`no bench size matches ${only}; available: ${SIZES.map(([n]) => n).join(', ')}`)
  process.exit(1)
}

const rows: Row[] = []
for (const [n, m] of sizes) rows.push(measure(n, m))

interface Column {
  header: string
  left?: boolean
  value: (row: Row) => string
}

const columns: Column[] = [
  { header: 'nodes / edges', left: true, value: (r) => r.size },
  { header: 'tick ms', value: (r) => r.tickMs.toFixed(2) },
  { header: 'settle ms', value: (r) => r.settleMs.toFixed(0) },
  { header: 'ticks', value: (r) => String(r.ticks) },
  { header: 'overlap %', value: (r) => r.overlap.toFixed(1) },
  { header: 'min edge', value: (r) => r.minEdge.toFixed(1) },
  { header: 'median edge', value: (r) => r.medianEdge.toFixed(1) },
  { header: 'heap / tick', value: (r) => (r.churnMB === null ? '-' : `${r.churnMB.toFixed(3)} MB`) },
]

// Column widths follow the widest cell, so the table stays aligned for every
// node count and for the optional MB suffix on the last column.
const cells = rows.map((row) => columns.map((column) => column.value(row)))
const widths = columns.map((column, c) =>
  Math.max(column.header.length, ...cells.map((row) => row[c].length)),
)
const format = (values: string[]): string =>
  values
    .map((value, c) => (columns[c].left ? value.padEnd(widths[c]) : value.padStart(widths[c])))
    .join('  ')

console.log(format(columns.map((column) => column.header)))
console.log(widths.map((width) => '-'.repeat(width)).join('  '))
for (const row of cells) console.log(format(row))
if (!CAN_GC) console.log('\nheap / tick needs --expose-gc; skipped in this run.')

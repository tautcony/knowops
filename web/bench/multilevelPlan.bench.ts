/**
 * Multilevel plan bench: how much coarse work is worth paying for before the
 * first frame.
 *
 * The 33k-node trace spends ~5.4s settling 8 coarse levels at 40 ticks each,
 * and every level only shrinks the graph by ~17%, so the finest few levels give
 * a seed for a small slice of the graph at full price. This bench builds the
 * same graph and compares level-count / tick-budget plans on:
 *   - buildMs: time before the first frame can be posted
 *   - seed drift: how far the fine phase has to move nodes (bad seed = big move)
 *   - quality after the app's fine phase: median edge length, overlap %
 *
 * Usage: node bench/multilevelPlan.bench.ts [nodes] [edges]
 */
import { ForceLayout, type CompactLayoutSpec } from '../src/utils/forceLayout.ts'
import { createLayout, fineTicksFor, heavyEdgeCoarsener, layoutMultilevel, type LayoutLevel } from '../src/utils/multilevel.ts'
import { HEIGHT, WIDTH, makeGraph, warmTicksFor } from './graph.ts'

const N = Number(process.argv[2] ?? 33462)
const M = Number(process.argv[3] ?? 214353)
const FINE_TICKS = fineTicksFor(N)

function toSpec(nodes: ReturnType<typeof makeGraph>['nodes'], edges: ReturnType<typeof makeGraph>['edges']): CompactLayoutSpec {
  const index = new Map<string, number>()
  nodes.forEach((node, i) => index.set(node.id, i))
  const radius = new Float32Array(nodes.length)
  const degree = new Int32Array(nodes.length)
  nodes.forEach((node, i) => {
    radius[i] = node.radius
    degree[i] = node.degree
  })
  const edgeSrc = new Int32Array(edges.length)
  const edgeDst = new Int32Array(edges.length)
  const edgeWeight = new Float64Array(edges.length)
  edges.forEach((edge, e) => {
    edgeSrc[e] = index.get(edge.source)!
    edgeDst[e] = index.get(edge.target)!
    edgeWeight[e] = edge.weight
  })
  return { ids: nodes.map((n) => n.id), radius, degree, edgeSrc, edgeDst, edgeWeight, width: WIDTH, height: HEIGHT }
}

const { nodes, edges } = makeGraph(N, M)
const spec = toSpec(nodes, edges)
const ideal = Math.max(46, Math.sqrt((WIDTH * HEIGHT) / N) * 0.85)

function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b)
  return sorted[Math.floor(sorted.length / 2)]
}

/** Trim a coarse-first chain to `keep` coarse levels plus the finest level. */
function trimLevels(levels: LayoutLevel[], keep: number): LayoutLevel[] {
  if (keep >= levels.length - 1) return levels
  const finest = levels[levels.length - 1]
  return [...levels.slice(0, keep), finest]
}

interface Result {
  label: string
  levels: number
  buildMs: number
  firstFrameMs: number
  drift: number
  medianEdge: number
  overlap: number
  spread: number
  alpha: number
}

function evaluate(label: string, sim: ForceLayout, buildMs: number, levelCount: number): Result {
  const xs = sim.xs
  const ys = sim.ys
  const seedX = new Float32Array(N)
  const seedY = new Float32Array(N)
  for (let i = 0; i < N; i += 1) {
    seedX[i] = xs[i]
    seedY[i] = ys[i]
  }
  const tickMs = 27
  const firstFrameMs = buildMs + warmTicksFor(N) * tickMs
  sim.settle(FINE_TICKS)

  let drift = 0
  for (let i = 0; i < N; i += 1) drift += Math.hypot(xs[i] - seedX[i], ys[i] - seedY[i])
  drift /= N

  const edgeLengths: number[] = []
  for (let e = 0; e < spec.edgeSrc.length; e += 100) {
    const a = spec.edgeSrc[e]
    const b = spec.edgeDst[e]
    edgeLengths.push(Math.hypot(xs[a] - xs[b], ys[a] - ys[b]))
  }

  // Overlap sampled: 1500 query nodes against the full set.
  let minX = Infinity
  let minY = Infinity
  let maxX = -Infinity
  let maxY = -Infinity
  for (let i = 0; i < N; i += 1) {
    if (xs[i] < minX) minX = xs[i]
    if (xs[i] > maxX) maxX = xs[i]
    if (ys[i] < minY) minY = ys[i]
    if (ys[i] > maxY) maxY = ys[i]
  }
  const cell = ideal
  const buckets = new Map<number, number[]>()
  const key = (x: number, y: number) => (Math.floor((x - minX) / cell) << 12) | Math.floor((y - minY) / cell)
  for (let i = 0; i < N; i += 1) {
    const k = key(xs[i], ys[i])
    const list = buckets.get(k)
    if (list) list.push(i)
    else buckets.set(k, [i])
  }
  let sampled = 0
  let overlapping = 0
  for (let i = 0; i < N; i += Math.max(1, Math.floor(N / 1500))) {
    const gx = Math.floor((xs[i] - minX) / cell)
    const gy = Math.floor((ys[i] - minY) / cell)
    let hits = 0
    for (let dy = -1; dy <= 1; dy += 1) {
      for (let dx = -1; dx <= 1; dx += 1) {
        const list = buckets.get(((gx + dx) << 12) | (gy + dy))
        if (!list) continue
        for (const j of list) {
          if (j === i) continue
          const r = spec.radius[i] + spec.radius[j]
          if (Math.hypot(xs[i] - xs[j], ys[i] - ys[j]) < r * 0.9) hits += 1
        }
      }
    }
    sampled += 1
    if (hits > 0) overlapping += 1
  }

  return {
    label,
    levels: levelCount,
    buildMs,
    firstFrameMs,
    drift,
    medianEdge: median(edgeLengths),
    overlap: (overlapping / sampled) * 100,
    spread: (maxX - minX) * (maxY - minY) / N,
    alpha: sim.alpha,
  }
}

interface Plan {
  label: string
  keep: number
  ticks?: number
  budget?: number
  refineAlpha?: number
  coarseCollisions?: boolean
}

const plans: Plan[] = [
  { label: 'current 8x40', keep: 99, ticks: 40 },
  { label: '4 lvls x16', keep: 4, ticks: 16 },
  { label: 'all lvls x8', keep: 99, ticks: 8 },
  { label: 'budget 300', keep: 99, budget: 300 },
  { label: 'budget 500', keep: 99, budget: 500 },
  { label: 'budget 800', keep: 99, budget: 800 },
  { label: 'budget 500 a=.45', keep: 99, budget: 500, refineAlpha: 0.45 },
  { label: 'b300 nocoll', keep: 99, budget: 300, coarseCollisions: false },
  { label: 'b500 nocoll', keep: 99, budget: 500, coarseCollisions: false },
  { label: 'b800 nocoll', keep: 99, budget: 800, coarseCollisions: false },
  { label: 'b500 nocoll a=.45', keep: 99, budget: 500, coarseCollisions: false, refineAlpha: 0.45 },
  { label: 'b600 nocoll', keep: 99, budget: 600, coarseCollisions: false },
  { label: 'b600 nocoll (2)', keep: 99, budget: 600, coarseCollisions: false },
]

const coarsener = heavyEdgeCoarsener()
const levelsFull = coarsener(spec)
const rows: Result[] = []
for (const plan of plans) {
  const levels = trimLevels(levelsFull, plan.keep)
  const t0 = performance.now()
  const sim = layoutMultilevel(spec, {
    coarsen: () => levels,
    ticksPerLevel: plan.ticks,
    budgetMs: plan.budget,
    refineAlpha: plan.refineAlpha,
    fineTicks: FINE_TICKS,
    coarseCollisions: plan.coarseCollisions,
  })
  const buildMs = performance.now() - t0
  rows.push(evaluate(plan.label, sim, buildMs, levels.length))
}

// Reference: direct layout on the same graph, no coarse seed.
const t0 = performance.now()
const direct = ForceLayout.fromCompact(spec)
const directMs = performance.now() - t0
rows.push(evaluate('direct (no coarsen)', direct, directMs, 1))

const header = 'plan'.padEnd(20) + 'lvls'.padStart(5) + 'build ms'.padStart(10) + '1st frame'.padStart(11) + 'drift'.padStart(9) + 'edge'.padStart(8) + 'overlap'.padStart(9) + 'area/n'.padStart(9) + 'alpha'.padStart(7)
console.log(`graph ${N} nodes / ${M} edges, ideal spacing ${ideal.toFixed(1)}px`)
console.log(header)
for (const r of rows) {
  console.log(
    r.label.padEnd(20) +
      String(r.levels).padStart(5) +
      r.buildMs.toFixed(0).padStart(10) +
      r.firstFrameMs.toFixed(0).padStart(11) +
      r.drift.toFixed(0).padStart(9) +
      r.medianEdge.toFixed(0).padStart(8) +
      `${r.overlap.toFixed(1)}%`.padStart(9) +
      r.spread.toFixed(0).padStart(9) +
      r.alpha.toFixed(3).padStart(7),
  )
}

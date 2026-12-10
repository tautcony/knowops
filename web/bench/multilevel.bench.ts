/**
 * Multilevel vs direct layout: total settle time and layout quality.
 * Run: `node --expose-gc bench/multilevel.bench.ts [n]`.
 */
import { ForceLayout, type CompactLayoutSpec } from '../src/utils/forceLayout.ts'
import { heavyEdgeCoarsener, layoutMultilevel } from '../src/utils/multilevel.ts'
import { HEIGHT, WIDTH, makeGraph, selectSizes } from './graph.ts'

function toSpec(n: number, m: number): { spec: CompactLayoutSpec; edgeLen: (s: ForceLayout) => [number, number]; overlap: (s: ForceLayout) => number } {
  const { nodes, edges } = makeGraph(n, m)
  const index = new Map(nodes.map((node, i) => [node.id, i]))
  const spec: CompactLayoutSpec = {
    ids: nodes.map((x) => x.id),
    radius: Float32Array.from(nodes, (x) => x.radius),
    degree: Int32Array.from(nodes, (x) => x.degree ?? 0),
    edgeSrc: Int32Array.from(edges, (e) => index.get(e.source)!),
    edgeDst: Int32Array.from(edges, (e) => index.get(e.target)!),
    edgeWeight: Float64Array.from(edges, (e) => e.weight),
    width: WIDTH,
    height: HEIGHT,
  }
  const edgeLen = (s: ForceLayout): [number, number] => {
    const l: number[] = []
    for (let e = 0; e < spec.edgeSrc.length; e += 1) {
      const a = spec.edgeSrc[e]
      const b = spec.edgeDst[e]
      l.push(Math.hypot(s.xs[a] - s.xs[b], s.ys[a] - s.ys[b]))
    }
    l.sort((p, q) => p - q)
    return [l[0], l[l.length >> 1]]
  }
  const overlap = (s: ForceLayout): number => {
    const cell = 64
    const grid = new Map<number, number[]>()
    const key = (gx: number, gy: number): number => gx * 100003 + gy
    for (let i = 0; i < n; i += 1) {
      const k = key(Math.floor(s.xs[i] / cell), Math.floor(s.ys[i] / cell))
      const b = grid.get(k)
      if (b) b.push(i)
      else grid.set(k, [i])
    }
    let close = 0
    let pairs = 0
    for (let i = 0; i < n; i += 1) {
      const gx = Math.floor(s.xs[i] / cell)
      const gy = Math.floor(s.ys[i] / cell)
      for (let ox = -1; ox <= 1; ox += 1)
        for (let oy = -1; oy <= 1; oy += 1)
          for (const j of grid.get(key(gx + ox, gy + oy)) ?? []) {
            if (j <= i) continue
            pairs += 1
            if (Math.hypot(s.xs[i] - s.xs[j], s.ys[i] - s.ys[j]) < spec.radius[i] + spec.radius[j] + 18) close += 1
          }
    }
    return pairs ? (close / pairs) * 100 : 0
  }
  return { spec, edgeLen, overlap }
}

function run(sim: ForceLayout, cap = 2000): number {
  let ticks = 0
  while (sim.alpha > 0 && ticks < cap) {
    sim.tick()
    ticks += 1
  }
  return ticks
}

console.log('nodes/edges     mode        total ms  fine ticks  overlap%  min edge  median edge  levels')
for (const [n, m] of selectSizes(process.argv)) {
  const { spec, edgeLen, overlap } = toSpec(n, m)
  for (const mode of ['direct', 'multilevel'] as const) {
    const t0 = performance.now()
    let sim: ForceLayout
    let levels = 1
    if (mode === 'direct') {
      sim = ForceLayout.fromCompact({ ...spec })
    } else {
      const coarsen = heavyEdgeCoarsener()
      levels = coarsen({ ...spec }).length
      sim = layoutMultilevel(
        { ...spec },
        {
          coarsen,
          refineAlpha: process.env.ML_ALPHA ? Number(process.env.ML_ALPHA) : undefined,
          ticksPerLevel: process.env.ML_TICKS ? Number(process.env.ML_TICKS) : undefined,
          fineTicks: process.env.ML_FINE ? Number(process.env.ML_FINE) : undefined,
        },
      )
    }
    const ticks = run(sim)
    const ms = performance.now() - t0
    const [minE, medE] = edgeLen(sim)
    console.log(
      `${`${n}/${m}`.padEnd(15)} ${mode.padEnd(11)} ${ms.toFixed(0).padStart(8)} ${String(ticks).padStart(11)} ${overlap(sim).toFixed(1).padStart(9)} ${minE.toFixed(1).padStart(9)} ${medE.toFixed(1).padStart(12)} ${String(levels).padStart(7)}`,
    )
  }
}

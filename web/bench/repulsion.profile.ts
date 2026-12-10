/**
 * Repulsion profile: per-phase tick breakdown (quadtree build, Barnes-Hut
 * traversal, collisions, rest) across graph sizes and simulation stages.
 *
 * Wraps private ForceLayout methods with timers, so numbers include a small
 * (~100ns) wrapper cost per call. Run: `node bench/repulsion.profile.ts [n]`.
 */
import { ForceLayout } from '../src/utils/forceLayout.ts'
import { HEIGHT, WIDTH, makeGraph, selectSizes } from './graph.ts'

type Phase = 'build' | 'repulse' | 'collide'
const proto = ForceLayout.prototype as unknown as Record<string, (...a: unknown[]) => unknown>
const acc: Record<Phase, number> = { build: 0, repulse: 0, collide: 0 }
const wrap = (name: string, phase: Phase): void => {
  const orig = proto[name]
  proto[name] = function (this: unknown, ...args: unknown[]) {
    const t = performance.now()
    const r = orig.apply(this, args)
    acc[phase] += performance.now() - t
    return r
  }
}
wrap('buildQuadtree', 'build')
wrap('applyQuadtreeRepulsion', 'repulse')
wrap('applyCollisions', 'collide')

interface Stage {
  name: string
  ticks: number
}
// Cumulative tick counts; each stage is measured over `ticks` ticks.
const STAGES: Stage[] = [
  { name: 'early', ticks: 20 },
  { name: 'mid', ticks: 20 },
  { name: 'late', ticks: 20 },
]

console.log('nodes/edges      stage  alpha  tick ms | build  repulse  collide  other | repulse% | rep ns/node')
for (const [n, m] of selectSizes(process.argv)) {
  const { nodes, edges } = makeGraph(n, m)
  const sim = new ForceLayout(nodes, edges, WIDTH, HEIGHT)
  for (let i = 0; i < 6; i += 1) sim.tick() // JIT warm-up
  let skipTo = 0
  for (const stage of STAGES) {
    // Advance the sim to a deeper stage without timing, then measure.
    for (let i = 0; i < skipTo; i += 1) sim.tick()
    acc.build = acc.repulse = acc.collide = 0
    const alpha = sim.alpha
    const t0 = performance.now()
    for (let i = 0; i < stage.ticks; i += 1) sim.tick()
    const total = (performance.now() - t0) / stage.ticks
    const b = acc.build / stage.ticks
    const r = acc.repulse / stage.ticks
    const c = acc.collide / stage.ticks
    const other = total - b - r - c
    console.log(
      `${`${n}/${m}`.padEnd(16)} ${stage.name.padEnd(6)} ${alpha.toFixed(2).padStart(5)} ${total.toFixed(2).padStart(8)} | ` +
        `${b.toFixed(2).padStart(5)} ${r.toFixed(2).padStart(8)} ${c.toFixed(2).padStart(8)} ${other.toFixed(2).padStart(6)} | ` +
        `${((r / total) * 100).toFixed(0).padStart(7)}% | ${((r * 1e6) / n).toFixed(0).padStart(6)}`,
    )
    skipTo = 60
  }
}

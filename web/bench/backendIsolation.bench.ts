/**
 * Proves backend isolation: with `repulsionBackend = 'hash'` no quadtree code
 * runs anywhere — not in the full tick, not in the wake (drag) tick, not
 * through the adaptive cache.
 *
 * The quadtree entry points are swapped for throwing traps, so any residual
 * call fails loudly instead of silently costing frames. A negative control then
 * runs the same harness on the tree backend to show the traps really do fire.
 *
 * Run: `node bench/backendIsolation.bench.ts [nodes]`.
 */
import { ForceLayout } from '../src/utils/forceLayout.ts'
import { HEIGHT, WIDTH, makeGraph } from './graph.ts'
import { printTable, type Column } from './table.ts'

type Backend = 'quadtree' | 'hash'

const N = Number(process.argv[2] ?? 20000)
const M = Math.round(N * 6)

const proto = ForceLayout.prototype as unknown as Record<string, unknown>
const calls = { quadBuild: 0, quadApply: 0, gridBuild: 0, gridApply: 0 }
const orig = {
  quadBuild: proto.buildQuadtree as (...a: unknown[]) => unknown,
  quadApply: proto.applyQuadtreeRepulsion as (...a: unknown[]) => unknown,
  gridBuild: proto.buildGridPyramid as (...a: unknown[]) => unknown,
  gridApply: proto.applyHashRepulsion as (...a: unknown[]) => unknown,
}

function armTraps(): void {
  proto.buildQuadtree = function (): never {
    calls.quadBuild += 1
    throw new Error('buildQuadtree() ran while repulsionBackend === "hash"')
  }
  proto.applyQuadtreeRepulsion = function (): never {
    calls.quadApply += 1
    throw new Error('applyQuadtreeRepulsion() ran while repulsionBackend === "hash"')
  }
  proto.buildGridPyramid = function (this: unknown, ...a: unknown[]) {
    calls.gridBuild += 1
    return orig.gridBuild.apply(this, a)
  }
  proto.applyHashRepulsion = function (this: unknown, ...a: unknown[]) {
    calls.gridApply += 1
    return orig.gridApply.apply(this, a)
  }
}

function disarm(): void {
  proto.buildQuadtree = orig.quadBuild
  proto.applyQuadtreeRepulsion = orig.quadApply
  proto.buildGridPyramid = orig.gridBuild
  proto.applyHashRepulsion = orig.gridApply
}

/** Node with the most incident edges — the one a user is most likely to drag. */
function pickHub(nodes: number, edges: Array<{ source: number; target: number }>): number {
  const degree = new Int32Array(nodes)
  for (const e of edges) {
    degree[e.source] += 1
    degree[e.target] += 1
  }
  let hub = 0
  for (let i = 1; i < nodes; i += 1) if (degree[i] > degree[hub]) hub = i
  return hub
}

interface RunResult {
  backend: Backend
  fullTicks: number
  wakeTicks: number
  quadBuild: number
  quadApply: number
  gridBuild: number
  gridApply: number
  treeNodes: number
  outcome: string
}

function exercise(backend: Backend): RunResult {
  calls.quadBuild = 0
  calls.quadApply = 0
  calls.gridBuild = 0
  calls.gridApply = 0
  const { nodes, edges } = makeGraph(N, M)
  const sim = new ForceLayout(nodes, edges, WIDTH, HEIGHT)
  sim.repulsionBackend = backend

  let fullTicks = 0
  let wakeTicks = 0
  let outcome = 'clean'
  try {
    // Full layout pass: this is the path the worker hammers while laying out.
    while (sim.alpha > 0 && fullTicks < 600) {
      sim.tick()
      fullTicks += 1
    }
    // Drag on the settled graph: wakeTick() is the second repulsion path.
    const hub = pickHub(nodes.length, edges)
    for (let k = 0; k < 10; k += 1) {
      sim.pin(hub, WIDTH / 2 + k * 6, HEIGHT / 2 + k * 3)
      sim.wakeTick()
      wakeTicks += 1
    }
    sim.unpin()
    for (let k = 0; k < 6; k += 1) {
      sim.wakeTick()
      wakeTicks += 1
    }
  } catch (err) {
    outcome = (err as Error).message
  }
  disarm()
  const treeNodes = (sim as unknown as { qCount: number }).qCount
  return {
    backend,
    fullTicks,
    wakeTicks,
    quadBuild: calls.quadBuild,
    quadApply: calls.quadApply,
    gridBuild: calls.gridBuild,
    gridApply: calls.gridApply,
    treeNodes,
    outcome,
  }
}

// 1. Hash backend with the tree trapped: any leftover call throws.
armTraps()
const hashRun = exercise('hash')

// 2. Negative control: same traps, tree backend. It must trip, otherwise the
//    trap itself is dead code and run 1 proves nothing.
armTraps()
const treeRun = exercise('quadtree')

const rows = [hashRun, treeRun]
const columns: Column<RunResult>[] = [
  { header: 'backend', left: true, value: (r) => r.backend },
  { header: 'ticks', value: (r) => `${r.fullTicks}` },
  { header: 'wake ticks', value: (r) => `${r.wakeTicks}` },
  { header: 'tree build', value: (r) => `${r.quadBuild}` },
  { header: 'tree apply', value: (r) => `${r.quadApply}` },
  { header: 'grid build', value: (r) => `${r.gridBuild}` },
  { header: 'grid apply', value: (r) => `${r.gridApply}` },
  { header: 'tree cells left', value: (r) => `${r.treeNodes}` },
  { header: 'result', left: true, value: (r) => (r.outcome === 'clean' ? 'clean' : 'TRAPPED') },
]

console.log(`\nbackend isolation at ${N} nodes / ${M} edges\n`)
printTable(columns, rows)

const hashIsolated = hashRun.outcome === 'clean' && hashRun.quadBuild === 0 && hashRun.quadApply === 0
const hashUsedGrid = hashRun.gridBuild > 0 && hashRun.gridApply > 0
const trapWorks = treeRun.outcome !== 'clean'

console.log(`\nhash touched no quadtree: ${hashIsolated ? 'PASS' : 'FAIL'}`)
console.log(`hash actually used the grid: ${hashUsedGrid ? 'PASS' : 'FAIL'}`)
console.log(`trap fires on the tree backend (control): ${trapWorks ? 'PASS' : 'FAIL'}`)
if (!hashIsolated || !hashUsedGrid || !trapWorks) process.exitCode = 1

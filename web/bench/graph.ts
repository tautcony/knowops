/**
 * Synthetic graph fixture shared by the benches.
 *
 * Shaped like the knowledge-graph API output: degree-skewed edges, six edges per
 * node at every size, so per-tick cost and layout quality stay comparable across
 * rows.
 */
import { nodeRadius, type LayoutEdgeInput, type LayoutNodeInput } from '../src/utils/forceLayout.ts'

export const SIZES: Array<[number, number]> = [
  [1000, 6000],
  [3000, 18000],
  [10000, 60000],
  [30000, 180000],
]
export const WIDTH = 1400
export const HEIGHT = 860

export function rng(seed: number): () => number {
  let s = seed >>> 0
  return () => {
    s = (Math.imul(s, 1664525) + 1013904223) >>> 0
    return s / 4294967296
  }
}

export function makeGraph(n: number, m: number): { nodes: LayoutNodeInput[]; edges: LayoutEdgeInput[] } {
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

/**
 * Warm-up budget the canvas sends with a build, mirroring GraphCanvas.vue, so
 * the worker bench reports the settle time the app produces.
 */
export function warmTicksFor(nodeCount: number): number {
  return nodeCount > 2500 ? 6 : nodeCount > 1200 ? 8 : 12
}

/** Resolve the CLI size filter (`bench 30000`) against SIZES. */
export function selectSizes(argv: string[]): Array<[number, number]> {
  const only = Number(argv[2] ?? NaN)
  const sizes = Number.isFinite(only) ? SIZES.filter(([n]) => n === only) : SIZES
  if (sizes.length === 0) {
    console.error(`no bench size matches ${only}; available: ${SIZES.map(([n]) => n).join(', ')}`)
    process.exit(1)
  }
  return sizes
}

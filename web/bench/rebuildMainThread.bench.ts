/**
 * Main-thread rebuild bench.
 *
 * The layout runs in a worker, but a rebuild still spends time on the thread
 * that has to stay responsive. This reports each synchronous piece, in ms:
 *
 *   prep     buildPrep: edge slots, curvature, incident CSR, compact payload.
 *            Paid when a new graph payload arrives; a relayout reuses the cache.
 *   prev     flattenPreviousPositions: paid on every relayout that keeps positions.
 *   clone    structured clone of the build payload, the cost postMessage adds
 *            on the sending side.
 *
 * `relayout` (prev + clone) and `load` (prep + prev + clone) are compared with
 * one 60 Hz frame; a value above it is a dropped frame on the main thread.
 *
 * Run with `npm run bench:rebuild`; pass a node count to run one size.
 */
import { registerHooks } from 'node:module'
import type { GraphEdge, GraphNode } from '../src/api/graph.ts'
import { WIDTH, HEIGHT, makeGraph, selectSizes, warmTicksFor } from './graph.ts'
import { printTable, type Column } from './table.ts'

// graphPrep.ts imports its siblings without a file extension; teach Node the
// bundler's resolution rule before loading it.
registerHooks({
  resolve(specifier: string, context: unknown, nextResolve: (s: string, c: unknown) => unknown): unknown {
    if (specifier.startsWith('.') && !/\.(ts|js|json)$/.test(specifier)) {
      try {
        return nextResolve(`${specifier}.ts`, context)
      } catch {
        // Fall through so the error names the real path.
      }
    }
    return nextResolve(specifier, context)
  },
})

const { buildPrep, flattenPreviousPositions } = await import('../src/utils/graphPrep.ts')
const { EDGE_COLORS } = await import('../src/utils/graphTheme.ts')

const FRAME_MS = 1000 / 60
const REPEATS = 5
const EDGE_TYPES = [...Object.keys(EDGE_COLORS), 'declares']

/** Dress the layout fixture in the shapes the graph API returns. */
function makeApiGraph(n: number, m: number): { nodes: GraphNode[]; edges: GraphEdge[] } {
  const { nodes, edges } = makeGraph(n, m)
  return {
    nodes: nodes.map((node, i) => ({
      id: node.id,
      kind: i % 3 === 0 ? 'doc' : 'symbol',
      label: `node ${i} with a label long enough to be truncated`,
      group: i % 3 === 0 ? 'design_doc' : 'function',
      degree: node.degree ?? 0,
      meta: {},
    })),
    edges: edges.map((edge, i) => ({
      id: `e${i}`,
      source: edge.source,
      target: edge.target,
      type: EDGE_TYPES[i % EDGE_TYPES.length],
      scope: 'code',
      origin: i % 5 === 0 ? 'inferred' : 'ast',
      readonly: true,
      weight: 1 + (i % 4),
    })),
  }
}

function median(values: number[]): number {
  const sorted = [...values].sort((a, b) => a - b)
  return sorted[Math.floor(sorted.length / 2)]
}

function time(fn: () => void): number {
  const startedAt = performance.now()
  fn()
  return performance.now() - startedAt
}

interface Row {
  size: string
  prep: number
  prev: number
  clone: number
}

const rows: Row[] = []
for (const [n, m] of selectSizes(process.argv)) {
  const { nodes, edges } = makeApiGraph(n, m)
  const prepTimes: number[] = []
  const prevTimes: number[] = []
  const cloneTimes: number[] = []
  for (let r = 0; r < REPEATS; r += 1) {
    let prep!: ReturnType<typeof buildPrep>
    prepTimes.push(time(() => (prep = buildPrep(edges, nodes))))

    // The runner's nodes after a layout: one SimNode per graph node.
    const simNodes = prep.ids.map((id, i) => ({
      id,
      radius: prep.radius[i],
      degree: prep.degrees[i],
      x: i,
      y: i,
      vx: 0,
      vy: 0,
    }))
    let previous: Float32Array | undefined
    prevTimes.push(time(() => (previous = flattenPreviousPositions(simNodes, nodes))))

    const payload = {
      t: 'build',
      gen: 1,
      ids: prep.ids,
      radius: prep.radius,
      degree: prep.degrees,
      edgeSrc: prep.edgeSrc,
      edgeDst: prep.edgeDst,
      edgeWeight: prep.edgeWeight,
      width: WIDTH,
      height: HEIGHT,
      previous: previous ?? null,
      preTicks: warmTicksFor(n),
    }
    cloneTimes.push(time(() => structuredClone(payload)))
  }
  rows.push({ size: `${n} / ${m}`, prep: median(prepTimes), prev: median(prevTimes), clone: median(cloneTimes) })
}

const mark = (ms: number): string => `${ms.toFixed(1)}${ms > FRAME_MS ? ' !' : ''}`
const columns: Column<Row>[] = [
  { header: 'nodes / edges', left: true, value: (row) => row.size },
  { header: 'prep ms', value: (row) => row.prep.toFixed(1) },
  { header: 'prev ms', value: (row) => row.prev.toFixed(1) },
  { header: 'clone ms', value: (row) => row.clone.toFixed(1) },
  { header: 'relayout ms', value: (row) => mark(row.prev + row.clone) },
  { header: 'load ms', value: (row) => mark(row.prep + row.prev + row.clone) },
]

console.log(`main-thread cost per rebuild, median of ${REPEATS}; '!' marks more than one 60 Hz frame (${FRAME_MS.toFixed(1)} ms)`)
printTable(columns, rows)
process.exit(0)

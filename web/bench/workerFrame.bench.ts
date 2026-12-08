/**
 * Worker frame bench.
 *
 * Drives the real `forceLayout.worker.ts` in Node with a stubbed worker global
 * and reports what the canvas sees: the settle wall-clock, how many position
 * frames the worker produces, and how many of them the display can actually
 * paint at 60 Hz.
 *
 * Acks return as soon as a frame arrives: Node cannot interleave a display timer
 * with the worker's slice loop (a recursively posted port message keeps the loop
 * in the same phase), so a throttled ack stalls the harness. The worker's pacing
 * never gates the simulation, so the settle time measured here is the app's; only
 * the number of paints changes.
 *
 * Run with `npm run bench:worker`; pass a node count to run one size.
 */
import { registerHooks } from 'node:module'
import { HEIGHT, WIDTH, makeGraph, selectSizes, warmTicksFor } from './graph.ts'
import { printTable, type Column } from './table.ts'

// The worker imports its layout module without a file extension, a form only a
// bundler resolves. Teach Node the same rule before the worker is loaded.
registerHooks({
  resolve(specifier: string, context: unknown, nextResolve: (s: string, c: unknown) => unknown): unknown {
    if (specifier.startsWith('.') && !/\.(ts|js|json)$/.test(specifier)) {
      try {
        return nextResolve(`${specifier}.ts`, context)
      } catch {
        // Fall through to the plain specifier so the error names the real path.
      }
    }
    return nextResolve(specifier, context)
  },
})

const FRAME_MS = 1000 / 60
const SETTLE_TIMEOUT_MS = 180000

interface Frame {
  at: number
  alpha: number
  ready: boolean
  ticks: number
}

let frames: Frame[] = []
let generation = 0
let settledAt = 0
let onSettled: (() => void) | null = null

const scope = {
  onmessage: null as ((event: { data: unknown }) => void) | null,
  postMessage(message: Record<string, unknown>): void {
    if (message.t !== 'frame') return
    const at = performance.now()
    frames.push({
      at,
      alpha: message.alpha as number,
      ready: message.ready === true,
      ticks: message.ticks as number,
    })
    if (message.alpha === 0 && settledAt === 0) {
      settledAt = at
      onSettled?.()
    }
    // The canvas acknowledges the frame it painted; one macrotask later is the
    // closest a single-threaded harness gets to that turn of the loop.
    queueMicrotask(() => scope.onmessage?.({ data: { t: 'ack', gen: message.gen } }))
  },
}
;(globalThis as { self?: unknown }).self = scope

await import('../src/workers/forceLayout.worker.ts')

interface Run {
  settleMs: number
  frames: number
  paints: number
  maxTicksPerPaint: number
}

async function run(n: number, m: number): Promise<Run> {
  const { nodes, edges } = makeGraph(n, m)
  const index = new Map(nodes.map((node, i) => [node.id, i]))
  generation += 1
  frames = []
  settledAt = 0

  const settled = new Promise<void>((resolve) => {
    onSettled = resolve
  })
  const timeout = new Promise<void>((resolve) => setTimeout(resolve, SETTLE_TIMEOUT_MS))

  const startedAt = performance.now()
  scope.onmessage?.({
    data: {
      t: 'build',
      gen: generation,
      ids: nodes.map((node) => node.id),
      radius: Float32Array.from(nodes, (node) => node.radius),
      degree: Int32Array.from(nodes, (node) => node.degree),
      edgeSrc: Int32Array.from(edges, (edge) => index.get(edge.source)!),
      edgeDst: Int32Array.from(edges, (edge) => index.get(edge.target)!),
      edgeWeight: Float64Array.from(edges, (edge) => edge.weight),
      width: WIDTH,
      height: HEIGHT,
      previous: null,
      preTicks: warmTicksFor(n),
    },
  })

  await Promise.race([settled, timeout])
  onSettled = null

  // Frames that land inside one display frame collapse into one paint.
  const buckets = new Set<number>()
  for (const frame of frames) buckets.add(Math.floor((frame.at - startedAt) / FRAME_MS))

  // A paint shows the last frame of its display slot, so the ticks it advances
  // are the difference between consecutive slot-final frames. Warm-up runs
  // before the layout is shown and is exempt from the cap, so counting starts
  // at the ready frame.
  const lastInSlot = new Map<number, Frame>()
  for (const frame of frames) lastInSlot.set(Math.floor((frame.at - startedAt) / FRAME_MS), frame)
  const readyIndex = frames.findIndex((frame) => frame.ready)
  let maxTicksPerPaint = 0
  let previousTicks = readyIndex >= 0 ? frames[readyIndex].ticks : 0
  const readyAt = readyIndex >= 0 ? frames[readyIndex].at : Infinity
  for (const slot of [...lastInSlot.keys()].sort((a, b) => a - b)) {
    const frame = lastInSlot.get(slot)!
    if (frame.at <= readyAt) continue
    maxTicksPerPaint = Math.max(maxTicksPerPaint, frame.ticks - previousTicks)
    previousTicks = frame.ticks
  }
  return {
    settleMs: settledAt === 0 ? Infinity : settledAt - startedAt,
    frames: frames.length,
    paints: buckets.size,
    maxTicksPerPaint,
  }
}

interface Row {
  size: string
  settleMs: number
  frames: number
  paints: number
  frameMs: number
  maxTicksPerPaint: number
}

const rows: Row[] = []
for (const [n, m] of selectSizes(process.argv)) {
  const result = await run(n, m)
  rows.push({
    size: `${n} / ${m}`,
    settleMs: result.settleMs,
    frames: result.frames,
    paints: result.paints,
    frameMs: result.settleMs / Math.max(1, result.frames),
    maxTicksPerPaint: result.maxTicksPerPaint,
  })
}

const columns: Column<Row>[] = [
  { header: 'nodes / edges', left: true, value: (row) => row.size },
  { header: 'settle ms', value: (row) => row.settleMs.toFixed(0) },
  { header: 'frames', value: (row) => String(row.frames) },
  { header: 'paints', value: (row) => String(row.paints) },
  { header: 'ms / frame', value: (row) => row.frameMs.toFixed(2) },
  { header: 'max ticks / paint', value: (row) => String(row.maxTicksPerPaint) },
]

console.log(
  'worker slices: 14 ms target, 1-3 ticks, capped at 3 ticks per 60 Hz frame once ready;\n' +
    'paints count 60 Hz display slots',
)
printTable(columns, rows)
process.exit(0)

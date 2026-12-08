/**
 * Force layout worker.
 *
 * Owns a single ForceLayout instance and streams node positions back to the
 * main thread. The main thread never blocks on ticks, so panning, hovering and
 * painting stay responsive even on graphs with tens of thousands of edges.
 */
import { ForceLayout, type LayoutEdgeInput, type LayoutNodeInput, type SimNode } from '../utils/forceLayout'

// The web build compiles against lib.dom, so DedicatedWorkerGlobalScope is not
// available here. Declare the tiny surface this worker actually uses.
const scope = self as unknown as {
  onmessage: ((event: MessageEvent) => void) | null
  postMessage: (message: unknown, transfer?: Transferable[]) => void
}

interface BuildMessage {
  t: 'build'
  /** Monotonic id of this build; every frame carries it back. */
  gen: number
  ids: string[]
  radius: Float32Array
  degree: Int32Array
  edgeSrc: Int32Array
  edgeDst: Int32Array
  edgeWeight: Float64Array
  width: number
  height: number
  /** x,y pairs per node; NaN marks a node without a previous position. */
  previous?: Float32Array | null
  preTicks: number
}

type IncomingMessage =
  | BuildMessage
  | { t: 'size'; width: number; height: number }
  | { t: 'reheat'; value: number }
  | { t: 'pin'; id: string; x: number; y: number }
  | { t: 'ack'; gen: number }
  | { t: 'dispose' }

// A slice aims at a little less than one display frame: ticks dominate its cost,
// so the loop measures the tick and shrinks the count until a slice fits.
const SLICE_TARGET_MS = 14
const SLICE_MAX_TICKS = 3
// Once the layout is on screen the simulation clock is tied to the display: at
// most SLICE_MAX_TICKS ticks per display frame, however cheap a tick is. Without
// it a small graph runs hundreds of ticks between two paints and its settling
// animation collapses into a jump. Large graphs never reach the cap, because
// their ticks are slower than the credit refills.
const FRAME_MS = 1000 / 60
const ALPHA_FLOOR = 0.02
// A seed is a static snapshot, not a simulation state. Streaming starts only
// after the first ticks, so the canvas opens on a graph already in motion
// rather than on its seed.
const WARMUP_FIRST_TICKS = 6

let layout: ForceLayout | null = null
let byId = new Map<string, SimNode>()
let warmTicks = 0
let warmTarget = 0
let readySent = false
let generation = 0
// Ticks run since the current build; reported with each frame so a bench can
// check the per-paint cap.
let totalTicks = 0
// Slice sizing: a slice starts with one tick and grows back towards
// SLICE_MAX_TICKS only when the measured cost leaves room.
let tickCost = SLICE_TARGET_MS
// Frame pacing: while the main thread has not painted the previous frame only
// the post is deferred, and the simulation keeps running.
let awaitingAck = false
let frameDirty = false
let pendingReady = false
// Tick credit: refills at SLICE_MAX_TICKS per FRAME_MS, spent one per tick, and
// holds at most one frame's worth so a late timer cannot bank a burst.
let tickCredit = SLICE_MAX_TICKS
let creditAt = 0
let rateTimer: ReturnType<typeof setTimeout> | null = null
// Only the newest build is worth constructing: a build message that arrives
// while another is waiting replaces it.
let pendingBuild: BuildMessage | null = null
let buildTimer: ReturnType<typeof setTimeout> | null = null

// Slices are chained through a message port, so back-to-back slices resume at
// once; a nested `setTimeout(0)` waits 4 ms.
const tickChannel = new MessageChannel()
let scheduled = false

function schedule(): void {
  if (scheduled) return
  scheduled = true
  tickChannel.port2.postMessage(0)
}

function sendFrame(ready: boolean): void {
  const sim = layout
  if (!sim) return
  const nodes = sim.nodes
  const positions = new Float32Array(nodes.length * 2)
  for (let i = 0; i < nodes.length; i += 1) {
    positions[i * 2] = nodes[i].x
    positions[i * 2 + 1] = nodes[i].y
  }
  awaitingAck = true
  scope.postMessage({ t: 'frame', gen: generation, alpha: sim.alpha, ready, ticks: totalTicks, pos: positions }, [
    positions.buffer as ArrayBuffer,
  ])
}

function postFrame(ready: boolean): void {
  if (awaitingAck) {
    frameDirty = true
    pendingReady = pendingReady || ready
    return
  }
  sendFrame(ready)
}

function clearRateTimer(): void {
  if (rateTimer === null) return
  clearTimeout(rateTimer)
  rateTimer = null
}

function runSlice(): void {
  const sim = layout
  if (!sim) return
  const throttled = readySent
  let allowed = SLICE_MAX_TICKS
  if (throttled) {
    const now = performance.now()
    tickCredit = Math.min(SLICE_MAX_TICKS, tickCredit + ((now - creditAt) / FRAME_MS) * SLICE_MAX_TICKS)
    creditAt = now
    if (tickCredit < 1) {
      // Out of credit: sleep until one tick is owed instead of spinning.
      if (rateTimer === null && sim.alpha > ALPHA_FLOOR) {
        rateTimer = setTimeout(() => {
          rateTimer = null
          schedule()
        }, ((1 - tickCredit) / SLICE_MAX_TICKS) * FRAME_MS)
      }
      return
    }
    allowed = Math.floor(tickCredit)
  }
  const maxTicks = Math.max(1, Math.min(allowed, Math.round(SLICE_TARGET_MS / tickCost)))
  const startedAt = performance.now()
  let ticks = 0
  while (sim.alpha > ALPHA_FLOOR && ticks < maxTicks) {
    sim.tick()
    ticks += 1
    totalTicks += 1
    if (warmTicks < warmTarget) warmTicks += 1
    if (performance.now() - startedAt >= SLICE_TARGET_MS) break
  }
  if (throttled) tickCredit -= ticks
  if (ticks > 0) {
    tickCost = tickCost * 0.5 + ((performance.now() - startedAt) / ticks) * 0.5
  }
  if (!readySent) {
    if (warmTicks >= warmTarget || sim.alpha <= ALPHA_FLOOR) {
      // `ready` tells the canvas the warm-up finished, so it frames the graph.
      readySent = true
      tickCredit = SLICE_MAX_TICKS
      creditAt = performance.now()
      postFrame(true)
    } else if (warmTicks >= WARMUP_FIRST_TICKS) {
      postFrame(false)
    }
  } else {
    postFrame(false)
  }
  // Slices run back to back: the worker owns the simulation clock, and the
  // canvas paints whatever positions have arrived. Pacing is handled at the
  // post, not here, so a slow consumer never stretches the settle time.
  if (sim.alpha > ALPHA_FLOOR) schedule()
}

tickChannel.port1.onmessage = () => {
  scheduled = false
  runSlice()
}

/**
 * Expand the compact payload into the object shape the layout consumes. The
 * main thread sends indices and typed arrays, so this per-node allocation
 * happens here instead of on the thread that has to stay responsive.
 */
function expandNodes(message: BuildMessage): LayoutNodeInput[] {
  const ids = message.ids
  const nodes: LayoutNodeInput[] = new Array(ids.length)
  for (let i = 0; i < ids.length; i += 1) {
    nodes[i] = { id: ids[i], radius: message.radius[i], degree: message.degree[i] }
  }
  return nodes
}

function expandEdges(message: BuildMessage): LayoutEdgeInput[] {
  const ids = message.ids
  const src = message.edgeSrc
  const edges: LayoutEdgeInput[] = new Array(src.length)
  for (let e = 0; e < src.length; e += 1) {
    edges[e] = { source: ids[src[e]], target: ids[message.edgeDst[e]], weight: message.edgeWeight[e] }
  }
  return edges
}

function expandPrevious(message: BuildMessage): Map<string, { x: number; y: number }> | undefined {
  const flat = message.previous
  if (!flat) return undefined
  const ids = message.ids
  const positions = new Map<string, { x: number; y: number }>()
  for (let i = 0; i < ids.length; i += 1) {
    const x = flat[i * 2]
    if (Number.isNaN(x)) continue
    positions.set(ids[i], { x, y: flat[i * 2 + 1] })
  }
  return positions
}

/**
 * Drop the running layout at once and construct the newest queued build on the
 * next task. Rapid relayouts then cost one construction, not one per click.
 */
function queueBuild(message: BuildMessage): void {
  layout = null
  byId = new Map()
  clearRateTimer()
  generation = message.gen
  pendingBuild = message
  if (buildTimer !== null) return
  buildTimer = setTimeout(() => {
    buildTimer = null
    const next = pendingBuild
    pendingBuild = null
    if (next) build(next)
  }, 0)
}

function build(message: BuildMessage): void {
  const sim = new ForceLayout(
    expandNodes(message),
    expandEdges(message),
    message.width,
    message.height,
    expandPrevious(message),
  )
  layout = sim
  byId = new Map(sim.nodes.map((node) => [node.id, node]))
  generation = message.gen
  // `preTicks` bounds the warm-up: `ready` is posted only once that many ticks
  // have run, so the canvas can hold its previous frame until the new layout
  // has actually moved.
  warmTicks = 0
  totalTicks = 0
  warmTarget = Math.max(1, message.preTicks)
  readySent = false
  // A frame of the previous build may still be in flight; the main thread
  // drops it and never acknowledges, so pacing restarts here.
  awaitingAck = false
  frameDirty = false
  pendingReady = false
  tickCredit = SLICE_MAX_TICKS
  creditAt = performance.now()
  schedule()
}

scope.onmessage = (event: MessageEvent) => {
  const data = event.data as IncomingMessage
  if (!data || typeof data !== 'object') return
  switch (data.t) {
    case 'build':
      queueBuild(data)
      break
    case 'size':
      if (pendingBuild) {
        pendingBuild.width = data.width
        pendingBuild.height = data.height
      }
      layout?.setSize(data.width, data.height)
      break
    case 'ack':
      if (data.gen !== generation) break
      awaitingAck = false
      if (!frameDirty) break
      frameDirty = false
      sendFrame(pendingReady)
      pendingReady = false
      break
    case 'reheat':
      if (!layout) break
      layout.reheat(data.value)
      schedule()
      break
    case 'pin': {
      const sim = layout
      if (!sim) break
      const node = byId.get(data.id)
      if (node) {
        node.x = data.x
        node.y = data.y
        node.vx = 0
        node.vy = 0
        sim.reheat(0.25)
        schedule()
      }
      break
    }
    case 'dispose':
      pendingBuild = null
      if (buildTimer !== null) clearTimeout(buildTimer)
      buildTimer = null
      clearRateTimer()
      layout = null
      byId = new Map()
      break
    default:
      break
  }
}

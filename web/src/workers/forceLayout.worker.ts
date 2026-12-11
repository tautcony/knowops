/**
 * Force layout worker.
 *
 * Owns a single ForceLayout instance and streams node positions back to the
 * main thread. The main thread never blocks on ticks, so panning, hovering and
 * painting stay responsive even on graphs with tens of thousands of edges.
 */
import { ForceLayout } from '../utils/forceLayout'
import { createLayout } from '../utils/multilevel'
import { layoutNow, layoutStage, layoutTraceReset } from '../utils/layoutTrace.ts'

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
  initialAlpha?: number
  clusterId?: Int32Array
  clusterCount?: number
}

type IncomingMessage =
  | BuildMessage
  | { t: 'size'; width: number; height: number }
  | { t: 'reheat'; value: number }
  | { t: 'pin'; id: string; x: number; y: number }
  | { t: 'unpin'; id?: string }
  | { t: 'pause' }
  | { t: 'resume' }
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
// A seed is a static snapshot, not a simulation state. Streaming starts only
// after the first ticks, so the canvas opens on a graph already in motion
// rather than on its seed.
const WARMUP_FIRST_TICKS = 6

let layout: ForceLayout | null = null
let indexById = new Map<string, number>()
let warmTicks = 0
let warmTarget = 0
let readySent = false
let paused = false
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
// Progress tracing: one console line per stage so a slow build is not a
// mysterious gap before the first frame.
let buildAt = 0
let settleTicks = 0
let wakeStartedAt = 0
let wakeTicks = 0
let doneLogged = false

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
  const positions = new Float32Array(sim.nodeCount * 2)
  sim.writePositionsTo(positions)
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
  if (!sim || paused) return
  const runningWake = sim.alpha <= 0 && sim.wakeActive
  if (sim.alpha <= 0 && !runningWake) return
  const throttled = readySent || runningWake
  let allowed = SLICE_MAX_TICKS
  if (throttled) {
    const now = performance.now()
    tickCredit = Math.min(SLICE_MAX_TICKS, tickCredit + ((now - creditAt) / FRAME_MS) * SLICE_MAX_TICKS)
    creditAt = now
    if (tickCredit < 1) {
      // Out of credit: sleep until one tick is owed instead of spinning.
      if (rateTimer === null && (sim.alpha > 0 || sim.wakeActive)) {
        rateTimer = setTimeout(() => {
          rateTimer = null
          schedule()
        }, ((1 - tickCredit) / SLICE_MAX_TICKS) * FRAME_MS)
      }
      return
    }
    allowed = Math.floor(tickCredit)
  }
  if (runningWake) {
    if (wakeStartedAt === 0) {
      wakeStartedAt = layoutNow()
      wakeTicks = 0
      layoutStage('wake start', { awake: sim.awakeCount(), nodes: sim.nodeCount, paused })
    }
    const startedAt = performance.now()
    let ticks = 0
    while (sim.alpha <= 0 && sim.wakeActive && ticks < allowed) {
      sim.wakeTick()
      ticks += 1
      if (performance.now() - startedAt >= SLICE_TARGET_MS) break
    }
    wakeTicks += ticks
    tickCredit -= ticks
    postFrame(false)
    if (!sim.wakeActive) {
      layoutStage('wake end', { ticks: wakeTicks, awake: sim.awakeCount(), nodes: sim.nodeCount }, wakeStartedAt)
      wakeStartedAt = 0
    }
    if ((sim.alpha > 0 || sim.wakeActive) && !paused) schedule()
    return
  }
  const maxTicks = Math.max(1, Math.min(allowed, Math.round(SLICE_TARGET_MS / tickCost)))
  const startedAt = performance.now()
  let ticks = 0
  while (sim.alpha > 0 && ticks < maxTicks) {
    sim.tick()
    ticks += 1
    totalTicks += 1
    if (warmTicks < warmTarget) warmTicks += 1
    if (performance.now() - startedAt >= SLICE_TARGET_MS) break
  }
  if (throttled) tickCredit -= ticks
  if (ticks > 0) {
    settleTicks += ticks
    tickCost = tickCost * 0.5 + ((performance.now() - startedAt) / ticks) * 0.5
  }
  if (!readySent) {
    if (warmTicks >= warmTarget || sim.alpha <= 0) {
      // `ready` tells the canvas the warm-up finished, so it frames the graph.
      readySent = true
      tickCredit = SLICE_MAX_TICKS
      creditAt = performance.now()
      layoutStage(
        'first frame',
        { warmTicks, ticks: totalTicks, alpha: +sim.alpha.toFixed(4), tickMs: +tickCost.toFixed(2) },
        buildAt,
      )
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
  if (sim.alpha <= 0 && !sim.wakeActive && !doneLogged) {
    doneLogged = true
    if (wakeStartedAt === 0) {
      layoutStage('settled', { ticks: settleTicks, totalTicks, nodes: sim.nodeCount }, buildAt)
    }
  }
  if ((sim.alpha > 0 || sim.wakeActive) && !paused) schedule()
}

tickChannel.port1.onmessage = () => {
  scheduled = false
  runSlice()
}

/**
 * Drop the running layout at once and construct the newest queued build on the
 * next task. Rapid relayouts then cost one construction, not one per click.
 */
function queueBuild(message: BuildMessage): void {
  layout = null
  indexById = new Map()
  paused = false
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
  // The trace baseline is module init by default; reset it per build so the
  // worker's absolute offsets line up with the main thread's request line.
  layoutTraceReset()
  buildAt = layoutNow()
  settleTicks = 0
  wakeStartedAt = 0
  wakeTicks = 0
  doneLogged = false
  layoutStage('worker build start', {
    nodes: message.ids.length,
    edges: message.edgeSrc.length,
    preTicks: message.preTicks,
    initialAlpha: +(message.initialAlpha ?? 1).toFixed(3),
    warmTarget: Math.max(1, message.preTicks),
  })
  const sim = createLayout(message)
  layout = sim
  indexById = new Map()
  for (let i = 0; i < message.ids.length; i += 1) indexById.set(message.ids[i], i)
  paused = false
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
      paused = false
      layout.reheat(data.value)
      creditAt = performance.now()
      schedule()
      break
    case 'pin': {
      const sim = layout
      if (!sim) break
      const idx = indexById.get(data.id)
      if (idx !== undefined) {
        const woke = sim.pin(idx, data.x, data.y)
        if (woke && (sim.alpha > 0 || sim.wakeActive) && !paused) {
          creditAt = performance.now()
          schedule()
        }
      }
      break
    }
    case 'unpin': {
      const sim = layout
      if (!sim) break
      const idx = data.id !== undefined ? indexById.get(data.id) : undefined
      const woke = sim.unpin(idx)
      if (woke && sim.alpha <= 0 && sim.wakeActive && !paused) {
        creditAt = performance.now()
        schedule()
      }
      break
    }
    case 'pause':
      paused = true
      clearRateTimer()
      break
    case 'resume':
      if (!paused) break
      paused = false
      if (layout && layout.alpha > 0) {
        creditAt = performance.now()
        schedule()
      }
      break
    case 'dispose':
      pendingBuild = null
      if (buildTimer !== null) clearTimeout(buildTimer)
      buildTimer = null
      clearRateTimer()
      paused = false
      layout = null
      indexById = new Map()
      break
    default:
      break
  }
}

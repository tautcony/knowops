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
  nodes: LayoutNodeInput[]
  edges: LayoutEdgeInput[]
  width: number
  height: number
  previous?: Map<string, { x: number; y: number }> | null
  preTicks: number
}

type IncomingMessage =
  | BuildMessage
  | { t: 'size'; width: number; height: number }
  | { t: 'reheat'; value: number }
  | { t: 'pin'; id: string; x: number; y: number }
  | { t: 'pace' }
  | { t: 'dispose' }

const SLICE_BUDGET_MS = 10
const ALPHA_FLOOR = 0.02
// A seed is a static snapshot, not a simulation state. Streaming starts only
// after the first ticks, so the canvas opens on a graph already in motion
// rather than on its seed.
const WARMUP_FIRST_TICKS = 6

let layout: ForceLayout | null = null
let byId = new Map<string, SimNode>()
let timer: ReturnType<typeof setTimeout> | null = null
let warmTicks = 0
let warmTarget = 0
let readySent = false

function clearTimer(): void {
  if (timer !== null) {
    clearTimeout(timer)
    timer = null
  }
}

function postFrame(ready: boolean): void {
  const sim = layout
  if (!sim) return
  const nodes = sim.nodes
  const positions = new Float32Array(nodes.length * 2)
  for (let i = 0; i < nodes.length; i += 1) {
    positions[i * 2] = nodes[i].x
    positions[i * 2 + 1] = nodes[i].y
  }
  scope.postMessage({ t: 'frame', alpha: sim.alpha, ready, pos: positions }, [positions.buffer as ArrayBuffer])
}

function schedule(delay: number): void {
  if (timer !== null) return
  timer = setTimeout(runSlice, delay)
}

function runSlice(): void {
  timer = null
  const sim = layout
  if (!sim) return
  const startedAt = performance.now()
  // Warm-up and steady state run through the same slicing loop: the worker
  // yields between slices, so every frame reaches the canvas as soon as it is
  // produced.
  while (sim.alpha > ALPHA_FLOOR && performance.now() - startedAt < SLICE_BUDGET_MS) {
    sim.tick()
    if (warmTicks < warmTarget) warmTicks += 1
  }
  if (!readySent) {
    if (warmTicks >= warmTarget || sim.alpha <= ALPHA_FLOOR) {
      // `ready` tells the canvas the warm-up finished, so it frames the graph.
      readySent = true
      postFrame(true)
    } else if (warmTicks >= WARMUP_FIRST_TICKS) {
      postFrame(false)
    }
  } else {
    postFrame(false)
  }
  // Warm-up slices run back to back so the first frames land as early as the
  // tick cost allows. Once the layout is on screen, the next slice waits for a
  // `pace` message, which the main thread sends after painting a frame: one
  // slice per displayed frame is enough, and every frame produced is presented.
  if (sim.alpha > ALPHA_FLOOR && !readySent) schedule(0)
}

function build(message: BuildMessage): void {
  clearTimer()
  const sim = new ForceLayout(message.nodes, message.edges, message.width, message.height, message.previous ?? undefined)
  layout = sim
  byId = new Map(sim.nodes.map((node) => [node.id, node]))
  // `preTicks` bounds the warm-up: `ready` is posted only once that many ticks
  // have run, so the canvas can hold its previous frame until the new layout
  // has actually moved.
  warmTicks = 0
  warmTarget = Math.max(1, message.preTicks)
  readySent = false
  schedule(0)
}

scope.onmessage = (event: MessageEvent) => {
  const data = event.data as IncomingMessage
  if (!data || typeof data !== 'object') return
  switch (data.t) {
    case 'build':
      build(data)
      break
    case 'size':
      layout?.setSize(data.width, data.height)
      break
    case 'reheat':
      if (!layout) break
      layout.reheat(data.value)
      schedule(0)
      break
    case 'pace':
      schedule(0)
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
        schedule(0)
      }
      break
    }
    case 'dispose':
      clearTimer()
      layout = null
      byId = new Map()
      break
    default:
      break
  }
}

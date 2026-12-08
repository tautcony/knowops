/**
 * Layout runner: a thin facade over either the force-layout Web Worker or an
 * inline simulation when workers are unavailable.
 *
 * The canvas only depends on this interface: it reads node positions from
 * `nodes`, pins nodes while dragging and gets a callback whenever a new frame
 * of positions is available. Both transports feed the same mirror array, so the
 * drawing and hit-testing code has a single code path.
 */
import { ForceLayout, type LayoutEdgeInput, type LayoutNodeInput, type SimNode } from './forceLayout'

/**
 * Compact build request: node ids plus typed arrays for the numeric fields.
 * At 10000 nodes / 54000 edges a per-object payload costs more to clone across
 * the worker boundary than the whole first physics slice, so the graph travels
 * as indices and is expanded inside the worker.
 */
export interface LayoutBuildSpec {
  ids: string[]
  radius: Float32Array
  degree: Int32Array
  edgeSrc: Int32Array
  edgeDst: Int32Array
  edgeWeight: Float64Array
  width: number
  height: number
  /** x,y pairs per node; NaN marks a node without a previous position. */
  previous?: Float32Array
  preTicks: number
}

/** Expand a compact spec into the object shape ForceLayout consumes. */
function expandSpec(spec: LayoutBuildSpec): { nodes: LayoutNodeInput[]; edges: LayoutEdgeInput[] } {
  const ids = spec.ids
  const nodes: LayoutNodeInput[] = new Array(ids.length)
  for (let i = 0; i < ids.length; i += 1) {
    nodes[i] = { id: ids[i], radius: spec.radius[i], degree: spec.degree[i] }
  }
  const count = spec.edgeSrc.length
  const edges: LayoutEdgeInput[] = new Array(count)
  for (let e = 0; e < count; e += 1) {
    edges[e] = { source: ids[spec.edgeSrc[e]], target: ids[spec.edgeDst[e]], weight: spec.edgeWeight[e] }
  }
  return { nodes, edges }
}

/** Restore previous positions from the flat payload into the Map form. */
function previousMap(spec: LayoutBuildSpec): Map<string, { x: number; y: number }> | undefined {
  const flat = spec.previous
  if (!flat) return undefined
  const map = new Map<string, { x: number; y: number }>()
  for (let i = 0; i < spec.ids.length; i += 1) {
    const x = flat[i * 2]
    if (Number.isNaN(x)) continue
    map.set(spec.ids[i], { x, y: flat[i * 2 + 1] })
  }
  return map
}

export interface LayoutRunner {
  readonly nodes: SimNode[]
  readonly nodeById: Map<string, SimNode>
  readonly indexById: Map<string, number>
  readonly alpha: number
  onFrame: (() => void) | null
  onReady: (() => void) | null
  build(spec: LayoutBuildSpec): void
  setSize(width: number, height: number): void
  reheat(value: number): void
  pin(id: string, x: number, y: number): void
  dispose(): void
}

interface WorkerFrameMessage {
  t: 'frame'
  gen: number
  alpha: number
  ready: boolean
  pos: Float32Array
}

const LOCAL_FRAME_BUDGET_MS = 8
const ALPHA_FLOOR = 0.02

function createLayoutWorker(): Worker | null {
  if (typeof Worker === 'undefined') return null
  try {
    return new Worker(new URL('../workers/forceLayout.worker.ts', import.meta.url), { type: 'module' })
  } catch {
    return null
  }
}

export class ForceLayoutRunner implements LayoutRunner {
  nodes: SimNode[] = []
  nodeById = new Map<string, SimNode>()
  indexById = new Map<string, number>()
  alpha = 0
  onFrame: (() => void) | null = null
  onReady: (() => void) | null = null

  private sim: ForceLayout | null = null
  private spec: LayoutBuildSpec | null = null
  private worker: Worker | null = null
  private workerFailed = false
  private localRaf = 0
  /** Build id of the layout in flight; a frame from an earlier build is stale
   * and is dropped. */
  private generation = 0
  private ackRaf = 0

  constructor() {
    this.worker = createLayoutWorker()
    if (this.worker) {
      this.worker.onmessage = (event: MessageEvent) => this.applyFrame(event.data as WorkerFrameMessage)
      this.worker.onerror = () => this.abandonWorker()
    }
  }

  build(spec: LayoutBuildSpec): void {
    this.stopLocalLoop()
    // An ack queued for the previous build must not reach the new one: it would
    // release a frame the canvas has not painted yet.
    this.cancelAck()
    this.spec = spec

    // The canvas needs a node array with stable order and identity, not a
    // simulation: positions arrive with the worker's first frame. Building the
    // full layout here as well would repeat the worker's setup on the thread
    // that has to stay responsive.
    const ids = spec.ids
    const count = ids.length
    const nodes: SimNode[] = new Array(count)
    const previous = spec.previous
    const halfWidth = spec.width / 2
    const halfHeight = spec.height / 2
    this.nodeById.clear()
    this.indexById.clear()
    for (let i = 0; i < count; i += 1) {
      const x = previous ? previous[i * 2] : NaN
      const node: SimNode = {
        id: ids[i],
        radius: spec.radius[i],
        degree: spec.degree[i],
        x: Number.isNaN(x) ? halfWidth : x,
        y: Number.isNaN(x) ? halfHeight : previous![i * 2 + 1],
        vx: 0,
        vy: 0,
      }
      nodes[i] = node
      this.nodeById.set(node.id, node)
      this.indexById.set(node.id, i)
    }
    this.nodes = nodes
    this.alpha = 0

    if (this.worker) {
      this.generation += 1
      this.worker.postMessage({
        t: 'build',
        gen: this.generation,
        ids,
        radius: spec.radius,
        degree: spec.degree,
        edgeSrc: spec.edgeSrc,
        edgeDst: spec.edgeDst,
        edgeWeight: spec.edgeWeight,
        width: spec.width,
        height: spec.height,
        previous: spec.previous ?? null,
        preTicks: spec.preTicks,
      })
      return
    }

    // No worker: run the layout on this thread instead.
    const expanded = expandSpec(spec)
    const sim = new ForceLayout(expanded.nodes, expanded.edges, spec.width, spec.height, previousMap(spec))
    this.sim = sim
    this.nodes = sim.nodes
    this.nodeById.clear()
    this.indexById.clear()
    for (let i = 0; i < sim.nodes.length; i += 1) {
      const node = sim.nodes[i]
      this.nodeById.set(node.id, node)
      this.indexById.set(node.id, i)
    }
    sim.settle(spec.preTicks)
    this.alpha = sim.alpha
    this.onReady?.()
    this.onFrame?.()
    this.startLocalLoop()
  }

  setSize(width: number, height: number): void {
    this.sim?.setSize(width, height)
    this.worker?.postMessage({ t: 'size', width, height })
  }

  reheat(value = 0.55): void {
    this.sim?.reheat(value)
    this.alpha = Math.max(this.alpha, value)
    if (this.worker) this.worker.postMessage({ t: 'reheat', value })
    else this.startLocalLoop()
  }

  pin(id: string, x: number, y: number): void {
    const node = this.nodeById.get(id)
    if (node) {
      node.x = x
      node.y = y
      node.vx = 0
      node.vy = 0
    }
    this.sim?.reheat(0.25)
    if (this.worker) this.worker.postMessage({ t: 'pin', id, x, y })
    else this.startLocalLoop()
  }

  dispose(): void {
    this.stopLocalLoop()
    this.cancelAck()
    if (this.worker) {
      this.worker.onmessage = null
      this.worker.onerror = null
      this.worker.postMessage({ t: 'dispose' })
      this.worker.terminate()
      this.worker = null
    }
    this.sim = null
    this.nodes = []
    this.nodeById.clear()
    this.indexById.clear()
  }

  private applyFrame(data: WorkerFrameMessage): void {
    if (!data || data.t !== 'frame' || !data.pos) return
    if (data.gen !== this.generation) return
    const nodes = this.nodes
    const positions = data.pos
    const count = Math.min(nodes.length, positions.length >> 1)
    for (let i = 0; i < count; i += 1) {
      const node = nodes[i]
      node.x = positions[i * 2]
      node.y = positions[i * 2 + 1]
    }
    this.alpha = data.alpha
    if (data.ready) this.onReady?.()
    this.onFrame?.()
    this.scheduleAck()
  }

  /**
   * Acknowledge a painted frame once per animation frame. The worker keeps
   * simulating while an ack is outstanding, so one ack per frame bounds the
   * position buffers in flight without gating the simulation.
   */
  private scheduleAck(): void {
    if (this.ackRaf !== 0 || !this.worker) return
    const gen = this.generation
    this.ackRaf = requestAnimationFrame(() => {
      this.ackRaf = 0
      this.worker?.postMessage({ t: 'ack', gen })
    })
  }

  private cancelAck(): void {
    if (this.ackRaf !== 0) {
      cancelAnimationFrame(this.ackRaf)
      this.ackRaf = 0
    }
  }

  /** Worker crashed or could not be spawned: continue on the main thread. */
  private abandonWorker(): void {
    if (this.workerFailed) return
    this.workerFailed = true
    this.cancelAck()
    if (this.worker) {
      this.worker.onmessage = null
      this.worker.onerror = null
      this.worker.terminate()
      this.worker = null
    }
    // The worker-owned layout never existed on this thread; build it now so
    // the canvas can keep simulating instead of freezing on stale positions.
    if (!this.sim && this.spec) {
      const spec = this.spec
      const expanded = expandSpec(spec)
      const sim = new ForceLayout(expanded.nodes, expanded.edges, spec.width, spec.height, previousMap(spec))
      this.sim = sim
      this.nodes = sim.nodes
      this.nodeById.clear()
      this.indexById.clear()
      for (let i = 0; i < sim.nodes.length; i += 1) {
        this.nodeById.set(sim.nodes[i].id, sim.nodes[i])
        this.indexById.set(sim.nodes[i].id, i)
      }
    }
    const sim = this.sim
    if (!sim) return
    sim.alpha = Math.max(sim.alpha, 0.9)
    this.alpha = sim.alpha
    this.onReady?.()
    this.onFrame?.()
    this.startLocalLoop()
  }

  private startLocalLoop(): void {
    if (this.localRaf !== 0 || !this.sim) return
    const run = (): void => {
      this.localRaf = 0
      const sim = this.sim
      if (!sim) return
      if (sim.alpha <= ALPHA_FLOOR) {
        sim.alpha = 0
        this.alpha = 0
        this.onFrame?.()
        return
      }
      const maxTicks = sim.nodes.length < 500 ? 2 : 6
      const startedAt = performance.now()
      let ticks = 0
      while (sim.alpha > ALPHA_FLOOR && ticks < maxTicks && performance.now() - startedAt < LOCAL_FRAME_BUDGET_MS) {
        sim.tick()
        ticks += 1
      }
      this.alpha = sim.alpha
      this.onFrame?.()
      this.localRaf = requestAnimationFrame(run)
    }
    this.localRaf = requestAnimationFrame(run)
  }

  private stopLocalLoop(): void {
    if (this.localRaf !== 0) {
      cancelAnimationFrame(this.localRaf)
      this.localRaf = 0
    }
  }
}

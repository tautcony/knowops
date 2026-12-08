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

export interface LayoutBuildSpec {
  nodes: LayoutNodeInput[]
  edges: LayoutEdgeInput[]
  width: number
  height: number
  previous?: Map<string, { x: number; y: number }>
  preTicks: number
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
  private worker: Worker | null = null
  private workerFailed = false
  private workerReady = false
  private localRaf = 0
  private paceRaf = 0

  constructor() {
    this.worker = createLayoutWorker()
    if (this.worker) {
      this.worker.onmessage = (event: MessageEvent) => this.applyFrame(event.data as WorkerFrameMessage)
      this.worker.onerror = () => this.abandonWorker()
    }
  }

  build(spec: LayoutBuildSpec): void {
    this.stopLocalLoop()
    this.stopPacing()
    this.workerReady = false
    // The seed layout is built locally as well: it gives the canvas usable
    // positions (and a stable node order) before the worker's first frame.
    const sim = new ForceLayout(spec.nodes, spec.edges, spec.width, spec.height, spec.previous)
    this.sim = sim
    this.nodes = sim.nodes
    this.nodeById.clear()
    this.indexById.clear()
    for (let i = 0; i < sim.nodes.length; i += 1) {
      const node = sim.nodes[i]
      this.nodeById.set(node.id, node)
      this.indexById.set(node.id, i)
    }
    this.alpha = sim.alpha

    if (this.worker) {
      this.worker.postMessage({
        t: 'build',
        nodes: spec.nodes,
        edges: spec.edges,
        width: spec.width,
        height: spec.height,
        previous: spec.previous ?? null,
        preTicks: spec.preTicks,
      })
      return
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
    this.stopPacing()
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
    const nodes = this.nodes
    const positions = data.pos
    const count = Math.min(nodes.length, positions.length >> 1)
    for (let i = 0; i < count; i += 1) {
      const node = nodes[i]
      node.x = positions[i * 2]
      node.y = positions[i * 2 + 1]
    }
    this.alpha = data.alpha
    if (data.ready) {
      this.workerReady = true
      this.onReady?.()
    }
    this.onFrame?.()
    this.schedulePace()
  }

  /**
   * Ask the worker for its next slice on the next displayed frame. Pacing from
   * the paint clock keeps the worker at one slice per frame, so it never queues
   * frames the canvas has no chance to show.
   */
  private schedulePace(): void {
    if (this.paceRaf !== 0 || !this.worker || this.workerFailed) return
    if (!this.workerReady || this.alpha <= ALPHA_FLOOR) return
    this.paceRaf = requestAnimationFrame(() => {
      this.paceRaf = 0
      this.worker?.postMessage({ t: 'pace' })
    })
  }

  private stopPacing(): void {
    if (this.paceRaf !== 0) {
      cancelAnimationFrame(this.paceRaf)
      this.paceRaf = 0
    }
  }

  /** Worker crashed or could not be spawned: continue on the main thread. */
  private abandonWorker(): void {
    if (this.workerFailed) return
    this.workerFailed = true
    this.stopPacing()
    if (this.worker) {
      this.worker.onmessage = null
      this.worker.onerror = null
      this.worker.terminate()
      this.worker = null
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

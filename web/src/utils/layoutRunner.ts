/**
 * Layout runner: a thin facade over either the force-layout Web Worker or an
 * inline simulation when workers are unavailable.
 *
 * The canvas only depends on this interface: it reads node positions from
 * `nodes`, pins nodes while dragging and gets a callback whenever a new frame
 * of positions is available. Both transports feed the same mirror array, so the
 * drawing and hit-testing code has a single code path.
 */
import { ForceLayout, type CompactLayoutSpec, type SimNode } from './forceLayout.ts'
import { createLayout, presettleTicks } from './multilevel.ts'
import { layoutNow, layoutStage, layoutTraceReset } from './layoutTrace.ts'

/**
 * Compact build request: node ids plus typed arrays for the numeric fields.
 * At 10000 nodes / 54000 edges a per-object payload costs more to clone across
 * the worker boundary than the whole first physics slice, so the graph travels
 * as indices and is consumed directly by `ForceLayout.fromCompact`.
 */
export interface LayoutBuildSpec extends CompactLayoutSpec {
  /** x,y pairs per node; NaN marks a node without a previous position. */
  previous?: Float32Array
  preTicks: number
}

export interface LayoutState {
  settling: boolean
  paused: boolean
  alpha: number
}

export interface LayoutRunner {
  readonly nodes: SimNode[]
  readonly nodeById: Map<string, SimNode>
  readonly indexById: Map<string, number>
  readonly alpha: number
  readonly settling: boolean
  readonly paused: boolean
  onFrame: (() => void) | null
  onReady: (() => void) | null
  onStateChange: ((state: LayoutState) => void) | null
  build(spec: LayoutBuildSpec): void
  setSize(width: number, height: number): void
  reheat(value: number): void
  pin(id: string, x: number, y: number): void
  unpin(id?: string): void
  pause(): void
  resume(): void
  dispose(): void
}

interface WorkerFrameMessage {
  t: 'frame'
  gen: number
  alpha: number
  ready: boolean
  /** Ticks run since the build started; used by the progress trace. */
  ticks?: number
  pos: Float32Array
}

const LOCAL_FRAME_BUDGET_MS = 8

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
  settling = false
  paused = false
  onFrame: (() => void) | null = null
  onReady: (() => void) | null = null
  onStateChange: ((state: LayoutState) => void) | null = null

  private sim: ForceLayout | null = null
  private spec: LayoutBuildSpec | null = null
  private worker: Worker | null = null
  private workerFailed = false
  private localRaf = 0
  /** Build id of the layout in flight; a frame from an earlier build is stale
   * and is dropped. */
  private generation = 0
  private ackRaf = 0
  private pinnedId: string | null = null
  private pinnedIdx = -1
  // Progress tracing (console): stages, first frame, settle and wake totals.
  private buildStartedAt = 0
  private settleTicks = 0
  private firstFrameLogged = false
  private wakeStartedAt = 0
  private wakeTicks = 0

  constructor() {
    this.worker = createLayoutWorker()
    if (this.worker) {
      this.worker.onmessage = (event: MessageEvent) => this.applyFrame(event.data as WorkerFrameMessage)
      this.worker.onerror = () => this.abandonWorker()
    }
  }

  build(spec: LayoutBuildSpec): void {
    layoutTraceReset()
    // Multilevel builds arrive already arranged: cap the warm-up so the first
    // frame is not held back by six full-size ticks.
    const preTicks = presettleTicks(spec)
    this.buildStartedAt = layoutNow()
    this.settleTicks = 0
    this.firstFrameLogged = false
    this.wakeStartedAt = 0
    this.wakeTicks = 0
    layoutStage('build requested', {
      nodes: spec.ids.length,
      edges: spec.edgeSrc.length,
      preTicks,
      initialAlpha: +(spec.initialAlpha ?? 1).toFixed(3),
      lastFrame: spec.previous ? 'previous' : 'seed',
    })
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
    for (let i = 0; i < count; i += 1) {
      const x = previous ? previous[i * 2] : NaN
      nodes[i] = {
        id: ids[i],
        radius: spec.radius[i],
        degree: spec.degree[i],
        x: Number.isNaN(x) ? halfWidth : x,
        y: Number.isNaN(x) ? halfHeight : previous![i * 2 + 1],
        vx: 0,
        vy: 0,
      }
    }
    this.syncNodeIndices(nodes)
    this.pinnedId = null
    this.pinnedIdx = -1
    this.paused = false
    const initAlpha = count > 0 ? Math.max(0, Math.min(1, spec.initialAlpha ?? 1)) : 0
    this.alpha = initAlpha
    this.settling = count > 0 && initAlpha > 0
    this.emitState()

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
        preTicks,
        initialAlpha: spec.initialAlpha,
        clusterId: spec.clusterId,
        clusterCount: spec.clusterCount,
      })
      return
    }

    // No worker: run the layout on this thread instead.
    const sim = this.initLocalSim(spec)
    const settleAt = layoutNow()
    sim.settle(preTicks)
    layoutStage(
      'presettle done',
      { ticks: preTicks, alpha: +sim.alpha.toFixed(4), nodes: sim.nodeCount },
      settleAt,
    )
    sim.syncNodes()
    this.alpha = sim.alpha
    this.settling = sim.alpha > 0
    this.emitState()
    this.onReady?.()
    this.firstFrameLogged = true
    layoutStage('first frame', { nodes: sim.nodeCount, alpha: +sim.alpha.toFixed(4) }, this.buildStartedAt)
    this.onFrame?.()
    if (sim.alpha > 0) this.startLocalLoop()
  }

  private syncNodeIndices(nodes: SimNode[]): void {
    this.nodes = nodes
    this.nodeById.clear()
    this.indexById.clear()
    for (let i = 0; i < nodes.length; i += 1) {
      const node = nodes[i]
      this.nodeById.set(node.id, node)
      this.indexById.set(node.id, i)
    }
  }

  private initLocalSim(spec: LayoutBuildSpec): ForceLayout {
    const sim = createLayout(spec)
    this.sim = sim
    this.syncNodeIndices(sim.nodes)
    return sim
  }

  setSize(width: number, height: number): void {
    this.sim?.setSize(width, height)
    this.worker?.postMessage({ t: 'size', width, height })
  }

  reheat(value = 0.55): void {
    this.paused = false
    this.sim?.reheat(value)
    this.alpha = Math.max(this.alpha, value)
    this.settling = this.nodes.length > 0 && this.alpha > 0
    this.emitState()
    if (this.worker) this.worker.postMessage({ t: 'reheat', value })
    else this.startLocalLoop()
  }

  pin(id: string, x: number, y: number): void {
    const idx = this.indexById.get(id) ?? -1
    this.pinnedId = id
    this.pinnedIdx = idx
    if (idx >= 0) {
      const node = this.nodes[idx]
      if (node) {
        node.x = x
        node.y = y
        node.vx = 0
        node.vy = 0
      }
      const woke = this.sim?.pin(idx, x, y) ?? false
      if (!this.worker && woke && this.sim && (this.sim.alpha > 0 || this.sim.wakeActive)) {
        this.startLocalLoop()
      }
    }
    this.worker?.postMessage({ t: 'pin', id, x, y })
  }

  unpin(id?: string): void {
    if (id !== undefined && this.pinnedId !== id) return
    const idx = this.pinnedIdx
    this.pinnedId = null
    this.pinnedIdx = -1
    if (idx >= 0) {
      const woke = this.sim?.unpin(idx) ?? false
      if (!this.worker && woke && this.sim && this.sim.alpha <= 0 && this.sim.wakeActive) {
        this.startLocalLoop()
      }
    }
    this.worker?.postMessage({ t: 'unpin', id })
  }

  pause(): void {
    if (!this.settling || this.paused) return
    this.paused = true
    this.stopLocalLoop()
    this.worker?.postMessage({ t: 'pause' })
    this.emitState()
  }

  resume(): void {
    if (!this.settling || !this.paused) return
    this.paused = false
    if (this.worker) {
      this.worker.postMessage({ t: 'resume' })
    } else {
      this.startLocalLoop()
    }
    this.emitState()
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
    this.pinnedId = null
    this.pinnedIdx = -1
    this.settling = false
    this.paused = false
    this.alpha = 0
    this.onStateChange = null
  }

  private emitState(): void {
    this.onStateChange?.({ settling: this.settling, paused: this.paused, alpha: this.alpha })
  }

  private applyFrame(data: WorkerFrameMessage): void {
    if (!data || data.t !== 'frame' || !data.pos) return
    if (data.gen !== this.generation) return
    const nodes = this.nodes
    const positions = data.pos
    const count = Math.min(nodes.length, positions.length >> 1)
    const pinnedIdx = this.pinnedIdx
    for (let i = 0; i < count; i += 1) {
      if (i === pinnedIdx) continue
      const node = nodes[i]
      node.x = positions[i * 2]
      node.y = positions[i * 2 + 1]
    }
    this.alpha = data.alpha
    this.settling = data.alpha > 0
    if (!this.settling) this.paused = false
    this.emitState()
    if (data.ready && !this.firstFrameLogged) {
      this.firstFrameLogged = true
      layoutStage(
        'first frame',
        { path: 'worker', ticks: data.ticks ?? 0, alpha: +data.alpha.toFixed(4), nodes: count },
        this.buildStartedAt,
      )
    }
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
      this.initLocalSim(this.spec)
    }
    const sim = this.sim
    if (!sim) return
    sim.alpha = Math.max(sim.alpha, 0.9)
    this.alpha = sim.alpha
    this.settling = sim.alpha > 0
    this.paused = false
    this.emitState()
    this.onReady?.()
    this.onFrame?.()
    this.startLocalLoop()
  }

  private startLocalLoop(): void {
    if (this.localRaf !== 0 || !this.sim || this.paused) return
    const run = (): void => {
      this.localRaf = 0
      const sim = this.sim
      if (!sim || this.paused) return
      if (sim.alpha <= 0) {
        if (sim.wakeActive) {
          if (this.wakeStartedAt === 0) {
            this.wakeStartedAt = layoutNow()
            this.wakeTicks = 0
            layoutStage('wake start', { awake: sim.awakeCount(), pinned: this.pinnedId !== null })
          }
          const startedAt = performance.now()
          let ticks = 0
          while (sim.wakeActive && ticks < 3 && performance.now() - startedAt < LOCAL_FRAME_BUDGET_MS) {
            sim.wakeTick()
            ticks += 1
          }
          this.wakeTicks += ticks
          if (!this.firstFrameLogged) {
            this.firstFrameLogged = true
            layoutStage('first frame', { nodes: sim.nodeCount, alpha: 0 }, this.buildStartedAt)
          }
          sim.syncNodes()
          this.onFrame?.()
          if (sim.wakeActive && !this.paused) {
            this.localRaf = requestAnimationFrame(run)
          } else if (this.wakeStartedAt !== 0) {
            layoutStage(
              'wake end',
              { ticks: this.wakeTicks, awake: sim.awakeCount(), nodes: sim.nodeCount },
              this.wakeStartedAt,
            )
            this.wakeStartedAt = 0
          }
          return
        }
        sim.alpha = 0
        this.alpha = 0
        this.settling = false
        this.paused = false
        this.emitState()
        this.onFrame?.()
        layoutStage(
          'settled',
          { ticks: this.settleTicks, nodes: sim.nodeCount },
          this.buildStartedAt,
        )
        return
      }
      const maxTicks = sim.nodeCount < 500 ? 2 : 6
      const startedAt = performance.now()
      let ticks = 0
      while (sim.alpha > 0 && ticks < maxTicks && performance.now() - startedAt < LOCAL_FRAME_BUDGET_MS) {
        sim.tick()
        ticks += 1
      }
      this.settleTicks += ticks
      if (sim.alpha <= 0) {
        layoutStage(
          'settled',
          { ticks: this.settleTicks, nodes: sim.nodeCount, backend: sim.repulsionBackend },
          this.buildStartedAt,
        )
      }
      if (!this.firstFrameLogged) {
        this.firstFrameLogged = true
        layoutStage('first frame', { nodes: sim.nodeCount, alpha: +sim.alpha.toFixed(4) }, this.buildStartedAt)
      }
      sim.syncNodes()
      this.alpha = sim.alpha
      this.settling = sim.alpha > 0
      if (!this.settling) this.paused = false
      this.emitState()
      this.onFrame?.()
      if (sim.alpha > 0 && !this.paused) {
        this.localRaf = requestAnimationFrame(run)
      }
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

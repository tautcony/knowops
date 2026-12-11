import { HASH_STACK_SIZE, MAX_HASH_GRID_SIDE, type HashRepulsionBuffers, type ParallelRepulsion } from '../utils/hashRepulsion'
import { layoutStage } from '../utils/layoutTrace'
import {
  EPOCH,
  NEXT_NODE,
  REMAINING,
  runSharedRepulsion,
  shareRepulsionTask,
  type SharedRepulsion,
} from '../utils/sharedRepulsion'

const PARALLEL_MIN_NODES = 4500
const MAX_LANES = 8
const TICK_TIMEOUT_MS = 1000
const START_TIMEOUT_MS = 500
const COORDINATE_FIELDS = ['xs', 'ys', 'vxs', 'vys', 'masses', 'grid', 'levelStart', 'levelSizeSq',
  'cellStart', 'cellNodes'] as const
const ADAPTIVE_FIELDS = ['refX', 'refY', 'cacheFx', 'cacheFy', 'age'] as const

function allocateShared(capacity: number, lanes: number): SharedRepulsion {
  const doubles = (n: number) => new Float64Array(new SharedArrayBuffer(n * Float64Array.BYTES_PER_ELEMENT))
  const floats = (n: number) => new Float32Array(new SharedArrayBuffer(n * Float32Array.BYTES_PER_ELEMENT))
  const ints = (n: number) => new Int32Array(new SharedArrayBuffer(n * Int32Array.BYTES_PER_ELEMENT))
  const cells = MAX_HASH_GRID_SIDE * MAX_HASH_GRID_SIDE
  const gridCells = (cells * 4 - 1) / 3
  const levels = Math.log2(MAX_HASH_GRID_SIDE)
  return {
    buffers: {
      xs: doubles(capacity), ys: doubles(capacity), vxs: doubles(capacity), vys: doubles(capacity),
      masses: floats(capacity), grid: floats(gridCells * 4), levelStart: ints(levels + 2), levelSizeSq: doubles(levels + 1),
      cellStart: ints(cells + 1), cellNodes: ints(capacity),
      cacheFx: doubles(capacity), cacheFy: doubles(capacity), refX: doubles(capacity), refY: doubles(capacity),
      age: ints(capacity),
    },
    control: ints(3),
    counts: ints(5),
    forces: doubles(5),
    workMs: doubles(lanes),
  }
}

export class HashRepulsionPool {
  readonly capacity: number
  readonly ready?: Promise<void>
  private workers: Worker[] = []
  private shared: SharedRepulsion | null = null
  private stack = new Int32Array(HASH_STACK_SIZE)
  private levelOf = new Int32Array(HASH_STACK_SIZE)
  private startTimer?: ReturnType<typeof setTimeout>
  private finishStarting?: () => void

  constructor(capacity: number) {
    this.capacity = capacity
    if (!globalThis.crossOriginIsolated || capacity < PARALLEL_MIN_NODES) return
    const lanes = Math.min(MAX_LANES, navigator.hardwareConcurrency - 1)
    if (lanes < 2) return
    try {
      const shared = allocateShared(capacity, lanes)
      let readyCount = 0
      // A dedicated worker must finish its startup tasks before its owner can
      // wait on the shared counter without servicing the JS event loop.
      this.ready = new Promise((resolve) => {
        this.finishStarting = resolve
        this.startTimer = setTimeout(() => {
          layoutStage('repulsion pool startup timed out', { nodes: capacity })
          this.dispose()
        }, START_TIMEOUT_MS)
      })
      for (let lane = 1; lane < lanes; lane += 1) {
        const worker = new Worker(new URL('./hashRepulsion.worker.ts', import.meta.url), { type: 'module' })
        this.workers.push(worker)
        worker.onerror = (event) => {
          event.preventDefault()
          layoutStage('repulsion worker failed', { message: event.message })
          this.dispose()
        }
        worker.onmessage = (event) => {
          if (event.data !== 'ready') return
          readyCount += 1
          if (readyCount !== lanes - 1) return
          this.shared = shared
          this.endStartup()
          layoutStage('repulsion pool ready', { nodes: capacity, lanes })
        }
        worker.postMessage({ shared, lane })
      }
    } catch (error) {
      layoutStage('repulsion pool unavailable', { message: String(error) })
      this.dispose()
    }
  }

  readonly run: ParallelRepulsion = (task, buffers) => {
    const shared = this.shared
    const { nodeCount, period } = task
    if (!shared || nodeCount < PARALLEL_MIN_NODES) return
    const startedAt = performance.now()
    const { control, buffers: target, workMs } = shared
    for (const key of COORDINATE_FIELDS) target[key].set(buffers[key])
    if (period > 1) {
      for (const key of ADAPTIVE_FIELDS) target[key].set(buffers[key])
    }
    shareRepulsionTask(shared, task)
    Atomics.store(control, NEXT_NODE, 0)
    Atomics.store(control, REMAINING, this.workers.length)
    Atomics.add(control, EPOCH, 1)
    Atomics.notify(control, EPOCH)
    runSharedRepulsion(shared, 0, this.stack, this.levelOf)
    for (let remaining = Atomics.load(control, REMAINING); remaining > 0;
      remaining = Atomics.load(control, REMAINING)) {
      if (Atomics.wait(control, REMAINING, remaining, TICK_TIMEOUT_MS) === 'timed-out') {
        layoutStage('repulsion pool timed out', { nodes: nodeCount })
        this.dispose()
        return { completed: false, serialTimeAdjustment: startedAt - performance.now() }
      }
    }

    this.copyRange(target, buffers, nodeCount, period > 1)
    // Estimate the serial cost for the existing coarse-level iteration planner.
    const workerWorkMs = workMs.reduce((sum, time) => sum + time, 0)
    return { completed: true, serialTimeAdjustment: Math.max(0, workerWorkMs - (performance.now() - startedAt)) }
  }

  private copyRange(source: HashRepulsionBuffers, target: HashRepulsionBuffers, n: number, adaptive: boolean): void {
    target.vxs.set(source.vxs.subarray(0, n))
    target.vys.set(source.vys.subarray(0, n))
    if (adaptive) {
      for (const key of ADAPTIVE_FIELDS) target[key].set(source[key].subarray(0, n))
    }
  }

  private endStartup(): void {
    clearTimeout(this.startTimer)
    this.finishStarting?.()
    this.finishStarting = undefined
  }

  dispose(): void {
    this.endStartup()
    for (const worker of this.workers) {
      worker.onmessage = null
      worker.onerror = null
      worker.terminate()
    }
    this.workers = []
    this.shared = null
  }
}

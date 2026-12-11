export interface HashRepulsionBuffers {
  xs: Float64Array
  ys: Float64Array
  vxs: Float64Array
  vys: Float64Array
  masses: Float32Array
  grid: Float32Array
  levelStart: Int32Array
  levelSizeSq: Float64Array
  cellStart: Int32Array
  cellNodes: Int32Array
  cacheFx: Float64Array
  cacheFy: Float64Array
  refX: Float64Array
  refY: Float64Array
  age: Int32Array
}

export interface HashRepulsionTask {
  nodeCount: number
  levels: number
  pinned: number
  period: number
  fresh: boolean
  maxDriftSq: number
  repulsion: number
  thetaSq: number
  rxAlpha: number
  ryAlpha: number
}

interface RepulsionResult {
  completed: boolean
  /** Estimates serial work and excludes time waiting on a failed pool. */
  serialTimeAdjustment: number
}

export type ParallelRepulsion = (task: HashRepulsionTask, buffers: HashRepulsionBuffers) => RepulsionResult | undefined

/** Each range reads the same grid and updates only its own nodes. */
export function repelHashRange(
  task: HashRepulsionTask,
  buffers: HashRepulsionBuffers,
  stack: Int32Array,
  levelOf: Int32Array,
  start: number,
  end: number,
): void {
  const { xs, ys, vxs, vys, masses, grid, levelStart, levelSizeSq, cellStart, cellNodes,
    cacheFx, cacheFy, refX, refY, age } = buffers
  const { levels, pinned, period, fresh, maxDriftSq, repulsion, thetaSq, rxAlpha, ryAlpha } = task
  const adaptive = period > 1
  const finest = levelStart[levels]

  for (let i = start; i < end; i += 1) {
    if (i === pinned) continue
    const ax = xs[i]
    const ay = ys[i]
    if (adaptive && !fresh) {
      const a = age[i] + 1
      const ddx = ax - refX[i]
      const ddy = ay - refY[i]
      if (a < period && ddx * ddx + ddy * ddy <= maxDriftSq) {
        age[i] = a
        vxs[i] -= cacheFx[i] * rxAlpha
        vys[i] -= cacheFy[i] * ryAlpha
        continue
      }
    }
    let fx = 0
    let fy = 0
    let top = 1
    stack[0] = 0
    levelOf[0] = 0
    while (top > 0) {
      top -= 1
      const cell = stack[top]
      const level = levelOf[top]
      const base = cell * 4
      const mass = grid[base]
      if (mass === 0) continue
      if (level === levels) {
        const local = cell - finest
        const from = cellStart[local]
        const to = cellStart[local + 1]
        for (let k = from; k < to; k += 1) {
          const j = cellNodes[k]
          if (j === i) continue
          const ex = xs[j] - ax
          const ey = ys[j] - ay
          let e2 = ex * ex + ey * ey
          if (e2 < 1) e2 = 1
          const eScale = Math.min(110, (repulsion * masses[j]) / e2) / Math.sqrt(e2)
          fx += ex * eScale
          fy += ey * eScale
        }
        continue
      }
      const dx = grid[base + 1] - ax
      const dy = grid[base + 2] - ay
      let d2 = dx * dx + dy * dy
      if (d2 < 1) d2 = 1
      if (levelSizeSq[level] < thetaSq * d2) {
        const scale = Math.min(110, (repulsion * mass) / d2) / Math.sqrt(d2)
        fx += dx * scale
        fy += dy * scale
      } else {
        const local = cell - levelStart[level]
        const x = local & ((1 << level) - 1)
        const row = 1 << (level + 1)
        const child = levelStart[level + 1] + (local << 2) - (x << 1)
        const nextLevel = level + 1
        stack[top] = child
        levelOf[top++] = nextLevel
        stack[top] = child + 1
        levelOf[top++] = nextLevel
        stack[top] = child + row
        levelOf[top++] = nextLevel
        stack[top] = child + row + 1
        levelOf[top++] = nextLevel
      }
    }
    vxs[i] -= fx * rxAlpha
    vys[i] -= fy * ryAlpha
    if (adaptive) {
      cacheFx[i] = fx
      cacheFy[i] = fy
      refX[i] = ax
      refY[i] = ay
      age[i] = fresh ? i % period : 0
    }
  }
}
export const MAX_HASH_GRID_SIDE = 256
export const HASH_STACK_SIZE = 1 + 3 * Math.log2(MAX_HASH_GRID_SIDE)


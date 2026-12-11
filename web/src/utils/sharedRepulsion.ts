import { repelHashRange, type HashRepulsionBuffers, type HashRepulsionTask } from './hashRepulsion.ts'

export const EPOCH = 0
export const NEXT_NODE = 1
export const REMAINING = 2

export interface SharedRepulsion {
  buffers: HashRepulsionBuffers
  control: Int32Array
  counts: Int32Array
  forces: Float64Array
  workMs: Float64Array
}

export function shareRepulsionTask(shared: SharedRepulsion, task: HashRepulsionTask): void {
  shared.counts.set([task.nodeCount, task.levels, task.pinned, task.period, Number(task.fresh)])
  shared.forces.set([task.maxDriftSq, task.repulsion, task.thetaSq, task.rxAlpha, task.ryAlpha])
}

/** Ranges are assigned dynamically because dense regions cost more to query. */
export function runSharedRepulsion(
  shared: SharedRepulsion,
  lane: number,
  stack: Int32Array,
  levelOf: Int32Array,
): void {
  const { buffers, control, counts, forces, workMs } = shared
  const [nodeCount, levels, pinned, period, fresh] = counts
  const [maxDriftSq, repulsion, thetaSq, rxAlpha, ryAlpha] = forces
  const task = { nodeCount, levels, pinned, period, fresh: fresh !== 0, maxDriftSq, repulsion, thetaSq, rxAlpha, ryAlpha }
  const chunkSize = 256
  let elapsed = 0
  for (;;) {
    const start = Atomics.add(control, NEXT_NODE, chunkSize)
    if (start >= nodeCount) break
    const startedAt = performance.now()
    repelHashRange(task, buffers, stack, levelOf, start, Math.min(nodeCount, start + chunkSize))
    elapsed += performance.now() - startedAt
  }
  workMs[lane] = elapsed
}

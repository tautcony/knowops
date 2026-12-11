import { HASH_STACK_SIZE } from '../utils/hashRepulsion'
import { EPOCH, REMAINING, runSharedRepulsion, type SharedRepulsion } from '../utils/sharedRepulsion'

const scope = self as unknown as {
  onmessage: ((event: MessageEvent) => void) | null
  postMessage: (message: string) => void
}

scope.onmessage = (event: MessageEvent<{ shared: SharedRepulsion; lane: number }>) => {
  const { shared, lane } = event.data
  const { control } = shared
  const stack = new Int32Array(HASH_STACK_SIZE)
  const levelOf = new Int32Array(HASH_STACK_SIZE)
  let epoch = 0
  scope.postMessage('ready')
  // The owner terminates the helper when replacing or disposing the pool.
  for (;;) {
    Atomics.wait(control, EPOCH, epoch)
    epoch = Atomics.load(control, EPOCH)
    runSharedRepulsion(shared, lane, stack, levelOf)
    if (Atomics.sub(control, REMAINING, 1) === 1) Atomics.notify(control, REMAINING)
  }
}

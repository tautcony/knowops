## Context

The layout Worker already owns the simulation. A tick reads the spatial grid for repulsion, then applies springs, integrates positions and projects collisions. The repulsion calculation for one node reads the same grid as its peers and writes only that node's force and cache entries.

## Decisions

- Run the same repulsion kernel serially or over disjoint index ranges. The layout Worker waits for the ranges to complete before applying the remaining phases. Keep the original accumulation order within each node.
- Share each tick's inputs and outputs within the Worker pool. Use the serial kernel where the browser does not support the required shared memory, and after a pool failure.
- Base the coarse iteration budget on an estimate of serial work so changing parallel throughput does not retune the layout as if the graph had become cheaper.
- Enable cross-origin isolation for the loopback SPA and its worker assets. Keep token-mode behavior and its serial path available.

## Validation

Compare serial and parallel node positions and velocities at equal tick counts. Measure the user-visible first draw and settle in a production Chrome build with the Spring AI graph fully loaded.

On the reference Mac, the 33,462-node, 214,353-edge graph previously drew in 911–969 ms. After the changes, five complete reruns drew in 388–421 ms and settled in 6.13–6.20 seconds with 284 fine ticks. Selecting the full graph with a cold pool drew in 499.8 ms after the payload became available.

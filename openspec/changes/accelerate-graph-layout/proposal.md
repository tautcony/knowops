## Why

The 33k-node Spring AI graph takes about one second from a relayout click to its first drawn frame. The browser profile attributes most of the time to force calculations on the coarse levels.

## What Changes

- Divide spatial-hash repulsion across a bounded pool for large graphs and keep a serial path.
- Keep each node's force calculation, edge order, collision handling and first-frame warm-up intact.
- Avoid rebuilding unchanged canvas metadata and use an insertion-ordered table for coarse edge merges.

## Capabilities

### Modified Capabilities

- `web-management-ui`: Reduce the time to draw a freshly computed full-graph layout.

## Impact

The change affects the graph canvas, the layout workers, and the headers for serving the local Web UI. The acceptance benchmark compares the same full graph before and after the change, from click to first canvas draw, with a target of 500 ms.

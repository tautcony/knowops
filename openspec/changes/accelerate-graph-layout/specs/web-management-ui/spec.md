## ADDED Requirements

### Requirement: Responsive full-graph relayout

The graph view SHALL recompute the selected graph with the same force equations, collision passes and first-frame warm-up when the user requests a relayout.

#### Scenario: Layout with shared memory

- **GIVEN** a large graph in a supported local browser
- **WHEN** the user requests a relayout
- **THEN** independent per-node repulsion calculations MAY run concurrently and SHALL produce the same coordinates and velocities as serial execution for the same tick plan

#### Scenario: Layout without shared memory

- **WHEN** a browser cannot share memory with the layout workers
- **THEN** the graph SHALL continue to lay out using the serial simulation

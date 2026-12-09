/**
 * Minimal force-directed layout for the knowledge graph page.
 *
 * Kept dependency-free on purpose: the page must stay usable in the packaged
 * web build without pulling a full graph library into the bundle.
 */

export interface LayoutNodeInput {
  id: string
  radius: number
  degree?: number
}

export interface LayoutEdgeInput {
  source: string
  target: string
  weight: number
}

export interface CompactLayoutSpec {
  ids: string[]
  radius: Float32Array
  degree: Int32Array
  edgeSrc: Int32Array
  edgeDst: Int32Array
  edgeWeight: Float64Array
  width: number
  height: number
  /** x,y pairs per node; NaN marks a node without a previous position. */
  previous?: Float32Array | null
}

export interface SimNode extends LayoutNodeInput {
  degree: number
  x: number
  y: number
  vx: number
  vy: number
}

/**
 * Deterministic hash -> [0, 1).
 *
 * The seed position of a node is derived from its id, so a workspace always
 * lays out the same way across reloads while the nodes still start at
 * unrelated angles.
 */
function hashUnit(seed: string): number {
  let h = 2166136261
  for (let i = 0; i < seed.length; i += 1) {
    h ^= seed.charCodeAt(i)
    h = Math.imul(h, 16777619)
  }
  h ^= h >>> 15
  h = Math.imul(h, 2246822507)
  h ^= h >>> 13
  return (h >>> 0) / 4294967296
}

export function nodeRadius(degree: number): number {
  return Math.min(17, 4.5 + Math.sqrt(Math.max(degree, 0)) * 1.55)
}

const GRID_SIZE = 64

// Quadtree cell layout: origin, size, centre of mass, mass and single body at a
// fixed stride, so one cell occupies exactly one 64-byte cache line.
const Q_STRIDE = 8
const Q_X = 0
const Q_Y = 1
const Q_SIZE = 2
const Q_CX = 3
const Q_CY = 4
const Q_MASS = 5
const Q_BODY = 6

export class ForceLayout {
  nodes: SimNode[]
  width: number
  height: number
  alpha = 1

  // Endpoints and their static rest length / stiffness are resolved once, so a
  // tick walks flat arrays instead of hashing two node ids per edge.
  private edgeSrc: Int32Array
  private edgeDst: Int32Array
  private edgeRest: Float64Array
  private edgeStiff: Float64Array

  // Barnes-Hut quadtree stored as one flat buffer: a cell is an index, and its
  // fields sit at a fixed stride so a traversal step touches one cache line.
  // Children live in `qChild` (4 slots per cell). Rebuilding the tree every
  // tick therefore allocates nothing.
  private qCell = new Float64Array(0)
  private qChild = new Int32Array(0)
  private qCount = 0
  private readonly qStack = new Int32Array(256)

  // Collision buckets as a hash grid: `gridHead` is the bucket table, `gridNext`
  // chains the nodes of a bucket, and the cell coordinates are kept so a hash
  // collision never pairs nodes from different cells.
  private gridHead = new Int32Array(0)
  private gridNext = new Int32Array(0)
  private gridGx = new Int32Array(0)
  private gridGy = new Int32Array(0)

  private ellipseRatio(): number {
    const n = this.nodes.length
    if (n <= 120) return 1
    const aspect = Math.max(1.25, Math.min(2.4, this.width / Math.max(this.height, 1)))
    const t = Math.min(1, (n - 120) / 880)
    return 1 + (aspect - 1) * t * 0.9
  }

  constructor(
    nodes: LayoutNodeInput[],
    edges: LayoutEdgeInput[],
    width: number,
    height: number,
    previous?: Map<string, { x: number; y: number }>,
  ) {
    this.width = Math.max(width, 320)
    this.height = Math.max(height, 240)
    if (nodes.length === 0) {
      this.nodes = []
      this.edgeSrc = new Int32Array(0)
      this.edgeDst = new Int32Array(0)
      this.edgeRest = new Float64Array(0)
      this.edgeStiff = new Float64Array(0)
      return
    }

    const indexById = new Map<string, number>()
    for (let i = 0; i < nodes.length; i += 1) indexById.set(nodes[i].id, i)
    this.nodes = this.seedNodes(
      nodes.length,
      (i) => nodes[i].id,
      (i) => nodes[i].radius,
      (i) => nodes[i].degree ?? 0,
      (i) => previous?.get(nodes[i].id),
    )

    const pairs = edges.filter((edge) => edge.source !== edge.target)
    const src = new Int32Array(pairs.length)
    const dst = new Int32Array(pairs.length)
    const weights = new Float64Array(pairs.length)
    let count = 0
    for (const edge of pairs) {
      const si = indexById.get(edge.source)
      const ti = indexById.get(edge.target)
      if (si === undefined || ti === undefined) continue
      src[count] = si
      dst[count] = ti
      weights[count] = edge.weight
      count += 1
    }
    this.edgeSrc = src.subarray(0, count)
    this.edgeDst = dst.subarray(0, count)
    const tables = ForceLayout.buildSpringTable(this.nodes, this.edgeSrc, this.edgeDst, weights)
    this.edgeRest = tables.rest
    this.edgeStiff = tables.stiff
  }

  /**
   * Construct a layout directly from compact typed-array buffers without
   * allocating intermediate per-node/per-edge objects.
   */
  static fromCompact(spec: CompactLayoutSpec): ForceLayout {
    const sim = new ForceLayout([], [], spec.width, spec.height)
    const count = spec.ids.length
    if (count === 0) return sim

    const previous = spec.previous
    sim.nodes = sim.seedNodes(
      count,
      (i) => spec.ids[i],
      (i) => spec.radius[i],
      (i) => spec.degree[i],
      previous
        ? (i) => {
            const x = previous[i * 2]
            return Number.isNaN(x) ? undefined : { x, y: previous[i * 2 + 1] }
          }
        : () => undefined,
    )

    const edgeCount = spec.edgeSrc.length
    const src = new Int32Array(edgeCount)
    const dst = new Int32Array(edgeCount)
    const weights = new Float64Array(edgeCount)
    let kept = 0
    for (let e = 0; e < edgeCount; e += 1) {
      const si = spec.edgeSrc[e]
      const ti = spec.edgeDst[e]
      if (si < 0 || ti < 0 || si >= count || ti >= count || si === ti) continue
      src[kept] = si
      dst[kept] = ti
      weights[kept] = spec.edgeWeight[e]
      kept += 1
    }
    sim.edgeSrc = src.subarray(0, kept)
    sim.edgeDst = dst.subarray(0, kept)
    const tables = ForceLayout.buildSpringTable(sim.nodes, sim.edgeSrc, sim.edgeDst, weights)
    sim.edgeRest = tables.rest
    sim.edgeStiff = tables.stiff
    return sim
  }

  private seedNodes(
    count: number,
    idAt: (i: number) => string,
    radiusAt: (i: number) => number,
    degreeAt: (i: number) => number,
    prevAt: (i: number) => { x: number; y: number } | undefined,
  ): SimNode[] {
    const cx = this.width / 2
    const cy = this.height / 2
    const densityScale = count <= 160 ? 1 : Math.sqrt(count / 160)
    const base = Math.min(this.width, this.height) * 0.36 * densityScale

    const order = new Int32Array(count)
    for (let i = 0; i < count; i += 1) order[i] = i
    order.sort((a, b) => degreeAt(b) - degreeAt(a))
    const rankOf = new Int32Array(count)
    for (let rank = 0; rank < count; rank += 1) rankOf[order[rank]] = rank

    const aspect = Math.max(1.25, Math.min(2.4, this.width / Math.max(this.height, 1)))
    const scaleT = count <= 120 ? 0 : Math.min(1, (count - 120) / 880)
    const ex = 1 + (aspect - 1) * scaleT * 0.9
    const ey = 1 / Math.sqrt(ex)
    const total = Math.max(count, 1)

    const result: SimNode[] = new Array(count)
    for (let i = 0; i < count; i += 1) {
      const id = idAt(i)
      const degree = degreeAt(i)
      const prev = prevAt(i)
      const rank = rankOf[i]
      // Degree rank drives the radius so hubs start near the centre; the angle
      // comes from the node id, so the seed is a scattered cloud rather than a
      // regular spiral.
      const angle = hashUnit(id) * Math.PI * 2
      const radialJitter = (hashUnit(`${id}#r`) - 0.5) * 0.8
      const u = Math.min(1, Math.max(0.5 / total, (rank + 0.5 + radialJitter) / total))
      // A log-normal radial wobble gives the seed clumps and voids, so the
      // first painted frame reads as a simulation in motion instead of a
      // uniform disc with a hard rim.
      const wobble = Math.exp((hashUnit(`${id}#w`) - 0.5) * 0.7)
      const spread = base * Math.sqrt(u) * wobble
      result[i] = {
        id,
        radius: radiusAt(i),
        degree,
        x: prev?.x ?? cx + Math.cos(angle) * spread * ex,
        y: prev?.y ?? cy + Math.sin(angle) * spread * ey,
        vx: 0,
        vy: 0,
      }
    }
    return result
  }

  private static buildSpringTable(
    nodes: SimNode[],
    edgeSrc: Int32Array,
    edgeDst: Int32Array,
    weights: Float64Array,
  ): { rest: Float64Array; stiff: Float64Array } {
    // Spring length and stiffness depend only on the two endpoints, so they are
    // resolved once here instead of per tick per edge.
    const count = edgeSrc.length
    const restBase = nodes.length > 400 ? 84 : 56
    const rest = new Float64Array(count)
    const stiff = new Float64Array(count)
    for (let e = 0; e < count; e += 1) {
      const s = nodes[edgeSrc[e]]
      const t = nodes[edgeDst[e]]
      const minDeg = Math.min(s.degree, t.degree)
      const isPeripheral = minDeg <= 2
      rest[e] =
        (isPeripheral ? 42 : restBase) +
        12 * Math.log2(1 + Math.min(weights[e], 12)) +
        (s.radius + t.radius) * 1.25
      stiff[e] = isPeripheral ? 0.028 : 0.015 * Math.max(0.35, 1 / Math.sqrt(Math.max(1, minDeg * 0.3)))
    }
    return { rest, stiff }
  }

  reheat(value = 0.55): void {
    this.alpha = Math.max(this.alpha, value)
  }

  setSize(width: number, height: number): void {
    this.width = Math.max(width, 320)
    this.height = Math.max(height, 240)
  }

  settle(maxTicks = 180): void {
    const n = this.nodes.length
    const ticks = n > 2500 ? 60 : n > 1000 ? 90 : n > 400 ? 130 : maxTicks
    for (let i = 0; i < ticks && this.alpha > 0.03; i += 1) {
      this.tick()
    }
  }

  private applyRepulsionAndCollision(ideal: number, ex: number): void {
    const nodes = this.nodes
    const n = nodes.length
    const repulsion = ideal * ideal * 5.2
    const alpha = this.alpha
    const rxBoost = Math.pow(ex, 0.45)
    const ryBoost = 1 / Math.pow(ex, 0.25)
    const minGap = n > 400 ? 18 : 12

    if (n <= 180) {
      for (let i = 0; i < n; i += 1) {
        const a = nodes[i]
        for (let j = i + 1; j < n; j += 1) {
          const b = nodes[j]
          let dx = b.x - a.x
          let dy = b.y - a.y
          let d2 = dx * dx + dy * dy
          if (d2 < 0.01) {
            dx = (i % 7) - 3 + 0.5
            dy = (j % 11) - 5 + 0.5
            d2 = dx * dx + dy * dy
          }
          const d = Math.sqrt(d2)
          const degreeBoost = 1 + Math.min(1.2, (a.radius + b.radius - 10) * 0.04)
          const force = Math.min(68, (repulsion * degreeBoost) / d2)
          const ux = dx / d
          const uy = dy / d
          a.vx -= ux * force * alpha
          a.vy -= uy * force * alpha
          b.vx += ux * force * alpha
          b.vy += uy * force * alpha

          const minDist = a.radius + b.radius + 10
          if (d < minDist) {
            const push = ((minDist - d) / d) * 0.55 * alpha
            a.vx -= dx * push
            a.vy -= dy * push
            b.vx += dx * push
            b.vy += dy * push
          }
        }
      }
      return
    }

    const root = this.buildQuadtree()
    this.applyQuadtreeRepulsion(root, repulsion, alpha, rxBoost, ryBoost)
    this.applyCollisions(minGap, alpha)
  }

  private buildQuadtree(): number {
    const nodes = this.nodes
    const n = nodes.length
    let minX = Infinity
    let minY = Infinity
    let maxX = -Infinity
    let maxY = -Infinity
    for (let i = 0; i < n; i += 1) {
      const p = nodes[i]
      if (p.x < minX) minX = p.x
      if (p.y < minY) minY = p.y
      if (p.x > maxX) maxX = p.x
      if (p.y > maxY) maxY = p.y
    }
    const span = Math.max(maxX - minX, maxY - minY, 1) + 2

    const need = n * 3 + 256
    if (this.qCell.length < need * Q_STRIDE) {
      let capacity = Math.max(1024, this.qCell.length / Q_STRIDE)
      while (capacity < need) capacity *= 2
      this.qCell = new Float64Array(capacity * Q_STRIDE)
      this.qChild = new Int32Array(capacity * 4)
    }
    this.qCount = 0
    const root = this.createCell(minX - 1, minY - 1, span)
    for (let i = 0; i < n; i += 1) {
      this.insertBody(root, i, 0)
    }
    return root
  }

  private createCell(x: number, y: number, size: number): number {
    const cell = this.qCount
    this.qCount += 1
    const base = cell * Q_STRIDE
    const q = this.qCell
    q[base + Q_X] = x
    q[base + Q_Y] = y
    q[base + Q_SIZE] = size
    q[base + Q_CX] = 0
    q[base + Q_CY] = 0
    q[base + Q_MASS] = 0
    q[base + Q_BODY] = -1
    const c = cell * 4
    this.qChild[c] = -1
    this.qChild[c + 1] = -1
    this.qChild[c + 2] = -1
    this.qChild[c + 3] = -1
    return cell
  }

  private insertBody(cell: number, idx: number, depth: number): void {
    const q = this.qCell
    const base = cell * Q_STRIDE
    const p = this.nodes[idx]
    const w = 1 + Math.min(1.2, (p.radius - 5) * 0.08)
    if (q[base + Q_MASS] === 0) {
      q[base + Q_CX] = p.x
      q[base + Q_CY] = p.y
      q[base + Q_MASS] = w
      q[base + Q_BODY] = idx
      return
    }
    if (q[base + Q_BODY] >= 0 && depth < 16) {
      const oldIdx = q[base + Q_BODY]
      q[base + Q_BODY] = -1
      this.insertIntoChild(cell, oldIdx, depth + 1)
    }
    const mass = q[base + Q_MASS]
    const total = mass + w
    q[base + Q_CX] = (q[base + Q_CX] * mass + p.x * w) / total
    q[base + Q_CY] = (q[base + Q_CY] * mass + p.y * w) / total
    q[base + Q_MASS] = total
    if (depth < 16) {
      this.insertIntoChild(cell, idx, depth + 1)
    }
  }

  private insertIntoChild(cell: number, idx: number, depth: number): void {
    // The tree depth is capped, so the cell budget is only exhausted by
    // degenerate coordinates; keeping the centroid at the parent is a safe
    // approximation in that case.
    if (this.qCount >= this.qCell.length / Q_STRIDE) return
    const q = this.qCell
    const base = cell * Q_STRIDE
    const p = this.nodes[idx]
    const half = q[base + Q_SIZE] * 0.5
    const east = p.x >= q[base + Q_X] + half
    const south = p.y >= q[base + Q_Y] + half
    const slot = cell * 4 + (south ? 2 : 0) + (east ? 1 : 0)
    let child = this.qChild[slot]
    if (child < 0) {
      child = this.createCell(
        q[base + Q_X] + (east ? half : 0),
        q[base + Q_Y] + (south ? half : 0),
        half,
      )
      this.qChild[slot] = child
    }
    this.insertBody(child, idx, depth)
  }

  private applyQuadtreeRepulsion(root: number, repulsion: number, alpha: number, rxBoost: number, ryBoost: number): void {
    const nodes = this.nodes
    const n = nodes.length
    const q = this.qCell
    const child = this.qChild
    const thetaSq = 0.85 * 0.85
    const stack = this.qStack
    for (let i = 0; i < n; i += 1) {
      const a = nodes[i]
      let top = 0
      stack[top] = root
      top += 1
      while (top > 0) {
        top -= 1
        const cell = stack[top]
        const base = cell * Q_STRIDE
        const mass = q[base + Q_MASS]
        if (mass === 0 || q[base + Q_BODY] === i) continue
        const dx = q[base + Q_CX] - a.x
        const dy = q[base + Q_CY] - a.y
        const d2 = Math.max(dx * dx + dy * dy, 1)
        const c = cell * 4
        const size = q[base + Q_SIZE]
        const nw = child[c]
        const ne = child[c + 1]
        const sw = child[c + 2]
        const se = child[c + 3]
        const isLeaf = nw < 0 && ne < 0 && sw < 0 && se < 0
        if (isLeaf || size * size < thetaSq * d2) {
          const d = Math.sqrt(d2)
          const force = Math.min(110, (repulsion * mass) / d2)
          a.vx -= (dx / d) * force * rxBoost * alpha
          a.vy -= (dy / d) * force * ryBoost * alpha
        } else {
          if (nw >= 0) {
            stack[top] = nw
            top += 1
          }
          if (ne >= 0) {
            stack[top] = ne
            top += 1
          }
          if (sw >= 0) {
            stack[top] = sw
            top += 1
          }
          if (se >= 0) {
            stack[top] = se
            top += 1
          }
        }
      }
    }
  }

  private applyCollisions(minGap: number, alpha: number): void {
    const nodes = this.nodes
    const n = nodes.length
    if (this.gridNext.length < n) {
      this.gridNext = new Int32Array(n)
      this.gridGx = new Int32Array(n)
      this.gridGy = new Int32Array(n)
    }
    let buckets = 1
    while (buckets < n * 2) buckets <<= 1
    if (this.gridHead.length !== buckets) this.gridHead = new Int32Array(buckets)

    const head = this.gridHead
    const next = this.gridNext
    const gxOf = this.gridGx
    const gyOf = this.gridGy
    const mask = buckets - 1
    head.fill(-1)
    for (let i = 0; i < n; i += 1) {
      const p = nodes[i]
      const gx = Math.floor(p.x / GRID_SIZE)
      const gy = Math.floor(p.y / GRID_SIZE)
      gxOf[i] = gx
      gyOf[i] = gy
      const h = (Math.imul(gx, 73856093) ^ Math.imul(gy, 19349663)) & mask
      next[i] = head[h]
      head[h] = i
    }

    for (let i = 0; i < n; i += 1) {
      const a = nodes[i]
      const gx = gxOf[i]
      const gy = gyOf[i]
      for (let ox = -1; ox <= 1; ox += 1) {
        for (let oy = -1; oy <= 1; oy += 1) {
          const keyX = gx + ox
          const keyY = gy + oy
          const h = (Math.imul(keyX, 73856093) ^ Math.imul(keyY, 19349663)) & mask
          for (let j = head[h]; j >= 0; j = next[j]) {
            // Two different cells can hash to the same bucket, so the cell
            // coordinates are verified before a pair is treated as neighbours.
            if (j <= i || gxOf[j] !== keyX || gyOf[j] !== keyY) continue
            const b = nodes[j]
            let dx = b.x - a.x
            let dy = b.y - a.y
            let d2 = dx * dx + dy * dy
            if (d2 < 0.01) {
              dx = (i % 7) - 3 + 0.5
              dy = (j % 11) - 5 + 0.5
              d2 = dx * dx + dy * dy
            }
            const minDist = a.radius + b.radius + minGap
            if (d2 < minDist * minDist) {
              const d = Math.sqrt(d2)
              const push = ((minDist - d) / d) * 0.65 * alpha
              a.vx -= dx * push
              a.vy -= dy * push
              b.vx += dx * push
              b.vy += dy * push
            }
          }
        }
      }
    }
  }

  tick(): void {
    const nodes = this.nodes
    const n = nodes.length
    if (n === 0) {
      this.alpha = 0
      return
    }
    const cx = this.width / 2
    const cy = this.height / 2
    const ideal = Math.max(46, Math.sqrt((this.width * this.height) / n) * 0.85)
    const alpha = this.alpha
    const ex = this.ellipseRatio()

    this.applyRepulsionAndCollision(ideal, ex)

    const src = this.edgeSrc
    const dst = this.edgeDst
    const rest = this.edgeRest
    const stiff = this.edgeStiff
    for (let e = 0; e < src.length; e += 1) {
      const s = nodes[src[e]]
      const t = nodes[dst[e]]
      const dx = t.x - s.x
      const dy = t.y - s.y
      const d = Math.max(Math.sqrt(dx * dx + dy * dy), 0.01)
      const force = (d - rest[e]) * stiff[e] * alpha
      const ux = dx / d
      const uy = dy / d
      s.vx += ux * force
      s.vy += uy * force
      t.vx -= ux * force
      t.vy -= uy * force
    }

    const gxFactor = 1 / (ex * ex)
    const gyFactor = Math.min(1.4, Math.sqrt(ex))
    for (let i = 0; i < n; i += 1) {
      const node = nodes[i]
      const gravity = node.degree <= 1 ? 0.024 : 0.005
      node.vx += (cx - node.x) * gravity * gxFactor * alpha
      node.vy += (cy - node.y) * gravity * gyFactor * alpha

      node.vx *= 0.85
      node.vy *= 0.85
      const speed = Math.sqrt(node.vx * node.vx + node.vy * node.vy)
      if (speed > 14) {
        node.vx = (node.vx / speed) * 14
        node.vy = (node.vy / speed) * 14
      }
      node.x += node.vx
      node.y += node.vy
    }

    this.alpha *= 0.985
    if (this.alpha < 0.02) this.alpha = 0
  }

  bounds(): { minX: number; minY: number; maxX: number; maxY: number } {
    if (this.nodes.length === 0) {
      return { minX: 0, minY: 0, maxX: this.width, maxY: this.height }
    }
    let minX = Infinity
    let minY = Infinity
    let maxX = -Infinity
    let maxY = -Infinity
    for (const node of this.nodes) {
      minX = Math.min(minX, node.x - node.radius)
      minY = Math.min(minY, node.y - node.radius)
      maxX = Math.max(maxX, node.x + node.radius)
      maxY = Math.max(maxY, node.y + node.radius)
    }
    return { minX, minY, maxX, maxY }
  }
}

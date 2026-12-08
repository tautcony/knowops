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

export interface SimNode extends LayoutNodeInput {
  degree: number
  x: number
  y: number
  vx: number
  vy: number
}

const GOLDEN_ANGLE = Math.PI * (3 - Math.sqrt(5))

export function nodeRadius(degree: number): number {
  return Math.min(17, 4.5 + Math.sqrt(Math.max(degree, 0)) * 1.55)
}

export class ForceLayout {
  readonly nodes: SimNode[]
  private readonly edges: LayoutEdgeInput[]
  private readonly index = new Map<string, SimNode>()
  width: number
  height: number
  alpha = 1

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
    this.edges = edges.filter((edge) => edge.source !== edge.target)

    const cx = this.width / 2
    const cy = this.height / 2
    const densityScale = nodes.length <= 160 ? 1 : Math.sqrt(nodes.length / 160)
    const base = Math.min(this.width, this.height) * 0.36 * densityScale
    const sorted = [...nodes].sort((a, b) => (b.degree ?? 0) - (a.degree ?? 0))
    const orderMap = new Map(sorted.map((n, idx) => [n.id, idx]))
    const aspect = Math.max(1.25, Math.min(2.4, this.width / Math.max(this.height, 1)))
    const scaleT = nodes.length <= 120 ? 0 : Math.min(1, (nodes.length - 120) / 880)
    const ex = 1 + (aspect - 1) * scaleT * 0.9
    const ey = 1 / Math.sqrt(ex)

    this.nodes = nodes.map((node, i) => {
      const prev = previous?.get(node.id)
      const rank = orderMap.get(node.id) ?? i
      const angle = rank * GOLDEN_ANGLE
      const spread = base * Math.sqrt((rank + 1) / Math.max(nodes.length, 1))
      const x = prev?.x ?? cx + Math.cos(angle) * spread * ex
      const y = prev?.y ?? cy + Math.sin(angle) * spread * ey
      const sim: SimNode = { ...node, degree: node.degree ?? 0, x, y, vx: 0, vy: 0 }
      this.index.set(node.id, sim)
      return sim
    })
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

    // Barnes-Hut quadtree for O(N log N) long-range repulsion.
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
    interface QuadCell {
      x: number
      y: number
      size: number
      cx: number
      cy: number
      mass: number
      body: number
      nw: QuadCell | null
      ne: QuadCell | null
      sw: QuadCell | null
      se: QuadCell | null
    }
    const makeCell = (x: number, y: number, size: number): QuadCell => ({
      x,
      y,
      size,
      cx: 0,
      cy: 0,
      mass: 0,
      body: -1,
      nw: null,
      ne: null,
      sw: null,
      se: null,
    })
    const root = makeCell(minX - 1, minY - 1, span)
    const insertBody = (cell: QuadCell, idx: number, depth: number): void => {
      const p = nodes[idx]
      const w = 1 + Math.min(1.2, (p.radius - 5) * 0.08)
      if (cell.mass === 0) {
        cell.cx = p.x
        cell.cy = p.y
        cell.mass = w
        cell.body = idx
        return
      }
      if (cell.body >= 0 && depth < 16) {
        const oldIdx = cell.body
        cell.body = -1
        insertIntoChild(cell, oldIdx, depth + 1)
      }
      const total = cell.mass + w
      cell.cx = (cell.cx * cell.mass + p.x * w) / total
      cell.cy = (cell.cy * cell.mass + p.y * w) / total
      cell.mass = total
      if (depth < 16) {
        insertIntoChild(cell, idx, depth + 1)
      }
    }
    const insertIntoChild = (cell: QuadCell, idx: number, depth: number): void => {
      const p = nodes[idx]
      const half = cell.size * 0.5
      const east = p.x >= cell.x + half
      const south = p.y >= cell.y + half
      if (!south && !east) {
        if (!cell.nw) cell.nw = makeCell(cell.x, cell.y, half)
        insertBody(cell.nw, idx, depth)
      } else if (!south && east) {
        if (!cell.ne) cell.ne = makeCell(cell.x + half, cell.y, half)
        insertBody(cell.ne, idx, depth)
      } else if (south && !east) {
        if (!cell.sw) cell.sw = makeCell(cell.x, cell.y + half, half)
        insertBody(cell.sw, idx, depth)
      } else {
        if (!cell.se) cell.se = makeCell(cell.x + half, cell.y + half, half)
        insertBody(cell.se, idx, depth)
      }
    }
    for (let i = 0; i < n; i += 1) {
      insertBody(root, i, 0)
    }

    const thetaSq = 0.85 * 0.85
    const stack: QuadCell[] = []
    for (let i = 0; i < n; i += 1) {
      const a = nodes[i]
      stack.length = 0
      stack.push(root)
      while (stack.length > 0) {
        const cell = stack.pop()!
        if (cell.mass === 0 || cell.body === i) continue
        const dx = cell.cx - a.x
        const dy = cell.cy - a.y
        const d2 = Math.max(dx * dx + dy * dy, 1)
        const isLeaf = cell.nw === null && cell.ne === null && cell.sw === null && cell.se === null
        if (isLeaf || (cell.size * cell.size) < thetaSq * d2) {
          const d = Math.sqrt(d2)
          const force = Math.min(110, (repulsion * cell.mass) / d2)
          a.vx -= (dx / d) * force * rxBoost * alpha
          a.vy -= (dy / d) * force * ryBoost * alpha
        } else {
          if (cell.nw) stack.push(cell.nw)
          if (cell.ne) stack.push(cell.ne)
          if (cell.sw) stack.push(cell.sw)
          if (cell.se) stack.push(cell.se)
        }
      }
    }

    // Spatial hash grid for O(N) local collision resolution.
    const gridSize = 64
    const buckets = new Map<number, number[]>()
    const hashKey = (gx: number, gy: number): number => ((gx + 32768) << 16) ^ (gy + 32768)
    for (let i = 0; i < n; i += 1) {
      const p = nodes[i]
      const key = hashKey(Math.floor(p.x / gridSize), Math.floor(p.y / gridSize))
      let bucket = buckets.get(key)
      if (!bucket) {
        bucket = []
        buckets.set(key, bucket)
      }
      bucket.push(i)
    }
    for (let i = 0; i < n; i += 1) {
      const a = nodes[i]
      const gx = Math.floor(a.x / gridSize)
      const gy = Math.floor(a.y / gridSize)
      for (let ox = -1; ox <= 1; ox += 1) {
        for (let oy = -1; oy <= 1; oy += 1) {
          const bucket = buckets.get(hashKey(gx + ox, gy + oy))
          if (!bucket) continue
          for (const j of bucket) {
            if (j <= i) continue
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

    const restBase = n > 400 ? 84 : 56
    for (const edge of this.edges) {
      const s = this.index.get(edge.source)
      const t = this.index.get(edge.target)
      if (!s || !t) continue
      const dx = t.x - s.x
      const dy = t.y - s.y
      const d = Math.max(Math.sqrt(dx * dx + dy * dy), 0.01)
      const minDeg = Math.min(s.degree, t.degree)
      const isPeripheral = minDeg <= 2
      const rest = (isPeripheral ? 42 : restBase) + 12 * Math.log2(1 + Math.min(edge.weight, 12)) + (s.radius + t.radius) * 1.25
      const hubAtten = Math.max(0.35, 1 / Math.sqrt(Math.max(1, minDeg * 0.3)))
      const stiffness = isPeripheral ? 0.028 : 0.015 * hubAtten
      const force = (d - rest) * stiffness * alpha
      const ux = dx / d
      const uy = dy / d
      s.vx += ux * force
      s.vy += uy * force
      t.vx -= ux * force
      t.vy -= uy * force
    }

    const gxFactor = 1 / (ex * ex)
    const gyFactor = Math.min(1.4, Math.sqrt(ex))
    for (const node of nodes) {
      const gravity = node.degree <= 1 ? 0.024 : 0.005
      node.vx += (cx - node.x) * gravity * gxFactor * alpha
      node.vy += (cy - node.y) * gravity * gyFactor * alpha

      node.vx *= 0.85
      node.vy *= 0.85
      const speed = Math.hypot(node.vx, node.vy)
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

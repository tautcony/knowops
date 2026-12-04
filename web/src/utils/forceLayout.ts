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
    const base = Math.min(this.width, this.height) * 0.34
    const sorted = [...nodes].sort((a, b) => (b.degree ?? 0) - (a.degree ?? 0))
    const orderMap = new Map(sorted.map((n, idx) => [n.id, idx]))

    this.nodes = nodes.map((node, i) => {
      const prev = previous?.get(node.id)
      const rank = orderMap.get(node.id) ?? i
      const angle = rank * GOLDEN_ANGLE
      const spread = base * Math.sqrt((rank + 1) / Math.max(nodes.length, 1))
      const x = prev?.x ?? cx + Math.cos(angle) * spread
      const y = prev?.y ?? cy + Math.sin(angle) * spread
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
    for (let i = 0; i < maxTicks && this.alpha > 0.03; i += 1) {
      this.tick()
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
    const ideal = Math.sqrt((this.width * this.height) / n) * 0.58
    const repulsion = ideal * ideal * 3.4
    const alpha = this.alpha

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

    for (const edge of this.edges) {
      const s = this.index.get(edge.source)
      const t = this.index.get(edge.target)
      if (!s || !t) continue
      const dx = t.x - s.x
      const dy = t.y - s.y
      const d = Math.max(Math.sqrt(dx * dx + dy * dy), 0.01)
      const rest = 56 + 10 * Math.log2(1 + Math.min(edge.weight, 12)) + (s.radius + t.radius) * 0.9
      const force = (d - rest) * 0.018 * alpha
      const ux = dx / d
      const uy = dy / d
      s.vx += ux * force
      s.vy += uy * force
      t.vx -= ux * force
      t.vy -= uy * force
    }

    for (const node of nodes) {
      const gravity = node.degree === 0 ? 0.014 : 0.008
      node.vx += (cx - node.x) * gravity * alpha
      node.vy += (cy - node.y) * gravity * alpha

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

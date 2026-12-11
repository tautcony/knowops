/**
 * Validates both repulsion backends against O(n^2) exact forces on the same
 * positions. Expected: the grid should be no further from exact than the tree.
 */
import { ForceLayout } from '../src/utils/forceLayout.ts'
import { HEIGHT, WIDTH, makeGraph } from './graph.ts'

const n = Number(process.argv[2] ?? 600)
const { nodes, edges } = makeGraph(n, Math.min(n * 6, 6000))
const sim = new ForceLayout(nodes, edges, WIDTH, HEIGHT)
for (let i = 0; i < 25; i += 1) sim.tick()

const ideal = Math.max(46, Math.sqrt((WIDTH * HEIGHT) / n) * 0.85)
const repulsion = ideal * ideal * 5.2
const ex = (sim as unknown as { ellipseRatio(): number }).ellipseRatio()
const rxBoost = Math.pow(ex, 0.45)
const ryBoost = 1 / Math.pow(ex, 0.25)

const inner = sim as unknown as {
  xs: Float64Array
  ys: Float64Array
  masses: Float32Array
  buildQuadtree(): number
  applyQuadtreeRepulsion(r: number, rep: number, a: number, rx: number, ry: number): void
  buildGridPyramid(): void
  applyHashRepulsion(rep: number, a: number, rx: number, ry: number): void
}

function sample(backend: 'quadtree' | 'hash') {
  sim.vxs.fill(0)
  sim.vys.fill(0)
  sim.adaptiveRepulsion = null
  if (backend === 'quadtree') {
    const root = inner.buildQuadtree()
    inner.applyQuadtreeRepulsion(root, repulsion, 1, rxBoost, ryBoost)
  } else {
    inner.buildGridPyramid()
    inner.applyHashRepulsion(repulsion, 1, rxBoost, ryBoost)
  }
  return { fx: sim.vxs.slice(), fy: sim.vys.slice() }
}

const xs = sim.xs
const ys = sim.ys
const masses = sim.masses
const exact = { fx: new Float64Array(n), fy: new Float64Array(n) }
for (let i = 0; i < n; i += 1) {
  let fx = 0
  let fy = 0
  for (let j = 0; j < n; j += 1) {
    if (j === i) continue
    const dx = xs[j] - xs[i]
    const dy = ys[j] - ys[i]
    let d2 = dx * dx + dy * dy
    if (d2 < 1) d2 = 1
    const scale = Math.min(110, (repulsion * masses[j]) / d2) / Math.sqrt(d2)
    fx += dx * scale
    fy += dy * scale
  }
  // Force is applied as v -= f * alpha, i.e. vxs holds the negated field.
  exact.fx[i] = -fx
  exact.fy[i] = -fy
}

function err(a: { fx: Float64Array; fy: Float64Array }, b: { fx: Float64Array; fy: Float64Array }) {
  let sumRef = 0
  let sumErr = 0
  let worst = 0
  let sumAngle = 0
  for (let i = 0; i < n; i += 1) {
    const la = Math.hypot(a.fx[i], a.fy[i])
    const lb = Math.hypot(b.fx[i], b.fy[i])
    if (la < 1e-9) continue
    sumRef += la
    const rel = Math.abs(lb - la) / la
    sumErr += Math.abs(lb - la)
    if (rel > worst) worst = rel
    const dot = (a.fx[i] * b.fx[i] + a.fy[i] * b.fy[i]) / Math.max(la * lb, 1e-12)
    sumAngle += Math.acos(Math.max(-1, Math.min(1, dot)))
  }
  return { rel: (sumErr / sumRef) * 100, worst: worst * 100, angle: (sumAngle / n) * (180 / Math.PI) }
}

const q = sample('quadtree')
const h = sample('hash')
const eq = err(q, exact)
const eh = err(h, exact)
console.log(`n=${n}`)
console.log(`quadtree vs exact: rel ${eq.rel.toFixed(1)}%  worst ${eq.worst.toFixed(0)}%  angle ${eq.angle.toFixed(1)}deg`)
console.log(`hashgrid vs exact: rel ${eh.rel.toFixed(1)}%  worst ${eh.worst.toFixed(0)}%  angle ${eh.angle.toFixed(1)}deg`)

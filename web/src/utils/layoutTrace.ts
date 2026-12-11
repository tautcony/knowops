/**
 * Console tracing for the layout pipeline.
 *
 * The layout runs in stages that are easy to mistake for a freeze: coarsening,
 * a fixed tick budget per level, prolongation, the warm-up ticks before the
 * first frame, and finally the settle loop. None of them report progress, so a
 * large graph looks like "nothing happens, then the graph appears".
 *
 * Every stage logs one line with the wall clock, the time since the build
 * started and the tick budget it consumed:
 *
 *   [layout 09:35:12.345 +842ms] level settled level=3 nodes=6120 ticks=40 ms=388.2 alpha=0.287
 *
 * On by default. Silence it with `?layoutDebug=0` in the URL or
 * `localStorage.setItem('kb-layout-debug', '0')`; force it back on with `1`.
 */

export type TraceFields = Record<string, string | number | boolean>

const BUILD_TAG = '[layout'

let enabled = true
try {
  const search = typeof location === 'undefined' ? '' : location.search
  const query = new URLSearchParams(search).get('layoutDebug')
  if (query === '0') enabled = false
  else if (query === '1') enabled = true
  const stored = typeof localStorage === 'undefined' ? null : localStorage.getItem('kb-layout-debug')
  if (stored === '0') enabled = false
  else if (stored === '1') enabled = true
} catch {
  // Sandboxes without location/localStorage keep the default (on).
}

const now = (): number => (typeof performance === 'undefined' ? Date.now() : performance.now())

let epoch = now()

/** Restart the relative clock; called at the start of every build. */
export function layoutTraceReset(): void {
  epoch = now()
}

/** Milliseconds since the current build started. */
export function layoutElapsed(): number {
  return now() - epoch
}

export function layoutTraceEnabled(): boolean {
  return enabled
}

function clock(): string {
  const d = new Date()
  const pad = (v: number, w = 2): string => String(v).padStart(w, '0')
  return `${pad(d.getHours())}:${pad(d.getMinutes())}:${pad(d.getSeconds())}.${pad(d.getMilliseconds(), 3)}`
}

function render(fields: TraceFields): string {
  const parts: string[] = []
  for (const [key, value] of Object.entries(fields)) {
    parts.push(`${key}=${typeof value === 'number' ? round(value) : String(value)}`)
  }
  return parts.join(' ')
}

function round(value: number): string {
  if (!Number.isFinite(value)) return String(value)
  return Number.isInteger(value) ? String(value) : value.toFixed(value < 10 ? 2 : 1)
}

/** Emit one pipeline stage. `since` is a previous `layoutNow()` for a duration. */
export function layoutStage(stage: string, fields: TraceFields = {}, since?: number): void {
  if (!enabled) return
  const elapsed = now() - epoch
  const suffix = since === undefined ? '' : ` took=${round(now() - since)}ms`
  const body = render(fields)
  console.info(`${BUILD_TAG} ${clock()} +${round(elapsed)}ms] ${stage}${suffix}${body ? ' ' + body : ''}`)
}

/** Timestamp for measuring a stage duration. */
export function layoutNow(): number {
  return now()
}

/** Summary line for a finished build. */
export function layoutSummary(stage: string, fields: TraceFields = {}): void {
  layoutStage(stage, fields)
}

/**
 * Console tracing for the layout pipeline.
 *
 * The default reports when the first and settled layout frames have been
 * drawn. Set `?layoutDebug=2` for per-stage diagnostics or `?layoutDebug=0`
 * for silence. The same values (and `1` for the default) can be saved in
 * localStorage under `kb-layout-debug`. The URL takes precedence.
 */

export type TraceFields = Record<string, string | number | boolean>
export type LayoutTraceLevel = 'off' | 'summary' | 'verbose'

function parseLevel(value: string | null): LayoutTraceLevel | undefined {
  if (value === '0') return 'off'
  if (value === '1') return 'summary'
  if (value === '2') return 'verbose'
}

function initialLevel(): LayoutTraceLevel {
  const search = typeof location === 'undefined' ? '' : location.search
  const query = parseLevel(new URLSearchParams(search).get('layoutDebug'))
  if (query) return query
  try {
    return parseLevel(localStorage.getItem('kb-layout-debug')) ?? 'summary'
  } catch {
    return 'summary'
  }
}

let traceLevel = initialLevel()
const now = (): number => (typeof performance === 'undefined' ? Date.now() : performance.now())

let epoch = now()

/** Restart the relative clock; called at the start of every build. */
export function layoutTraceReset(level = traceLevel): void {
  traceLevel = level
  epoch = now()
}

/** Milliseconds since the current build started. */
export function layoutElapsed(): number {
  return now() - epoch
}

export function layoutTraceLevel(): LayoutTraceLevel {
  return traceLevel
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

function emit(stage: string, fields: TraceFields, since?: number): void {
  const duration = since === undefined ? '' : ` ${round(now() - since)}ms`
  const body = render(fields)
  console.info(`[layout ${clock()}] ${stage}${duration}${body ? ' · ' + body : ''}`)
}

/** Emit one pipeline stage in verbose mode. */
export function layoutStage(stage: string, fields: TraceFields = {}, since?: number): void {
  if (traceLevel === 'verbose' && fields.nodes !== 0) emit(stage, fields, since)
}

/** Timestamp for measuring a stage duration. */
export function layoutNow(): number {
  return now()
}

/** Emit a user-visible milestone with elapsed time from the build request. */
export function layoutSummary(stage: string, since: number, fields: TraceFields = {}): void {
  if (traceLevel !== 'off') emit(stage, fields, since)
}

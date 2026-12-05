export class ApiError extends Error {
  status: number
  detail: any

  constructor(status: number, detail: any, message?: string) {
    super(message || detail?.message || `HTTP ${status}`)
    this.status = status
    this.detail = detail
  }
}

export async function apiFetch<T = any>(path: string, init: RequestInit = {}): Promise<T> {
  const headers = new Headers(init.headers || {})
  if (!(init.body instanceof FormData) && !headers.has('Content-Type') && init.body !== undefined) {
    headers.set('Content-Type', 'application/json')
  }
  // The server injects this when it is started with an access token (non-loopback binds).
  const injectedToken = (window as any).__KB_TOKEN__
  if (injectedToken && !headers.has('X-KB-Token')) {
    headers.set('X-KB-Token', String(injectedToken))
  }
  const resp = await fetch(path, { ...init, headers })
  const text = await resp.text()
  let data: any = null
  try {
    data = text ? JSON.parse(text) : null
  } catch {
    data = { message: text }
  }
  if (!resp.ok) {
    throw new ApiError(resp.status, data?.detail ?? data, data?.detail?.message || data?.message)
  }
  return data as T
}

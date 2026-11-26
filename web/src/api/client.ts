import type { Credentials } from './types'

export class ApiError extends Error {
  constructor(message: string, readonly status: number) { super(message); this.name = 'ApiError' }
}

function basicHeader(credentials: Credentials): Record<string, string> {
  const raw = `${credentials.username}:${credentials.password}`
  const encoded = btoa(unescape(encodeURIComponent(raw)))
  return { Authorization: `Basic ${encoded}` }
}

async function throwApiError(response: Response): Promise<never> {
  let detail = `HTTP ${response.status}`
  try { detail = (await response.json()).detail || detail } catch { /* non JSON response */ }
  throw new ApiError(String(detail), response.status)
}

export async function createBrowserSession(credentials: Credentials): Promise<{ username: string }> {
  const response = await fetch('/api/auth/session', {
    method: 'POST',
    headers: basicHeader(credentials),
    credentials: 'same-origin',
    cache: 'no-store',
  })
  if (!response.ok) await throwApiError(response)
  return response.json() as Promise<{ username: string }>
}

export async function deleteBrowserSession(): Promise<void> {
  const response = await fetch('/api/auth/session', {
    method: 'DELETE', credentials: 'same-origin', cache: 'no-store',
  })
  if (!response.ok) await throwApiError(response)
}

export async function apiRequest<T>(path: string, options: {
  method?: 'GET' | 'POST' | 'DELETE'; body?: unknown; signal?: AbortSignal
} = {}): Promise<T> {
  const response = await fetch(`/api${path}`, {
    method: options.method || 'GET',
    headers: { ...(options.body ? { 'Content-Type': 'application/json' } : {}) },
    body: options.body ? JSON.stringify(options.body) : undefined,
    signal: options.signal,
    cache: 'no-store',
    credentials: 'same-origin',
  })
  if (!response.ok) await throwApiError(response)
  return response.json() as Promise<T>
}

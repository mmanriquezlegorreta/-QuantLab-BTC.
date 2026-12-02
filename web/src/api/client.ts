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
  let detail: unknown = `HTTP ${response.status}`
  try { detail = (await response.json()).detail ?? detail } catch { /* non JSON response */ }
  throw new ApiError(formatApiErrorDetail(detail, response.status), response.status)
}

export function formatApiErrorDetail(detail: unknown, httpStatus?: number): string {
  if (typeof detail === 'string' && detail.trim()) return detail.trim()
  if (!detail || typeof detail !== 'object' || Array.isArray(detail)) {
    return typeof httpStatus === 'number' ? `La API respondió con HTTP ${httpStatus}.` : 'La API devolvió un error sin detalle.'
  }
  const value = detail as Record<string, unknown>
  const category = typeof value.error === 'string' ? value.error : ''
  const messages: Record<string, string> = {
    not_configured: 'Alpaca Paper no tiene credenciales configuradas en el backend.',
    timeout: 'Alpaca Paper no respondió dentro del tiempo límite.',
    connection_error: 'No se pudo establecer conexión con Alpaca Paper.',
    authentication_or_permission: 'Alpaca Paper rechazó la autenticación o los permisos.',
    rate_limited: 'Alpaca Paper limitó temporalmente las consultas.',
    upstream_error: 'Alpaca Paper respondió con un error del proveedor.',
    invalid_response: 'Alpaca Paper devolvió una respuesta que el backend no pudo interpretar.',
  }
  const status = typeof value.upstream_status === 'number' ? value.upstream_status : undefined
  const code = typeof value.upstream_code === 'string' || typeof value.upstream_code === 'number'
    ? String(value.upstream_code) : undefined
  const providerMessage = typeof value.message === 'string' && value.message.trim() ? value.message.trim() : undefined
  const description = messages[category]
    || (typeof value.message === 'string' && value.message.trim() ? value.message.trim() : 'La consulta de Alpaca Paper falló.')
  const providerDetail = [status ? `HTTP ${status} del proveedor` : undefined, code ? `código ${code}` : undefined, providerMessage]
    .filter(Boolean).join(' · ')
  const apiDetail = typeof httpStatus === 'number' ? ` (API HTTP ${httpStatus})` : ''
  return `${description}${providerDetail ? ` ${providerDetail}.` : ''}${apiDetail}`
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

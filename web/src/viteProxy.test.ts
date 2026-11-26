import { readFileSync } from 'node:fs'
import { resolve } from 'node:path'
import { describe, expect, it } from 'vitest'

describe('Vite API proxy', () => {
  it('uses the local FastAPI target and strips the /api prefix', () => {
    const source = readFileSync(resolve(process.cwd(), 'vite.config.ts'), 'utf8')
    expect(source).toContain("'/api': {")
    expect(source).toContain("process.env.VITE_API_PROXY_TARGET || 'http://127.0.0.1:8000'")
    expect(source).toContain("path.replace(/^\\/api/, '')")
  })

  it('suppresses the Basic challenge only for an unauthenticated browser-session probe', () => {
    const source = readFileSync(resolve(process.cwd(), 'vite.config.ts'), 'utf8')
    expect(source).toContain("proxy.on('proxyRes'")
    expect(source).toContain("requestPath === '/api/auth/session' || requestPath === '/auth/session'")
    expect(source).toContain("proxyResponse.statusCode === 401")
    expect(source).toContain("delete proxyResponse.headers['www-authenticate']")
  })
})

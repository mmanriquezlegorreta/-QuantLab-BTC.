import { fireEvent, render, screen, waitFor } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import App from './App'

const payloads: Record<string, unknown> = {
  '/api/health': { status: 'ok', database: 'ok', engine: { state: 'running', signal_engine: { state: 'running' } } },
  '/api/market/status': { connection_status: 'subscribed', symbols_subscribed: ['BTCUSDT'] },
  '/api/market/assets': { count: 1, assets: [{ symbol: 'BTCUSDT', price: 67250, timestamp: '2026-11-19T12:00:00Z', received_at: '2026-11-19T12:00:01Z', updates_per_second: 1.2, connected: true, quote_fresh: true, quote_status: 'connected', status: 'connected', data_quality_status: 'FRESH', data_quality_reason: 'actualizacion_reciente', transport_connected: true, subscription_status: 'acknowledged', average_interval_seconds: 0.42, frame_count_window: 12, last_update_age_seconds: 0.2 }] },
  '/api/account': { initial_capital: 10000, cash: 10000, invested: 0, market_value: 0, total_value: 10000, realized_pnl: 0, unrealized_pnl: 0 },
  '/api/positions': { count: 0, positions: [] },
  '/api/signals?limit=100': { count: 0, signals: [] },
  '/api/risk/status': { config: {}, emergency_stop: { mode: 'BLOCK_BUYS', enabled: true } },
  '/api/risk/decisions?limit=100': { decisions: [] },
  '/api/operations?limit=300': { operations: [] },
}

describe('QuantLab React dashboard', () => {
  it('renders backend metrics and navigates to live market monitor', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      const data = payloads[path] || { detail: 'not authorized' }
      return { ok: path in payloads, status: path in payloads ? 200 : 401, json: async () => data } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    await waitFor(() => expect(screen.getAllByText('10,000.00').length).toBeGreaterThan(0))
    expect(screen.queryByRole('button', { name: 'Iniciar Market Engine' })).not.toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Pausar decisiones' })).not.toBeInTheDocument()
    expect(screen.getAllByText('RUNNING').length).toBeGreaterThan(0)
    expect(fetchMock.mock.calls.some(([input]) => String(input) === '/api/engine/start')).toBe(false)
    fireEvent.click(screen.getByRole('button', { name: /System health/i }))
    expect(await screen.findByRole('button', { name: 'Detener motores' })).toBeDisabled()
    expect(screen.getByText('Arranque automático al iniciar FastAPI')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Market monitor/i }))
    expect(await screen.findByText('BTCUSDT')).toBeInTheDocument()
    expect(screen.getByText('FRESH')).toBeInTheDocument()
    expect(screen.getByText('acknowledged')).toBeInTheDocument()
    expect(screen.getByText('actualizacion_reciente')).toBeInTheDocument()
    expect(screen.getByText('0.42 s')).toBeInTheDocument()
    expect(screen.getAllByText('N/D')).toHaveLength(2)
    expect(fetchMock).toHaveBeenCalledWith('/api/market/assets', expect.objectContaining({ cache: 'no-store' }))
    vi.unstubAllGlobals()
  })

  it('shows a 50000 USDT Paper account without exposing legacy account balances', async () => {
    const testPayloads: Record<string, unknown> = {
      ...payloads,
      '/api/account': { account_id: 'paper_50000', initial_capital: 50000, cash: 47991.59, invested: 2004.60, market_value: 1993.08, total_value: 49984.67, realized_pnl: -3.81, unrealized_pnl: -11.52, stale_or_unpriced_positions: ['ADAUSDT'] },
      '/api/positions': { count: 1, positions: [{ symbol: 'ADAUSDT', quantity: 100, cost_basis: 200, mark_price: null, mark_status: 'low_activity', status: 'OPEN' }] },
    }
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input); const data = testPayloads[path] || { detail: 'not authorized' }
      return { ok: path in testPayloads, status: path in testPayloads ? 200 : 401, json: async () => data } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    expect(await screen.findByText('49,984.67')).toBeInTheDocument()
    expect(screen.getByText('47,991.59')).toBeInTheDocument()
    expect(screen.getByText('cuenta paper_50000 · saldo virtual')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: /Portfolio/i }))
    expect(await screen.findByText(/capital inicial 50,000.00 USDT/)).toBeInTheDocument()
    expect(await screen.findByText('P&L neto total')).toBeInTheDocument()
    expect(screen.getByText('P&L realizado')).toBeInTheDocument()
    expect(screen.getByText(/ADAUSDT no tiene cotización fresca/)).toBeInTheDocument()
    vi.unstubAllGlobals()
  })

  it('does not persist operator credentials in browser storage', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      if (path === '/api/auth/session' && init?.method === 'POST') {
        return { ok: true, status: 200, json: async () => ({ username: 'operator' }) } as Response
      }
      const data = payloads[path] || {}
      return { ok: path in payloads, status: path in payloads ? 200 : 401, json: async () => data } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: /Acceso operador/i }))
    fireEvent.change(screen.getByLabelText('Usuario'), { target: { value: 'operator' } })
    fireEvent.change(screen.getByLabelText('Contraseña'), { target: { value: 'secret' } })
    fireEvent.click(screen.getByRole('button', { name: 'Autenticar' }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/auth/session', expect.objectContaining({
      method: 'POST', credentials: 'same-origin',
      headers: expect.objectContaining({ Authorization: expect.stringMatching(/^Basic /) }),
    })))
    expect(fetchMock).toHaveBeenCalledWith('/api/paper/status', expect.objectContaining({ credentials: 'same-origin' }))
    expect(localStorage.length).toBe(0)
    expect(sessionStorage.length).toBe(0)
    for (const [input, init] of fetchMock.mock.calls) {
      if (String(input) !== '/api/auth/session') {
        expect((init?.headers as Record<string, string> | undefined)?.Authorization).toBeUndefined()
      }
    }
    vi.unstubAllGlobals()
  })

  it('does not poll private MEXC futures balance or render a LIVE balance card', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input); const data = payloads[path] || { detail: 'not authorized' }
      return { ok: path in payloads, status: path in payloads ? 200 : 401, json: async () => data } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: /Portfolio/i }))
    expect(await screen.findByText('CUENTA VIRTUAL · PAPER')).toBeInTheDocument()
    expect(screen.queryByText(/MEXC Futures LIVE/i)).not.toBeInTheDocument()
    expect(screen.queryByText(/mexcFutures/i)).not.toBeInTheDocument()
    expect(fetchMock.mock.calls.some(([input]) => String(input).includes('/mexc/futures/balance'))).toBe(false)
    vi.unstubAllGlobals()
  })

  it('shows paper autotrading status, executions, portfolio, and protected controls', async () => {
    const testPayloads: Record<string, unknown> = {
      ...payloads,
      '/api/account': { initial_capital: 10000, cash: 8750, invested: 1000, market_value: 1100, total_value: 9850, realized_pnl: -50, unrealized_pnl: 100 },
      '/api/positions': { count: 1, positions: [{ symbol: 'BTCUSDT', quantity: 0.01, cost_basis: 1000, mark_price: 110000, mark_status: 'fresh', status: 'OPEN' }] },
      '/api/paper/status': { state: 'paused', running: true, commission_rate: 0.001, slippage_rate: 0.001 },
      '/api/paper/executions': { count: 2, executions: [
        { id: 1, symbol: 'BTCUSDT', side: 'BUY', status: 'EXECUTED', quantity: 0.01, executed_price: 100000, commission: 1, slippage_rate: 0.001, created_at: '2026-11-20T12:00:00Z', reason: 'ejecutada' },
        { id: 2, symbol: 'ETHUSDT', side: 'BUY', status: 'REJECTED', quantity: 0, executed_price: null, commission: 0, slippage_rate: 0.001, created_at: '2026-11-20T12:01:00Z', reason: 'interruptor_emergencia_block_buys' },
      ] },
    }
    const fetchMock = vi.fn(async (input: RequestInfo | URL, init?: RequestInit) => {
      const path = String(input)
      const method = init?.method || 'GET'
      if (path === '/api/auth/session' && method === 'POST') {
        return { ok: true, status: 200, json: async () => ({ username: 'operator' }) } as Response
      }
      if (method === 'POST' && path.startsWith('/api/paper/')) {
        const action = path.split('/').pop()
        const state = action === 'start' ? 'running' : action === 'pause' ? 'paused' : 'stopped'
        return { ok: true, status: 200, json: async () => ({ state }) } as Response
      }
      const payload = testPayloads[path] ?? testPayloads[path.split('?')[0]]
      const exists = payload !== undefined
      return { ok: exists, status: exists ? 200 : 401,
        json: async () => payload ?? { detail: 'not authorized' } } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: /Acceso operador/i }))
    fireEvent.change(screen.getByLabelText('Usuario'), { target: { value: 'operator' } })
    fireEvent.change(screen.getByLabelText('Contraseña'), { target: { value: 'secret' } })
    fireEvent.click(screen.getByRole('button', { name: 'Autenticar' }))
    await waitFor(() => expect(screen.getByText(/Sesión segura habilitada/)).toBeInTheDocument())

    fireEvent.click(screen.getByRole('button', { name: /Paper trading/i }))
    expect(await screen.findByRole('button', { name: 'Reanudar' })).toBeInTheDocument()
    expect(await screen.findByText('interruptor_emergencia_block_buys')).toBeInTheDocument()
    expect(screen.getByText('BTCUSDT')).toBeInTheDocument()
    expect(screen.getByText('REJECTED')).toBeInTheDocument()

    fireEvent.click(screen.getByRole('button', { name: 'Reanudar' }))
    await waitFor(() => expect(fetchMock).toHaveBeenCalledWith('/api/paper/start', expect.objectContaining({
      method: 'POST', credentials: 'same-origin',
    })))
    fireEvent.click(screen.getByRole('button', { name: 'Pausar' }))
    await waitFor(() => expect(screen.getByText(/Comando confirmado · estado paused/)).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Detener' }))
    await waitFor(() => expect(screen.getByText(/Comando confirmado · estado stopped/)).toBeInTheDocument())
    expect(fetchMock).toHaveBeenCalledWith('/api/paper/pause', expect.objectContaining({ method: 'POST' }))
    expect(fetchMock).toHaveBeenCalledWith('/api/paper/stop', expect.objectContaining({ method: 'POST' }))

    fireEvent.click(screen.getByRole('button', { name: /Portfolio/i }))
    expect(await screen.findByText('8,750.00')).toBeInTheDocument()
    expect(screen.getByText('1 activos')).toBeInTheDocument()
    expect(screen.getByText('0.01')).toBeInTheDocument()
    vi.unstubAllGlobals()
  })
})

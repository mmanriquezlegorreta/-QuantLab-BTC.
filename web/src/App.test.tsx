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
  '/api/signals/indicators': { count: 1, source: 'persisted_signal_engine_output', indicators: [{ symbol: 'BTCUSDT', interval: 'Min1', price: 67250, candle_timestamp: '2026-11-27T12:00:00Z', signal_timestamp: '2026-11-27T12:00:00Z', strategy: 'technical_v1', signal: 'HOLD', reason: 'fixture output', indicators: { sma_20: 67000, ema_9: 67100, ema_21: 66900, rsi_14: 55, historical_volatility_20: 0.01, momentum_10: 0.02 } }] },
  '/api/risk/status': { config: {}, emergency_stop: { mode: 'BLOCK_BUYS', enabled: true } },
  '/api/risk/decisions?limit=100': { decisions: [] },
  '/api/operations?limit=300': { operations: [] },
  '/api/alpaca/portfolio': { account: { provider: 'alpaca_paper', environment: 'PAPER', status: 'ACTIVE', crypto_status: 'ACTIVE', currency: 'USD', cash: 50000, equity: 50000, buying_power: 100000 }, assets: { count: 9, eligible_count: 9, crypto_status: 'ACTIVE', assets: [{ mexc_symbol: 'BTCUSDT', alpaca_symbol: 'BTC/USD', eligible: true, reason: 'active_tradable_exact_pair', fractionable: true }] }, positions: { count: 0, items: [] }, orders: { count: 0, items: [] }, fills: { count: 0, items: [] }, fees: { count: 0, items: [], truncated: false }, risk_context: { usable_for_risk: true, reason: 'no_fills_or_open_positions', risk_capital_limit: 50000, risk_equity: 50000, risk_available_cash: 50000, buying_power_ignored: true, portfolio_exposure: 0, unrealized_pnl: 0, realized_pnl: 0, realized_pnl_complete: true, fills_observed: 0, open_position_count: 0, quote_balances: { USD: 50000, USDT: null }, market_quote_count: 9, market_quotes_error: null }, ledger_source: 'alpaca_paper_api', local_paper_ledger_separate: true },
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
    expect(screen.getByText(/MAPA DE COMUNICACIÓN/i)).toBeInTheDocument()
    expect(screen.getByText('Interfaz cargada')).toBeInTheDocument()
    expect(screen.getByText('Historical Backfill')).toBeInTheDocument()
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
    expect(await screen.findByText('ALPACA PAPER · EJECUCIÓN EXTERNA')).toBeInTheDocument()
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
    expect(screen.getAllByText('BTCUSDT').length).toBeGreaterThanOrEqual(1)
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

  it('shows Alpaca Paper in a separate portfolio from local paper_50000', async () => {
    const testPayloads: Record<string, unknown> = {
      ...payloads,
      '/api/account': { account_id: 'paper_50000', initial_capital: 50000, cash: 47991.59, invested: 2004.60, market_value: 1993.08, total_value: 49984.67, realized_pnl: -3.81, unrealized_pnl: -11.52 },
      '/api/alpaca/execution/status': { provider: 'alpaca_paper', state: 'stopped', running: false, enabled_by_configuration: false, automatic_start_on_restart: false, ledger: 'not_initialized', orders: 0, pending: 0, fills: 0, fees: 0 },
      '/api/alpaca/execution/orders?limit=100': { ledger_source: 'alpaca_paper_separate_sqlite', orders: [] },
    }
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path === '/api/auth/session') return { ok: true, status: 200, json: async () => ({ username: 'operator' }) } as Response
      const data = testPayloads[path] || { detail: 'not authorized' }
      return { ok: path in testPayloads, status: path in testPayloads ? 200 : 401, json: async () => data } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: /Portfolio/i }))
    expect(await screen.findByText('Fuente de verdad del broker')).toBeInTheDocument()
    expect((await screen.findAllByText('50,000.00 USD')).length).toBe(3)
    expect(screen.getByText('100,000.00 USD')).toBeInTheDocument()
    expect(screen.getByText(/capital máximo de riesgo/i)).toBeInTheDocument()
    expect(screen.getAllByText('BTC/USD').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('Motor opt-in')).toBeInTheDocument()
    expect(screen.getByText(/Inicio al reiniciar FastAPI: desactivado/)).toBeInTheDocument()
    expect(screen.queryByRole('button', { name: 'Iniciar Alpaca' })).not.toBeInTheDocument()
    expect(screen.getByText(/frescura y bid\/ask del símbolo/)).toBeInTheDocument()
    expect(await screen.findByText(/Cuenta paper_50000/)).toBeInTheDocument()
    expect(fetchMock).toHaveBeenCalledWith('/api/alpaca/portfolio', expect.objectContaining({ credentials: 'same-origin' }))
    vi.unstubAllGlobals()
  })

  it('switches Overview to broker data only and refreshes the existing Alpaca GET endpoint', async () => {
    const testPayloads: Record<string, unknown> = {
      ...payloads,
      '/api/auth/session': { username: 'operator' },
      '/api/account': { account_id: 'paper_50000', initial_capital: 50000, cash: 47991.59, invested: 2004.60, total_value: 49984.67, realized_pnl: -3.81, unrealized_pnl: -11.52 },
      '/api/alpaca/portfolio': {
        ...payloads['/api/alpaca/portfolio'] as object,
        account: { provider: 'alpaca_paper', environment: 'PAPER', status: 'ACTIVE', currency: 'USD', cash: 49880, equity: 50120, buying_power: 100240, as_of_utc: '2026-11-27T12:00:00Z' },
        positions: { count: 1, items: [{ alpaca_symbol: 'BTC/USD', quantity: 0.001, average_entry_price: 50000, market_value: 52, unrealized_pnl: 2 }] },
        orders: { count: 1, items: [{ order_id: 'paper-order-1', symbol: 'BTC/USD', side: 'buy', status: 'filled', quantity: 0.001, filled_quantity: 0.001, created_at: '2026-11-27T11:59:00Z' }] },
        risk_context: { usable_for_risk: true, risk_capital_limit: 50000, buying_power_ignored: true, unrealized_pnl: 2, realized_pnl: 1.25, realized_pnl_complete: true },
      },
    }
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      const result = testPayloads[path]
      return { ok: result !== undefined, status: result !== undefined ? 200 : 401, json: async () => result ?? { detail: 'not authorized' } } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    await waitFor(() => expect(screen.getByText(/QuantLab Local/)).toBeInTheDocument())
    await waitFor(() => expect(screen.getByRole('button', { name: /Operador conectado/ })).toBeInTheDocument())
    expect(await screen.findByText('49,984.67')).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: 'Alpaca Paper' }))
    expect(await screen.findByText('Resumen del broker')).toBeInTheDocument()
    expect(await screen.findByText('50,120.00 USD')).toBeInTheDocument()
    expect(screen.getByText('49,880.00 USD')).toBeInTheDocument()
    expect(screen.getByText('100,240.00 USD')).toBeInTheDocument()
    expect(screen.getByText('informativo · no es capital de riesgo')).toBeInTheDocument()
    expect(screen.getByText('1.25 USD')).toBeInTheDocument()
    expect(screen.getAllByText('BTC/USD').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('paper-order-1')).toBeInTheDocument()
    expect(screen.queryByText('49,984.67')).not.toBeInTheDocument()
    expect(fetchMock.mock.calls.some(([input]) => String(input) === '/api/alpaca/portfolio')).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: 'QuantLab Local' }))
    expect(await screen.findByText('49,984.67')).toBeInTheDocument()
    expect(screen.queryByText('Resumen del broker')).not.toBeInTheDocument()
    vi.unstubAllGlobals()
  })

  it('shows an Alpaca connection error without substituting local balances', async () => {
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path === '/api/auth/session') return { ok: true, status: 200, json: async () => ({ username: 'operator' }) } as Response
      if (path === '/api/alpaca/portfolio') return { ok: false, status: 502, json: async () => ({ detail: { provider: 'alpaca_paper', error: 'upstream_error', upstream_status: 503, upstream_code: 'temporarily_unavailable', message: 'Service temporarily unavailable' } }) } as Response
      const result = payloads[path]
      return { ok: result !== undefined, status: result !== undefined ? 200 : 401, json: async () => result ?? { detail: 'not authorized' } } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    await waitFor(() => expect(screen.getByRole('button', { name: /Operador conectado/ })).toBeInTheDocument())
    fireEvent.click(screen.getByRole('button', { name: 'Alpaca Paper' }))
    expect(await screen.findByText('Portafolio no disponible')).toBeInTheDocument()
    expect(screen.getByText(/No se pudieron obtener los datos actuales de Alpaca Paper/)).toBeInTheDocument()
    expect(screen.getByText(/Alpaca Paper respondió con un error del proveedor/)).toBeInTheDocument()
    expect(screen.getByText(/HTTP 503 del proveedor/)).toBeInTheDocument()
    expect(screen.queryByText('[object Object]')).not.toBeInTheDocument()
    expect(screen.queryByText('10,000.00')).not.toBeInTheDocument()
    expect(screen.queryByText('Resumen del broker')).not.toBeInTheDocument()
    expect(fetchMock.mock.calls.some(([input]) => String(input) === '/api/alpaca/portfolio')).toBe(true)
    fireEvent.click(screen.getByRole('button', { name: /System health/i }))
    expect((await screen.findAllByText(/Alpaca Paper respondió con un error del proveedor/)).length).toBeGreaterThan(0)
    expect(screen.getAllByText(/Última respuesta:/).length).toBeGreaterThan(0)
    expect(screen.getAllByText('Error del proveedor').length).toBeGreaterThan(0)
    vi.unstubAllGlobals()
  })

  it('renders server-paginated Signals and requests filters and sorting from the API', async () => {
    const page = { count: 1, total: 87, limit: 25, offset: 0, has_more: true, signals: [{ id: 101, symbol: 'BTCUSDT', signal: 'HOLD', model: 'technical_v1', timestamp: '2026-11-27T12:00:00Z', details: { price: 67250, reason: 'momentum filter', strategy: 'technical_v1' }, risk_decision: null }] }
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path.startsWith('/api/signals?')) return { ok: true, status: 200, json: async () => page } as Response
      const result = payloads[path]
      return { ok: result !== undefined, status: result !== undefined ? 200 : 401, json: async () => result ?? { detail: 'not authorized' } } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: /Signals/i }))
    expect(await screen.findByText('87 señales · página 1 de 4')).toBeInTheDocument()
    expect(screen.getAllByText('BTCUSDT').length).toBeGreaterThanOrEqual(1)
    expect(screen.getByText('momentum filter')).toBeInTheDocument()
    fireEvent.change(screen.getByLabelText('Registros por página'), { target: { value: '10' } })
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes('limit=10'))).toBe(true))
    fireEvent.change(screen.getByLabelText('Búsqueda general de señales'), { target: { value: 'momentum' } })
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes('search=momentum'))).toBe(true))
    fireEvent.click(screen.getByRole('button', { name: 'Ordenar por Símbolo' }))
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes('sort_by=symbol'))).toBe(true))
    vi.unstubAllGlobals()
  })

  it('shows saved technical indicators by asset and marks unavailable values without recalculating', async () => {
    const indicatorPayload = {
      count: 1, source: 'persisted_signal_engine_output', indicators: [{ symbol: 'BTCUSDT', interval: 'Min1', price: 67250,
        candle_timestamp: '2026-11-27T12:00:00Z', strategy: 'technical_v1', signal: 'HOLD',
        indicators: { sma_20: 67000, ema_9: 67100, ema_21: 66900, rsi_14: null, historical_volatility_20: 0.01, momentum_10: 0.02 } }],
    }
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path === '/api/signals/indicators') return { ok: true, status: 200, json: async () => indicatorPayload } as Response
      const result = payloads[path]
      return { ok: result !== undefined, status: result !== undefined ? 200 : 401, json: async () => result ?? { detail: 'not authorized' } } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: /Technical Indicators/i }))
    expect(await screen.findByText('SMA 20')).toBeInTheDocument()
    expect(screen.getByText('67,250.00 USDT')).toBeInTheDocument()
    expect(screen.getByText('technical_v1')).toBeInTheDocument()
    expect(screen.getByText('RSI 14')).toBeInTheDocument()
    expect(screen.getAllByText('Sin datos').length).toBeGreaterThan(0)
    expect(fetchMock).toHaveBeenCalledWith('/api/signals/indicators', expect.objectContaining({ cache: 'no-store' }))
    vi.unstubAllGlobals()
  })

  it('updates the Signals chart when selecting another real asset and available timeframe', async () => {
    const indicators = { count: 2, source: 'persisted_signal_engine_output', indicators: [
      { signal_id: 11, symbol: 'BTCUSDT', interval: 'Min1', price: 100, candle_timestamp: '2026-11-27T12:02:00Z', strategy: 'technical_v1', signal: 'HOLD', reason: 'fixture reason', indicators: { sma_20: 99, ema_9: 100, ema_21: 98, rsi_14: 51, historical_volatility_20: 0.01, momentum_10: 0.02 } },
      { signal_id: 12, symbol: 'ETHUSDT', interval: 'Min1', price: 200, candle_timestamp: '2026-11-27T12:02:00Z', strategy: 'technical_v1', signal: 'BUY', reason: 'fixture entry', indicators: { sma_20: 198, ema_9: 201, ema_21: 197, rsi_14: 60, historical_volatility_20: 0.02, momentum_10: 0.03 } },
    ] }
    const historyFor = (symbol: string, interval: string) => ({
      symbol, interval, available_intervals: symbol === 'ETHUSDT' ? ['Min1', 'Min5'] : ['Min1'],
      source: 'persisted_closed_candles_and_signal_engine_output',
      candles: [{ timestamp: '2026-11-27T12:01:00Z', candle_close_timestamp: '2026-11-27T12:02:00Z', open: interval === 'Min5' ? 200 : symbol === 'BTCUSDT' ? 99 : 199, high: 202, low: 98, close: interval === 'Min5' ? 201 : symbol === 'BTCUSDT' ? 100 : 200, volume: 8, closed: true, source: 'mexc_websocket', indicators: { sma_20: 198, ema_9: 199, ema_21: 197 } }],
    })
    const fetchMock = vi.fn(async (input: RequestInfo | URL) => {
      const path = String(input)
      if (path === '/api/signals/indicators') return { ok: true, status: 200, json: async () => indicators } as Response
      if (path === '/api/market/assets') return { ok: true, status: 200, json: async () => ({ count: 2, assets: [
        { symbol: 'BTCUSDT', price: 100, connected: true, quote_fresh: true, data_quality_status: 'FRESH' },
        { symbol: 'ETHUSDT', price: 200, connected: true, quote_fresh: true, data_quality_status: 'FRESH' },
      ] }) } as Response
      if (path.startsWith('/api/signals/indicators/history?')) {
        const url = new URL(path, 'http://quantlab.test')
        const symbol = url.searchParams.get('symbol') || 'BTCUSDT'
        return { ok: true, status: 200, json: async () => historyFor(symbol, url.searchParams.get('interval') || 'Min1') } as Response
      }
      if (path.startsWith('/api/signals?')) return { ok: true, status: 200, json: async () => ({ count: 0, total: 0, limit: 25, offset: 0, has_more: false, signals: [] }) } as Response
      const result = payloads[path]
      return { ok: result !== undefined, status: result !== undefined ? 200 : 401, json: async () => result ?? { detail: 'not authorized' } } as Response
    })
    vi.stubGlobal('fetch', fetchMock)
    render(<App />)
    fireEvent.click(screen.getByRole('button', { name: /Signals/i }))
    expect(await screen.findByRole('img', { name: 'Gráfica de velas reales BTCUSDT' })).toBeInTheDocument()
    expect(await screen.findByText('100.00', { exact: false })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('tab', { name: /ETHUSDT/ }))
    expect(await screen.findByRole('img', { name: 'Gráfica de velas reales ETHUSDT' })).toBeInTheDocument()
    expect(await screen.findByText('200.00', { exact: false })).toBeInTheDocument()
    fireEvent.click(screen.getByRole('button', { name: '5m' }))
    await waitFor(() => expect(fetchMock.mock.calls.some(([input]) => String(input).includes('symbol=ETHUSDT') && String(input).includes('interval=Min5'))).toBe(true))
    expect(await screen.findByText('201.00', { exact: false })).toBeInTheDocument()
    vi.unstubAllGlobals()
  })
})

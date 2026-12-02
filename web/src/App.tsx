import { useCallback, useEffect, useMemo, useState, type FormEvent } from 'react'
import { ApiError, apiRequest, createBrowserSession, deleteBrowserSession } from './api/client'
import type { Account, AiAnalysis, AlpacaExecutionOrder, AlpacaExecutionStatus, AlpacaPortfolio, ApiOperation, MarketAsset, PaperExecution, Position, RiskDecision, TechnicalIndicatorSnapshot } from './api/types'
import { usePolling } from './hooks/usePolling'
import { ErrorNotice } from './components/Primitives'
import {
  AiAnalystView, DashboardData, IndicatorsView, MarketMonitorView, OperationsView, OverviewView, PaperTradingView,
  PortfolioView, RiskCenterView, SettingsView, SignalsView, SystemHealthView,
} from './views/Views'

type PageId = 'overview' | 'market' | 'signals' | 'indicators' | 'portfolio' | 'risk' | 'paper' | 'ai' | 'operations' | 'health' | 'settings'
const navigation: { id: PageId; label: string; icon: string; group: string }[] = [
  { id: 'overview', label: 'Overview', icon: '◫', group: 'WORKSPACE' },
  { id: 'market', label: 'Market monitor', icon: '⌁', group: 'WORKSPACE' },
  { id: 'signals', label: 'Signals', icon: '⌖', group: 'WORKSPACE' },
  { id: 'indicators', label: 'Technical Indicators', icon: '⌁', group: 'WORKSPACE' },
  { id: 'portfolio', label: 'Portfolio', icon: '▤', group: 'WORKSPACE' },
  { id: 'risk', label: 'Risk center', icon: '⛨', group: 'CONTROL' },
  { id: 'paper', label: 'Paper trading', icon: '⇄', group: 'CONTROL' },
  { id: 'operations', label: 'Operations', icon: '≡', group: 'CONTROL' },
  { id: 'ai', label: 'AI analyst', icon: '✳', group: 'INTELLIGENCE' },
  { id: 'health', label: 'System health', icon: '◉', group: 'SYSTEM' },
  { id: 'settings', label: 'Settings', icon: '⚙', group: 'SYSTEM' },
]

export default function App() {
  const [page, setPage] = useState<PageId>('overview')
  const [authenticated, setAuthenticated] = useState(false)
  const [operatorName, setOperatorName] = useState('')
  const [showAuth, setShowAuth] = useState(false)
  const [username, setUsername] = useState('')
  const [password, setPassword] = useState('')
  const [busy, setBusy] = useState(false)
  const [message, setMessage] = useState('')
  const [latestAi, setLatestAi] = useState<any>()
  const [alpacaRefreshKey, setAlpacaRefreshKey] = useState(0)

  useEffect(() => {
    let active = true
    apiRequest<{ username: string }>('/auth/session')
      .then((session) => {
        if (active) { setAuthenticated(true); setOperatorName(session.username) }
      })
      .catch(() => undefined)
    return () => { active = false }
  }, [])

  const loadHealth = useCallback((signal: AbortSignal) => apiRequest<any>('/health', { signal }), [])
  const loadMarketStatus = useCallback((signal: AbortSignal) => apiRequest<any>('/market/status', { signal }), [])
  const loadMarket = useCallback((signal: AbortSignal) => apiRequest<{ assets: MarketAsset[]; count: number }>('/market/assets', { signal }), [])
  const loadAccount = useCallback((signal: AbortSignal) => apiRequest<Account>('/account', { signal }), [])
  const loadAlpaca = useCallback((signal: AbortSignal) => apiRequest<AlpacaPortfolio>('/alpaca/portfolio', { signal }), [alpacaRefreshKey])
  const loadAlpacaExecution = useCallback((signal: AbortSignal) => apiRequest<AlpacaExecutionStatus>('/alpaca/execution/status', { signal }), [])
  const loadAlpacaExecutionOrders = useCallback((signal: AbortSignal) => apiRequest<{ ledger_source: string; orders: AlpacaExecutionOrder[] }>('/alpaca/execution/orders?limit=100', { signal }), [])
  const loadPositions = useCallback((signal: AbortSignal) => apiRequest<{ positions: Position[]; count: number }>('/positions', { signal }), [])
  const loadIndicators = useCallback((signal: AbortSignal) => apiRequest<{ count: number; indicators: TechnicalIndicatorSnapshot[]; source: string }>('/signals/indicators', { signal }), [])
  const loadRisk = useCallback((signal: AbortSignal) => apiRequest<any>('/risk/status', { signal }), [])
  const loadDecisions = useCallback((signal: AbortSignal) => apiRequest<{ decisions: RiskDecision[] }>('/risk/decisions?limit=100', { signal }), [])
  const loadOperations = useCallback((signal: AbortSignal) => apiRequest<{ operations: ApiOperation[] }>('/operations?limit=300', { signal }), [])
  const loadPaper = useCallback((signal: AbortSignal) => apiRequest<any>('/paper/status', { signal }), [])
  const loadExecutions = useCallback((signal: AbortSignal) => apiRequest<{ executions: PaperExecution[] }>('/paper/executions?limit=100', { signal }), [])
  const loadAi = useCallback((signal: AbortSignal) => apiRequest<any>('/ai/status', { signal }), [])
  const loadAnalyses = useCallback((signal: AbortSignal) => apiRequest<{ analyses: AiAnalysis[] }>('/ai/analyses?limit=100', { signal }), [])

  const health = usePolling(loadHealth, 5000)
  const marketStatus = usePolling(loadMarketStatus, 3000)
  const market = usePolling(loadMarket, 1000)
  const account = usePolling(loadAccount, 5000)
  const alpaca = usePolling(loadAlpaca, 15000, authenticated)
  const alpacaExecution = usePolling(loadAlpacaExecution, 5000, authenticated)
  const alpacaExecutionOrders = usePolling(loadAlpacaExecutionOrders, 5000, authenticated)
  const positions = usePolling(loadPositions, 5000)
  const indicators = usePolling(loadIndicators, 10000)
  const risk = usePolling(loadRisk, 5000)
  const decisions = usePolling(loadDecisions, 5000)
  const operations = usePolling(loadOperations, 7000)
  const paper = usePolling(loadPaper, 5000, authenticated)
  const executions = usePolling(loadExecutions, 5000, authenticated)
  const aiStatus = usePolling(loadAi, 15000, authenticated)
  const analyses = usePolling(loadAnalyses, 15000, authenticated)
  const data: DashboardData = useMemo(() => ({ health, marketStatus, market, account, alpaca, alpacaExecution, alpacaExecutionOrders, positions, indicators, risk, decisions, paper, executions, operations, aiStatus, analyses }),
    [health, marketStatus, market, account, alpaca, alpacaExecution, alpacaExecutionOrders, positions, indicators, risk, decisions, paper, executions, operations, aiStatus, analyses])

  const control = useCallback(async (path: string, body?: unknown) => {
    setBusy(true); setMessage('')
    try {
      const result = await apiRequest<any>(path, { method: 'POST', body })
      setMessage(`Comando confirmado · estado ${result.state || result.mode || 'actualizado'}`)
    } catch (error) { setMessage(`Error: ${error instanceof Error ? error.message : 'fallo de API'}`) }
    finally { setBusy(false) }
  }, [])

  const controls = useMemo(() => ({
    authenticated, busy, message,
    refreshAlpaca: () => setAlpacaRefreshKey((key) => key + 1),
    controlEngine: (action: 'start' | 'pause' | 'stop') => void control(`/engine/${action}`),
    controlPaper: (action: 'start' | 'pause' | 'stop') => void control(`/paper/${action}`),
    controlAlpaca: (action: 'pause' | 'stop' | 'halt') => void control(`/alpaca/execution/${action}`),
    setEmergency: (mode: string) => void control('/risk/emergency-mode', { mode, reason: 'Cambio solicitado desde QuantLab Web' }),
    analyze: async (kind: 'market' | 'portfolio' | 'signal' | 'decisions', signalId?: number) => {
      const path = kind === 'signal' ? `/ai/analyze/signal/${signalId}` : `/ai/analyze/${kind}`
      setBusy(true); setMessage('Consultando Ollama local…')
      try { setLatestAi(await apiRequest<any>(path, { method: 'POST' })); setMessage('Reporte consultivo recibido.') }
      catch (error) { setMessage(`Análisis no disponible: ${error instanceof Error ? error.message : 'fallo de API'}`) }
      finally { setBusy(false) }
    },
    ask: async (question: string) => {
      setBusy(true); setMessage('Consultando Ollama local…')
      try { setLatestAi(await apiRequest<any>('/ai/ask', { method: 'POST', body: { question } })); setMessage('Respuesta consultiva recibida.') }
      catch (error) { setMessage(`Análisis no disponible: ${error instanceof Error ? error.message : 'fallo de API'}`) }
      finally { setBusy(false) }
    },
    latestAi,
  }), [authenticated, busy, message, control, latestAi])

  const authenticate = async (event: FormEvent) => {
    event.preventDefault(); setBusy(true); setMessage('')
    const candidate = { username, password }
    try {
      const session = await createBrowserSession(candidate)
      setAuthenticated(true); setOperatorName(session.username); setShowAuth(false)
      setUsername(''); setMessage('Sesión segura habilitada en esta pestaña.')
    } catch (error) { setMessage(`Autenticación fallida: ${error instanceof ApiError ? error.message : 'backend no disponible'}`) }
    finally { setPassword(''); setBusy(false) }
  }

  const logout = async () => {
    try {
      await deleteBrowserSession()
      setAuthenticated(false); setOperatorName(''); setMessage('Sesión cerrada.')
    } catch (error) {
      setMessage(`No se pudo cerrar la sesión: ${error instanceof Error ? error.message : 'fallo de API'}`)
    }
  }

  const renderPage = () => {
    switch (page) {
      case 'overview': return <OverviewView data={data} controls={controls} />
      case 'market': return <MarketMonitorView data={data} />
      case 'signals': return <SignalsView data={data} controls={controls} />
      case 'indicators': return <IndicatorsView data={data} />
      case 'portfolio': return <PortfolioView data={data} controls={controls} />
      case 'risk': return <RiskCenterView data={data} controls={controls} />
      case 'paper': return <PaperTradingView data={data} controls={controls} />
      case 'ai': return <AiAnalystView data={data} controls={controls} />
      case 'operations': return <OperationsView data={data} />
      case 'health': return <SystemHealthView data={data} controls={controls} />
      case 'settings': return <SettingsView data={data} />
    }
  }

  const engineState = String(health.data?.engine?.state || 'stopped').toUpperCase()
  return <div className="app-shell">
    <aside className="sidebar">
      <div className="brand"><div className="brand-mark">Q<span>.</span></div><div><strong>QUANTLAB</strong><small>BTC · SYSTEM 01</small></div></div>
      <div className="workspace-switch"><span className="workspace-icon">Q</span><div><b>QuantLab BTC</b><small>Paper environment</small></div><span className="chevron">⌄</span></div>
        <nav aria-label="Navegación principal">{['WORKSPACE', 'CONTROL', 'INTELLIGENCE', 'SYSTEM'].map((group) => <div className="nav-group" key={group}><span className="nav-label">{group}</span>{navigation.filter((item) => item.group === group).map((item) => <button key={item.id} title={item.label} className={`nav-item ${page === item.id ? 'active' : ''}`} onClick={() => setPage(item.id)}><span className="nav-icon">{item.icon}</span>{item.label}{item.id === 'health' && health.data?.status === 'degraded' && <i className="nav-alert" />}</button>)}</div>)}</nav>
      <div className="sidebar-bottom"><div className="sidebar-system"><span className={`live-indicator ${marketStatus.data?.connection_status === 'connected' || marketStatus.data?.connection_status === 'subscribed' ? 'is-live' : ''}`} /><div><b>{marketStatus.data?.connection_status === 'connected' || marketStatus.data?.connection_status === 'subscribed' ? 'MARKET FEED' : 'FEED INACTIVO'}</b><small>{market.data?.count || 0} pares configurados</small></div></div><small className="build-label">QuantLab Web · Phase 7</small></div>
    </aside>

    <main className="main-area">
      <header className="topbar"><div className="breadcrumb"><span>QuantLab BTC</span><i>/</i><b>{navigation.find((item) => item.id === page)?.label}</b></div>
        <div className="topbar-right"><div className="top-status"><span className={`live-indicator ${engineState === 'running' ? 'is-live' : ''}`} /><span>{engineState}</span></div><span className="top-divider" />
          <button className={`auth-button ${authenticated ? 'authenticated' : ''}`} onClick={() => authenticated ? void logout() : setShowAuth(true)}><span className="user-avatar">{authenticated ? operatorName.slice(0, 1).toUpperCase() : '◌'}</span><span>{authenticated ? 'Operador conectado' : 'Acceso operador'}</span>{authenticated && <small>Salir</small>}</button>
        </div>
      </header>
      <div className="content-wrap">
        {(health.error || market.error) && <ErrorNotice>Backend no disponible: {health.error || market.error}. Los valores no se reemplazan con datos simulados.</ErrorNotice>}
        {message && <div className={`toast ${message.startsWith('Error') || message.startsWith('Autenticación') || message.includes('no disponible:') ? 'toast-error' : ''}`} role="status">{message}<button aria-label="Cerrar mensaje" onClick={() => setMessage('')}>×</button></div>}
        <div key={page} className="page-content">{renderPage()}</div>
      </div>
      <footer className="footer"><span>QUANTLAB BTC <i>·</i> DATA-DRIVEN MONITORING</span><span>API {health.data?.status || '—'} <i>·</i> {market.updatedAt?.toLocaleTimeString() || 'actualizando'}</span></footer>
    </main>

    {showAuth && <div className="modal-backdrop" role="presentation" onMouseDown={(event) => { if (event.target === event.currentTarget) setShowAuth(false) }}><form className="auth-modal" onSubmit={authenticate}>
      <button type="button" className="modal-close" aria-label="Cerrar" onClick={() => setShowAuth(false)}>×</button><div className="brand-mark modal-brand">Q<span>.</span></div><span className="eyebrow">AUTENTICACIÓN BASIC</span><h2>Acceso de operador</h2><p>La contraseña se envía al backend para crear una sesión HttpOnly y se borra del formulario.</p>
      <label>Usuario<input autoFocus autoComplete="username" value={username} onChange={(e) => setUsername(e.target.value)} /></label><label>Contraseña<input type="password" autoComplete="current-password" value={password} onChange={(e) => setPassword(e.target.value)} /></label>
      {message.startsWith('Autenticación') && <ErrorNotice>{message}</ErrorNotice>}<button className="button-primary full-width" disabled={busy || !username || !password}>{busy ? 'Verificando…' : 'Autenticar'}</button><small>La UI llama exclusivamente a endpoints FastAPI existentes.</small>
    </form></div>}
  </div>
}

import { useMemo, useState } from 'react'
import type { Account, AiAnalysis, ApiOperation, MarketAsset, PaperExecution, Position, RiskDecision, Signal } from '../api/types'
import type { ApiEnvelope } from '../api/types'
import { AllocationChart, ChartUnavailable, DataTag, EmptyState, ErrorNotice, MetricCard, SectionHeader, StatusPill } from '../components/Primitives'

export type DashboardData = {
  health: ApiEnvelope<any>; marketStatus: ApiEnvelope<any>; market: ApiEnvelope<{ assets: MarketAsset[]; count: number }>;
  account: ApiEnvelope<Account>;
  positions: ApiEnvelope<{ positions?: Position[]; count?: number }>;
  signals: ApiEnvelope<{ signals: Signal[]; count: number }>;
  risk: ApiEnvelope<any>; decisions: ApiEnvelope<{ decisions: RiskDecision[] }>;
  paper: ApiEnvelope<any>; executions: ApiEnvelope<{ executions: PaperExecution[] }>;
  operations: ApiEnvelope<{ operations: ApiOperation[] }>; aiStatus: ApiEnvelope<any>;
  analyses: ApiEnvelope<{ analyses: AiAnalysis[] }>
}
export type Controls = {
  authenticated: boolean; busy: boolean; message?: string;
  controlEngine: (action: 'start' | 'pause' | 'stop') => void;
  controlPaper: (action: 'start' | 'pause' | 'stop') => void;
  setEmergency: (mode: string) => void;
  analyze: (kind: 'market' | 'portfolio' | 'signal' | 'decisions', signalId?: number) => Promise<void>;
  ask: (question: string) => Promise<void>;
  latestAi?: any
}

export const money = (value?: number | null) => typeof value === 'number' && Number.isFinite(value)
  ? new Intl.NumberFormat('en-US', { maximumFractionDigits: 2, minimumFractionDigits: 2 }).format(value) : '—'
export const number = (value?: number | null, digits = 6) => typeof value === 'number' && Number.isFinite(value)
  ? new Intl.NumberFormat('en-US', { maximumFractionDigits: digits }).format(value) : '—'
export const dateTime = (value?: string) => value ? new Date(value).toLocaleString() : '—'
const toneFor = (value?: number | null): 'positive' | 'negative' | undefined => value == null ? undefined : value >= 0 ? 'positive' : 'negative'
const errorList = (data: DashboardData) => Object.entries(data).filter(([, value]) => value.error).map(([key, value]) => `${key}: ${value.error}`)

export function OverviewView({ data }: { data: DashboardData }) {
  const account = data.account.data
  const engine = data.health.data?.engine
  const assets = data.market.data?.assets || []
  const connected = assets.filter((item) => item.connected && item.quote_fresh).length
  return <>
    <SectionHeader eyebrow="RESUMEN DEL SISTEMA" title="Overview" detail="Vista consolidada del mercado, la cuenta simulada y los motores." action={<DataTag tone="paper">PAPER ONLY</DataTag>} />
    {errorList(data).length > 0 && <ErrorNotice>{errorList(data).join(' · ')}</ErrorNotice>}
    <div className="metric-grid six">
      <MetricCard label="Patrimonio total" value={money(account?.total_value)} note="efectivo + valor de mercado" icon="↗" />
      <MetricCard label="Efectivo disponible" value={money(account?.cash)} note={`cuenta ${account?.account_id || 'Paper'} · saldo virtual`} icon="$" />
      <MetricCard label="Capital invertido" value={money(account?.invested)} note="base de costo" icon="◈" />
      <MetricCard label="P&L realizado" value={money(account?.realized_pnl)} tone={toneFor(account?.realized_pnl)} note="operaciones cerradas" icon="↗" />
      <MetricCard label="P&L no realizado" value={money(account?.unrealized_pnl)} tone={toneFor(account?.unrealized_pnl)} note="cotizaciones frescas cuando existen" icon="≈" />
      <MetricCard label="Rendimiento" value={account ? `${number((account.total_value / account.initial_capital - 1) * 100, 2)}%` : '—'} tone={account ? toneFor(account.total_value - account.initial_capital) : undefined} note="sobre capital inicial" icon="%" />
    </div>
    <div className="overview-grid">
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">ESTADO</span><h2>Estado general</h2></div><StatusPill label={String(engine?.state || 'stopped').toUpperCase()} tone={engine?.state === 'running' ? 'good' : engine?.state === 'error' ? 'bad' : 'neutral'} pulse={engine?.state === 'running'} /></div>
        <p className="quiet-note">Market Data y Signal Engine se inician con FastAPI. El control de parada de emergencia está en System Health.</p>
        <div className="system-summary">
          <div><span>Market Data</span><StatusPill label={data.marketStatus.data?.connection_status || 'sin datos'} tone={data.marketStatus.data?.connection_status === 'connected' ? 'good' : 'warn'} /></div>
          <div><span>Activos frescos</span><b>{connected} / {assets.length || '—'}</b></div>
          <div><span>Signal Engine</span><b>{engine?.signal_engine?.state || '—'}</b></div>
          <div><span>Paper Trading</span><b>{data.paper.data?.state || 'requiere acceso'}</b></div>
          <div><span>SQLite</span><b className={data.health.data?.database === 'ok' ? 'text-positive' : 'text-warning'}>{data.health.data?.database || '—'}</b></div>
          <div><span>Actualizado</span><b>{data.market.updatedAt?.toLocaleTimeString() || '—'}</b></div>
        </div>
      </section>
      <section className="panel market-peek"><div className="panel-heading"><div><span className="eyebrow">MERCADO</span><h2>Activos activos</h2></div><span className="muted">actualización ~1 s</span></div>
        {(assets.slice(0, 6)).map((asset) => <div className="peek-row" key={asset.symbol}><span className="coin-avatar">{asset.symbol.slice(0, 1)}</span><b>{asset.symbol.replace('USDT', '')}<small>/ USDT</small></b><span className="peek-price">{money(asset.price)} USDT</span><StatusPill label={asset.quote_fresh ? 'live' : 'stale'} tone={asset.quote_fresh ? 'good' : 'warn'} /></div>)}
        {!assets.length && <EmptyState title="Esperando datos" detail="El backend todavía no informa activos." />}
      </section>
    </div><PerformanceChartNotice />
  </>
}

export function MarketMonitorView({ data }: { data: DashboardData }) {
  const [query, setQuery] = useState(''); const [sort, setSort] = useState<'symbol' | 'price' | 'updates_per_second'>('symbol'); const [direction, setDirection] = useState(1)
  const rows = useMemo(() => [...(data.market.data?.assets || [])].filter((item) => item.symbol.toLowerCase().includes(query.toLowerCase())).sort((a, b) => {
    const av = a[sort] ?? 0; const bv = b[sort] ?? 0; return (typeof av === 'string' ? av.localeCompare(String(bv)) : Number(av) - Number(bv)) * direction
  }), [data.market.data, query, sort, direction])
  const changeSort = (key: typeof sort) => { setDirection(sort === key ? -direction : 1); setSort(key) }
  return <><SectionHeader eyebrow="MEXC SPOT · USDT" title="Market monitor" detail={`${data.market.data?.count ?? 0} activos configurados · muestra estado, origen y frescura por activo.`} action={<DataTag tone="live">FEED PÚBLICO MEXC</DataTag>} />
    <section className="panel"><div className="toolbar"><input aria-label="Filtrar activos" placeholder="Buscar símbolo…" value={query} onChange={(e) => setQuery(e.target.value)} /><span className="muted">Variación y volumen: no disponibles</span></div>
      <div className="table-scroll"><table><thead><tr><th><button className="sort-button" onClick={() => changeSort('symbol')}>Activo ↕</button></th><th><button className="sort-button" onClick={() => changeSort('price')}>Precio ↕</button></th><th>Variación 24h</th><th>Volumen 24h</th><th>Última actualización</th><th>Edad</th><th><button className="sort-button" onClick={() => changeSort('updates_per_second')}>Updates/s ↕</button></th><th>Intervalo prom.</th><th>Frames</th><th>Calidad / conexión</th><th>Suscripción</th><th>Motivo</th></tr></thead>
        <tbody>{rows.map((asset) => <tr key={asset.symbol}><td><strong>{asset.symbol}</strong><small className="cell-sub">MEXC · Spot · {asset.session_id || 'sin sesión'}</small></td><td className="number-cell">{money(asset.price)} USDT</td><td><span className="unavailable">N/D</span></td><td><span className="unavailable">N/D</span></td><td>{dateTime(asset.received_at || asset.timestamp)}</td><td>{number(asset.last_update_age_seconds, 1)} s</td><td className="number-cell">{number(asset.updates_per_second, 3)}</td><td>{number(asset.average_interval_seconds, 2)} s</td><td>{asset.frame_count_window ?? '—'}</td><td><StatusPill label={asset.data_quality_status || asset.quote_status || asset.status || 'DISCONNECTED'} tone={asset.data_quality_status === 'FRESH' && asset.quote_fresh ? 'good' : asset.data_quality_status === 'DISCONNECTED' ? 'bad' : 'warn'} pulse={asset.data_quality_status === 'FRESH' && asset.quote_fresh} /></td><td>{asset.subscription_status || '—'}</td><td>{asset.data_quality_reason || asset.subscription_error || asset.last_error || '—'}</td></tr>)}</tbody>
      </table>{!rows.length && <EmptyState title="Sin activos" detail={data.market.error || 'No hay símbolos disponibles en este momento.'} />}</div>
      <div className="table-foot">Los precios y timestamps proceden de market/assets. Los datos almacenados se indican como atrasados si el backend no confirma frescura.</div>
    </section>
  </>
}

export function SignalsView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const decisions = new Map((data.decisions.data?.decisions || []).map((item) => [item.signal_id, item]))
  return <><SectionHeader eyebrow="SEÑALES DETERMINISTAS" title="Signals" detail="Las señales informan; las autorizaciones pertenecen al Risk Manager." />
    <div className="panel"><div className="table-scroll"><table><thead><tr><th>Activo</th><th>Señal</th><th>Modelo / estrategia</th><th>Indicadores y motivo</th><th>Riesgo</th><th>Generada</th><th /></tr></thead><tbody>
      {(data.signals.data?.signals || []).map((signal) => { const decision = decisions.get(signal.id); const details = signal.details || {}; const indicators = details.indicators as Record<string, unknown> | undefined
        return <tr key={signal.id}><td><strong>{signal.symbol}</strong></td><td><StatusPill label={signal.signal} tone={signal.signal === 'BUY' ? 'good' : signal.signal === 'SELL' ? 'bad' : 'neutral'} /></td><td>{signal.model || 'Deterministic'}<small className="cell-sub">vela {String(details.candle_timestamp || '—')}</small></td><td className="indicator-cell"><span>{String(details.reason || details.explanation || '—')}</span>{indicators && <small>{Object.entries(indicators).map(([key, value]) => `${key} ${number(typeof value === 'number' ? value : null, 3)}`).join(' · ')}</small>}</td><td>{decision ? <StatusPill label={decision.decision === 'AUTHORIZED' ? 'autorizada' : `rechazada: ${decision.reason}`} tone={decision.decision === 'AUTHORIZED' ? 'good' : 'warn'} /> : <span className="muted">sin decisión</span>}</td><td>{dateTime(signal.timestamp)}</td><td><button className="tiny-button" disabled={!controls.authenticated || controls.busy} onClick={() => void controls.analyze('signal', signal.id)}>Explicar</button></td></tr>
      })}</tbody></table>{!data.signals.data?.signals?.length && <EmptyState title="Sin señales registradas" detail="Signal Engine no ha persistido señales todavía." />}</div></div>
  </>
}

export function PortfolioView({ data }: { data: DashboardData }) {
  const positions = data.positions.data?.positions || []
  const account = data.account.data
  const netPnl = account && Number.isFinite(account.total_value) && Number.isFinite(account.initial_capital)
    ? account.total_value - account.initial_capital : null
  const allocation = positions.map((position) => ({ symbol: position.symbol, value: position.mark_price != null ? position.mark_price * position.quantity : position.cost_basis }))
  return <><SectionHeader eyebrow="CUENTA VIRTUAL · PAPER" title="Portfolio" detail="Saldo, posiciones y P&L de la simulación local." action={<DataTag tone="paper">PAPER ONLY</DataTag>} />
    <p className="quiet-note">Cuenta {account?.account_id || '—'} · capital inicial {money(account?.initial_capital)} USDT</p>
    <div className="portfolio-layout"><div className="portfolio-main"><div className="metric-grid six">
      <MetricCard label="Patrimonio total" value={money(account?.total_value)} note="efectivo + valoración de posiciones" />
      <MetricCard label="Efectivo disponible" value={money(account?.cash)} />
      <MetricCard label="Capital invertido" value={money(account?.invested)} note="costo base abierto" />
      <MetricCard label="P&L realizado" value={money(account?.realized_pnl)} tone={toneFor(account?.realized_pnl)} note="ventas cerradas, neto de comisión" />
      <MetricCard label="P&L no realizado" value={money(account?.unrealized_pnl)} tone={toneFor(account?.unrealized_pnl)} note="marcas frescas cuando existen" />
      <MetricCard label="P&L neto total" value={money(netPnl)} tone={toneFor(netPnl)} note="patrimonio − capital inicial" />
    </div>
    {!!account?.stale_or_unpriced_positions?.length && <ErrorNotice>Valoración parcial: {account.stale_or_unpriced_positions.join(', ')} no tiene cotización fresca; el resumen utiliza su costo base como referencia.</ErrorNotice>}
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">POSICIONES ABIERTAS</span><h2>{positions.length} activos</h2></div></div>
      <div className="table-scroll"><table><thead><tr><th>Activo</th><th>Cantidad</th><th>Precio promedio</th><th>Precio actual</th><th>Valor mercado</th><th>P&L</th><th>Exposición</th></tr></thead><tbody>{positions.map((position) => {
        const avg = position.quantity ? position.cost_basis / position.quantity : null
        const marketValue = position.mark_price != null ? position.mark_price * position.quantity : null
        const pnl = marketValue == null ? null : marketValue - position.cost_basis
        return <tr key={position.symbol}><td><strong>{position.symbol}</strong></td><td>{number(position.quantity)}</td><td>{money(avg)}</td><td>{position.mark_price == null ? <StatusPill label={`stale · ${position.mark_status || 'sin marca'}`} tone="warn" /> : money(position.mark_price)}</td><td>{money(marketValue)}</td><td className={toneFor(pnl) ? `value-${toneFor(pnl)}` : ''}>{money(pnl)}</td><td>{data.account.data?.total_value ? `${number((position.cost_basis / data.account.data.total_value) * 100, 2)}%` : '—'}</td></tr>
      })}</tbody></table>{!positions.length && <EmptyState title="Sin posiciones abiertas" detail="El ejecutor paper no tiene exposición abierta." />}</div>
    </section></div><section className="panel allocation-panel"><div className="panel-heading"><div><span className="eyebrow">EXPOSICIÓN</span><h2>Distribución</h2></div></div><AllocationChart values={allocation} /></section></div>
  </>
}

export function RiskCenterView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const risk = data.risk.data; const values = (data.decisions.data?.decisions || []).filter((item) => item.decision === 'REJECTED').slice(0, 8)
  const latest = data.decisions.data?.decisions?.[0]?.values || {}
  const [mode, setMode] = useState<string>(risk?.emergency_stop?.mode || 'BLOCK_BUYS')
  return <><SectionHeader eyebrow="GUARDRAILS DETERMINISTAS" title="Risk center" detail="Los límites se aplican en el backend; esta interfaz solo presenta configuración y controla el modo de emergencia." />
    <div className="risk-top"><section className="panel emergency-panel"><div className="panel-heading"><div><span className="eyebrow">INTERRUPTOR DE EMERGENCIA</span><h2>{risk?.emergency_stop?.mode || 'BLOCK_BUYS'}</h2></div><StatusPill label={risk?.emergency_stop?.enabled ? 'activo' : 'normal'} tone={risk?.emergency_stop?.enabled ? 'warn' : 'good'} /></div>
      <p className="muted">{risk?.emergency_stop?.reason || 'Modo inicial conservador: nuevas compras bloqueadas.'}</p><div className="inline-controls"><select aria-label="Modo de emergencia" value={mode} onChange={(event) => setMode(event.target.value)}><option value="BLOCK_BUYS">Bloquear compras · permitir ventas</option><option value="HALT_ALL">Bloqueo absoluto</option><option value="NORMAL">Modo normal</option></select><button className="button-danger" disabled={!controls.authenticated || controls.busy} onClick={() => { if (window.confirm(`¿Confirmas cambiar el modo a ${mode}?`)) controls.setEmergency(mode) }}>Aplicar modo</button></div>
      {!controls.authenticated && <small className="text-warning">Autentícate para cambiar el interruptor.</small>}</section>
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">MÉTRICAS DE RIESGO</span><h2>Exposición y límites</h2></div></div><div className="risk-metrics">
        <MetricCard label="Exposición portafolio" value={money(Number(latest.portfolio_exposure))} note={`límite ${money(Number(latest.portfolio_exposure_limit))}`} />
        <MetricCard label="Pérdida diaria" value={typeof latest.daily_loss_fraction === 'number' ? `${number(latest.daily_loss_fraction * 100, 2)}%` : 'N/D'} note={`límite ${number(risk?.config?.max_daily_loss_fraction * 100, 2)}%`} />
        <MetricCard label="Drawdown" value={typeof latest.drawdown_fraction === 'number' ? `${number(latest.drawdown_fraction * 100, 2)}%` : 'N/D'} note={`límite ${number(risk?.config?.max_drawdown_fraction * 100, 2)}%`} />
      </div></section></div>
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">DECISIONES RECHAZADAS</span><h2>Motivos recientes</h2></div><span className="muted">últimas 8</span></div>
      <div className="table-scroll"><table><thead><tr><th>Activo</th><th>Señal</th><th>Motivo</th><th>Valores evaluados</th><th>Hora</th></tr></thead><tbody>{values.map((item) => <tr key={item.risk_decision_id}><td>{item.symbol}</td><td>{item.original_signal}</td><td><StatusPill label={item.reason} tone="warn" /></td><td className="muted">{Object.entries(item.values || {}).slice(0, 3).map(([key, value]) => `${key}: ${String(value)}`).join(' · ')}</td><td>{dateTime((item as any).created_at)}</td></tr>)}</tbody></table>{!values.length && <EmptyState title="Sin rechazos recientes" detail="Las decisiones de riesgo aparecerán aquí cuando FastAPI dé acceso a la cuenta." />}</div>
    </section><p className="quiet-note">Límites configurados: por operación {number(risk?.config?.max_trade_fraction_equity * 100, 1)}% · por activo {number(risk?.config?.max_asset_exposure_fraction * 100, 1)}% · posiciones máximas {risk?.config?.max_open_positions ?? '—'}.</p>
  </>
}

export function PaperTradingView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const [filter, setFilter] = useState('')
  const rows = (data.executions.data?.executions || []).filter((item) => item.symbol.toLowerCase().includes(filter.toLowerCase()))
  const state = data.paper.data?.state || 'requiere autenticación'
  return <><SectionHeader eyebrow="DINERO VIRTUAL · SIN ÓRDENES MEXC" title="Paper trading" detail="El dashboard controla el ciclo ya disponible del Paper Engine. No ejecuta órdenes desde el navegador." action={<StatusPill label={state} tone={state === 'running' ? 'good' : 'neutral'} pulse={state === 'running'} />} />
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">EJECUTOR</span><h2>Control protegido</h2></div><span className="muted">comisión {number(data.paper.data?.commission_rate * 100, 3)}% · slippage {number(data.paper.data?.slippage_rate * 100, 3)}%</span></div>
      <div className="button-row"><button className="button-primary" disabled={!controls.authenticated || controls.busy} onClick={() => controls.controlPaper('start')}>{state === 'paused' ? 'Reanudar' : 'Iniciar'}</button><button className="button-secondary" disabled={!controls.authenticated || controls.busy} onClick={() => controls.controlPaper('pause')}>Pausar</button><button className="button-danger" disabled={!controls.authenticated || controls.busy} onClick={() => controls.controlPaper('stop')}>Detener</button><span className="muted">Las autorizaciones se consumen automáticamente por el backend.</span></div>
      {!controls.authenticated && <p className="text-warning">Se requiere Basic Auth para consultar y controlar Paper Trading.</p>}</section>
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">EJECUCIONES</span><h2>Últimas operaciones</h2></div><input aria-label="Filtrar ejecuciones" className="small-input" placeholder="Símbolo" value={filter} onChange={(e) => setFilter(e.target.value)} /></div>
      <div className="table-scroll"><table><thead><tr><th>Fecha</th><th>Activo</th><th>Lado</th><th>Estado</th><th>Cantidad</th><th>Precio ejecutado</th><th>Comisión</th><th>Slippage</th><th>Detalle</th></tr></thead><tbody>{rows.map((row) => <tr key={row.id}><td>{dateTime(row.created_at)}</td><td>{row.symbol}</td><td><StatusPill label={row.side} tone={row.side === 'BUY' ? 'good' : 'bad'} /></td><td><StatusPill label={row.status} tone={row.status === 'EXECUTED' ? 'good' : row.status === 'FAILED' ? 'bad' : 'warn'} /></td><td>{number(row.quantity)}</td><td>{money(row.executed_price)}</td><td>{money(row.commission)}</td><td>{number(row.slippage_rate * 100, 3)}%</td><td>{row.reason}</td></tr>)}</tbody></table>{!rows.length && <EmptyState title="Sin ejecuciones disponibles" detail={controls.authenticated ? 'Aún no hay registros.' : 'Autentícate para consultar ejecuciones.'} />}</div>
    </section></>
}

export function AiAnalystView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const [question, setQuestion] = useState('')
  const ai = data.aiStatus.data; const report = controls.latestAi
  return <><SectionHeader eyebrow="OLLAMA LOCAL · CONSULTIVO" title="AI analyst" detail="La IA resume y explica. No genera ni autoriza operaciones." action={<StatusPill label={ai?.status || (controls.authenticated ? 'revisando' : 'requiere acceso')} tone={ai?.status === 'available' && ai?.model_installed ? 'good' : 'warn'} />} />
    {ai && <section className="panel ai-status"><div><span className="eyebrow">MODELO</span><h2>{ai.model || '—'}</h2></div><StatusPill label={ai.model_installed ? 'instalado' : 'no instalado'} tone={ai.model_installed ? 'good' : 'warn'} /><p>{ai.status === 'available' ? `Ollama disponible · modelos: ${(ai.available_models || []).join(', ') || 'ninguno'}` : ai.error || 'Servicio Ollama no disponible.'}</p></section>}
    {ai?.status === 'unavailable' && <ErrorNotice>Ollama no responde. El mercado, las señales, el riesgo y el Paper Engine continúan bajo sus propios motores deterministas. No se muestran análisis inventados.</ErrorNotice>}
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">ANÁLISIS BAJO DEMANDA</span><h2>Solicitar reporte</h2></div></div><div className="button-row"><button className="button-secondary" disabled={!controls.authenticated || controls.busy} onClick={() => void controls.analyze('market')}>Analizar mercado</button><button className="button-secondary" disabled={!controls.authenticated || controls.busy} onClick={() => void controls.analyze('portfolio')}>Analizar portafolio</button><button className="button-secondary" disabled={!controls.authenticated || controls.busy} onClick={() => void controls.analyze('decisions')}>Explicar decisiones</button></div>
      <form className="ask-form" onSubmit={(e) => { e.preventDefault(); if (question.trim()) void controls.ask(question); }}><input value={question} onChange={(e) => setQuestion(e.target.value)} placeholder="Pregunta sobre el estado del portafolio…" aria-label="Pregunta a Ollama" /><button className="button-primary" disabled={!controls.authenticated || controls.busy || !question.trim()}>Consultar</button></form>
      {report && <div className="ai-report"><div className="report-title"><StatusPill label={report.status} tone={report.status === 'ok' ? 'good' : 'warn'} /><span className="muted">{report.model} · {report.generated_at_utc ? dateTime(report.generated_at_utc) : ''}</span></div><h3>{report.summary || report.error || 'Sin resumen disponible'}</h3>{[...(report.observations || []), ...(report.missing_data || []).map((x: string) => `Dato faltante: ${x}`), ...(report.limitations || [])].map((text: string, index: number) => <p key={`${index}-${text}`}>{text}</p>)}</div>}
    </section><section className="panel"><div className="panel-heading"><div><span className="eyebrow">ARCHIVO DE REPORTES</span><h2>Historial consultivo</h2></div><span className="muted">reportes periódicos y bajo demanda</span></div>
      {(data.analyses.data?.analyses || []).map((item) => <div className="report-row" key={item.id}><div><StatusPill label={item.task.replaceAll('_', ' ')} tone="blue" /><span className="muted">{dateTime(item.created_at)} · {item.model}</span></div><p>{item.result?.summary || item.result?.error || item.status}</p></div>)}
      {!data.analyses.data?.analyses?.length && <EmptyState title="Sin reportes guardados" detail={controls.authenticated ? 'El resumen periódico aparecerá cuando el servicio lo genere.' : 'Autentícate para consultar el historial.'} />}
    </section>
  </>
}

export function OperationsView({ data }: { data: DashboardData }) {
  const [symbol, setSymbol] = useState(''); const [side, setSide] = useState('ALL'); const [date, setDate] = useState('')
  const rows = (data.operations.data?.operations || []).filter((row) => (!symbol || row.symbol.toLowerCase().includes(symbol.toLowerCase())) && (side === 'ALL' || row.side === side) && (!date || row.timestamp.startsWith(date)))
  return <><SectionHeader eyebrow="REGISTRO HISTÓRICO" title="Operations" detail="Operaciones persistidas en SQLite. El historial puede incluir registros anteriores al ejecutor Paper actual." action={<DataTag tone="history">HISTÓRICO</DataTag>} />
    <section className="panel"><div className="toolbar filters"><input aria-label="Filtro por activo" placeholder="Activo" value={symbol} onChange={(e) => setSymbol(e.target.value)} /><select aria-label="Filtro por tipo" value={side} onChange={(e) => setSide(e.target.value)}><option value="ALL">Compra y venta</option><option value="BUY">BUY</option><option value="SELL">SELL</option></select><input aria-label="Filtro por fecha" type="date" value={date} onChange={(e) => setDate(e.target.value)} /><span className="muted">{rows.length} registros</span></div>
      <div className="table-scroll"><table><thead><tr><th>Fecha</th><th>Activo</th><th>Lado</th><th>Cantidad</th><th>Precio ejecutado</th><th>Comisión</th><th>Slippage</th><th>P&L realizado</th><th>Origen</th></tr></thead><tbody>{rows.map((row) => {
        let meta: Record<string, unknown> = {}; try { meta = row.metadata || JSON.parse(row.metadata_json || '{}') } catch { /* old entry */ }
        const paper = meta.paper_only === true
        return <tr key={row.id}><td>{dateTime(row.timestamp)}</td><td>{row.symbol}</td><td><StatusPill label={row.side} tone={row.side === 'BUY' ? 'good' : 'bad'} /></td><td>{number(row.quantity)}</td><td>{money(row.executed_price)}</td><td>{money(row.commission)}</td><td>{number(row.slippage_rate * 100, 3)}%</td><td className={toneFor(row.pnl) ? `value-${toneFor(row.pnl)}` : ''}>{money(row.pnl)}</td><td><DataTag tone={paper ? 'paper' : 'history'}>{paper ? 'Paper Engine' : 'Persistido · origen histórico'}</DataTag></td></tr>
      })}</tbody></table>{!rows.length && <EmptyState title="Sin operaciones" detail="Ajusta los filtros o espera nuevos registros." />}</div>
    </section></>
}

export function SystemHealthView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const health = data.health.data; const market = data.marketStatus.data; const paper = data.paper.data; const ai = data.aiStatus.data
  const rows = [
    ['Market + Signal Engine', health?.engine?.state || 'stopped', 'Arranque automático al iniciar FastAPI', health?.engine?.state === 'running'],
    ['FastAPI', health?.status === 'ok' ? 'Operativo' : 'Degradado', health?.database === 'ok' ? 'API y SQLite responden' : 'Revisar API/SQLite', health?.status === 'ok'],
    ['SQLite', health?.database || 'sin datos', 'Persistencia consultada por FastAPI', health?.database === 'ok'],
    ['MEXC Market Data', market?.connection_status || 'stopped', `${market?.symbols_subscribed?.length || 0} activos suscritos`, market?.connection_status === 'connected' || market?.connection_status === 'subscribed'],
    ['Signal Engine', health?.engine?.signal_engine?.state || 'desconocido', health?.engine?.signal_engine?.last_error || 'Proceso coordinado por FastAPI', health?.engine?.signal_engine?.state === 'running'],
    ['Risk Manager', data.risk.data?.emergency_stop?.mode || 'sin datos', 'Determinista · sin modelo IA', !!data.risk.data],
    ['Paper Trading', paper?.state || 'requiere acceso', paper?.last_error || 'Solo capital virtual', paper?.state === 'running'],
    ['Ollama', ai?.status || 'requiere acceso', ai?.model_installed ? `Modelo ${ai.model}` : ai?.error || 'No verificado', ai?.status === 'available' && ai?.model_installed],
  ] as const
  return <><SectionHeader eyebrow="OBSERVABILIDAD" title="System health" detail="Estado leído de los endpoints disponibles; motores de mercado bajo control del ciclo de vida de FastAPI." />
    <section className="panel health-list">{rows.map(([name, state, note, good]) => <div className="health-row" key={name}><div className="health-icon">{good ? '✓' : '!'}</div><div><strong>{name}</strong><small>{note}</small></div><StatusPill label={state} tone={good ? 'good' : name === 'Ollama' || name === 'Paper Trading' ? 'warn' : 'bad'} pulse={good} /></div>)}</section>
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">CONTROL DE EMERGENCIA</span><h2>Detener motores de mercado</h2></div><DataTag>FASTAPI</DataTag></div><p className="muted">Detiene Market Data y Signal Engine. Paper Trading tiene un ciclo independiente y no se inicia desde aquí.</p><button className="button-danger" disabled={!controls.authenticated || controls.busy || health?.engine?.state === 'stopped'} onClick={() => { if (window.confirm('¿Detener Market Data y Signal Engine?')) controls.controlEngine('stop') }}>Detener motores</button>{controls.message && <p className="quiet-note" role="status">{controls.message}</p>}</section>
    {data.health.data?.engine?.last_error && <ErrorNotice>Market data: {data.health.data.engine.last_error}</ErrorNotice>}
    {errorList(data).map((error) => <ErrorNotice key={error}>{error}</ErrorNotice>)}
    <p className="quiet-note">Última revisión de dashboard: {data.health.updatedAt?.toLocaleString() || '—'}. No existe en FastAPI un endpoint de métricas históricas de latencia.</p>
  </>
}

export function SettingsView({ data }: { data: DashboardData }) {
  const config = data.risk.data?.config || {}
  return <><SectionHeader eyebrow="CONFIGURACIÓN ACTUAL" title="Settings" detail="Vista informativa. No existen endpoints de backend para editar estrategia, límites ni preferencias del motor." />
    <div className="settings-grid"><section className="panel"><div className="panel-heading"><div><span className="eyebrow">RISK CONFIG</span><h2>Límites activos</h2></div><DataTag>SOLO LECTURA</DataTag></div>
      {Object.entries(config).map(([key, value]) => <div className="setting-row" key={key}><span>{key.replaceAll('_', ' ')}</span><b>{typeof value === 'number' && value <= 1 ? `${number(value * 100, 2)}%` : String(value)}</b></div>)}
      {!Object.keys(config).length && <EmptyState title="Configuración no disponible" detail="FastAPI no devolvió el estado de riesgo." />}</section>
      <section className="panel"><div className="panel-heading"><div><span className="eyebrow">EXECUTION</span><h2>Paper parameters</h2></div><DataTag>SOLO LECTURA</DataTag></div>
        <div className="setting-row"><span>Comisión</span><b>{number(data.paper.data?.commission_rate * 100, 3)}%</b></div><div className="setting-row"><span>Slippage</span><b>{number(data.paper.data?.slippage_rate * 100, 3)}%</b></div><div className="setting-row"><span>Estado paper engine</span><b>{data.paper.data?.state || 'requiere autenticación'}</b></div><p className="quiet-note">No se muestran controles de edición: no hay endpoints para modificar parámetros.</p>
      </section><section className="panel"><div className="panel-heading"><div><span className="eyebrow">STRATEGY</span><h2>Indicadores y modelo</h2></div></div><p className="muted">La API ofrece señales persistidas, pero no endpoints para modificar SMA, EMA, RSI, volatilidad, momentum ni el modelo LSTM.</p><DataTag tone="history">ESTRATEGIA NO EDITABLE DESDE UI</DataTag></section>
    </div>
  </>
}

export function PerformanceChartNotice() {
  return <ChartUnavailable reason="FastAPI no expone una serie temporal de patrimonio o precios para graficar de forma fiable." />
}

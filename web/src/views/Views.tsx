import { Fragment, useEffect, useMemo, useState } from 'react'
import { apiRequest } from '../api/client'
import type { Account, AiAnalysis, AlpacaExecutionOrder, AlpacaExecutionStatus, AlpacaPortfolio, ApiOperation, IndicatorHistory, IndicatorHistoryCandle, MarketAsset, PaperExecution, Position, RiskDecision, SignalPage, TechnicalIndicatorSnapshot } from '../api/types'
import type { ApiEnvelope } from '../api/types'
import { AllocationChart, ChartUnavailable, DataTag, EmptyState, ErrorNotice, MetricCard, SectionHeader, StatusPill } from '../components/Primitives'

export type DashboardData = {
  health: ApiEnvelope<any>; marketStatus: ApiEnvelope<any>; market: ApiEnvelope<{ assets: MarketAsset[]; count: number }>;
  account: ApiEnvelope<Account>;
  alpaca: ApiEnvelope<AlpacaPortfolio>; alpacaExecution: ApiEnvelope<AlpacaExecutionStatus>;
  alpacaExecutionOrders: ApiEnvelope<{ ledger_source: string; orders: AlpacaExecutionOrder[] }>;
  positions: ApiEnvelope<{ positions?: Position[]; count?: number }>;
  indicators: ApiEnvelope<{ count: number; indicators: TechnicalIndicatorSnapshot[]; source: string }>;
  risk: ApiEnvelope<any>; decisions: ApiEnvelope<{ decisions: RiskDecision[] }>;
  paper: ApiEnvelope<any>; executions: ApiEnvelope<{ executions: PaperExecution[] }>;
  operations: ApiEnvelope<{ operations: ApiOperation[] }>; aiStatus: ApiEnvelope<any>;
  analyses: ApiEnvelope<{ analyses: AiAnalysis[] }>
}
export type Controls = {
  authenticated: boolean; busy: boolean; message?: string;
  refreshAlpaca: () => void;
  controlEngine: (action: 'start' | 'pause' | 'stop') => void;
  controlPaper: (action: 'start' | 'pause' | 'stop') => void;
  controlAlpaca: (action: 'pause' | 'stop' | 'halt') => void;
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

export function OverviewView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const [portfolioSource, setPortfolioSource] = useState<'local' | 'alpaca'>('local')
  const account = data.account.data
  const engine = data.health.data?.engine
  const assets = data.market.data?.assets || []
  const connected = assets.filter((item) => item.connected && item.quote_fresh).length
  const alpaca = data.alpaca.data
  const selectPortfolio = (source: 'local' | 'alpaca') => {
    setPortfolioSource(source)
    if (source === 'alpaca') controls.refreshAlpaca()
  }
  return <>
    <SectionHeader eyebrow="RESUMEN DEL SISTEMA" title="Overview" detail="Vista consolidada del mercado, la cuenta seleccionada y los motores." action={<DataTag tone="paper">{portfolioSource === 'alpaca' ? 'ALPACA PAPER · SOLO LECTURA' : 'QUANTLAB LOCAL · PAPER'}</DataTag>} />
    <section className="panel portfolio-source-panel">
      <div><span className="eyebrow">PORTAFOLIO</span><p className="quiet-note">Elige el origen de cuenta que quieres consultar. Los saldos y registros de cada origen permanecen separados.</p></div>
      <div className="portfolio-source-switch" role="group" aria-label="Origen del portafolio Overview">
        <button type="button" aria-pressed={portfolioSource === 'local'} className={portfolioSource === 'local' ? 'active' : ''} onClick={() => selectPortfolio('local')}>QuantLab Local</button>
        <button type="button" aria-pressed={portfolioSource === 'alpaca'} className={portfolioSource === 'alpaca' ? 'active' : ''} onClick={() => selectPortfolio('alpaca')}>Alpaca Paper</button>
      </div>
    </section>
    {portfolioSource === 'local' ? <>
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
    </> : <AlpacaOverview data={data} portfolio={alpaca} controls={controls} />}
  </>
}

function AlpacaOverview({ data, portfolio, controls }: { data: DashboardData; portfolio?: AlpacaPortfolio; controls: Controls }) {
  if (!controls.authenticated) return <section className="panel"><EmptyState title="Acceso requerido" detail="Inicia sesión como operador para consultar el portafolio real de Alpaca Paper." /></section>
  if (data.alpaca.error) return <section className="panel alpaca-overview"><div className="panel-heading"><div><span className="eyebrow">ALPACA PAPER · CONSULTA DE SOLO LECTURA</span><h2>Portafolio no disponible</h2></div><StatusPill label={alpacaErrorState(data.alpaca.error)} tone="bad" /></div><ErrorNotice>No se pudieron obtener los datos actuales de Alpaca Paper: {data.alpaca.error}. No se muestran saldos locales como sustituto.</ErrorNotice>{data.alpaca.attemptedAt && <p className="quiet-note">Última respuesta: {data.alpaca.attemptedAt.toLocaleString()}.</p>}{data.alpaca.updatedAt && <p className="quiet-note">Última consulta exitosa: {data.alpaca.updatedAt.toLocaleString()}.</p>}<button type="button" className="button-secondary" onClick={controls.refreshAlpaca}>Reintentar consulta</button></section>
  if (!portfolio) return <section className="panel"><EmptyState title={data.alpaca.loading ? 'Consultando Alpaca Paper' : 'Portafolio no disponible'} detail={data.alpaca.loading ? 'Esperando la respuesta del endpoint seguro /alpaca/portfolio.' : 'No hay datos de Alpaca Paper disponibles.'} /></section>

  const account = portfolio.account
  const riskContext = portfolio.risk_context
  const positions = portfolio.positions.items || []
  const orders = portfolio.orders.items || []
  const realizedPnl = riskContext.realized_pnl_complete ? riskContext.realized_pnl : null
  return <div className="alpaca-overview">
    <section className="panel">
      <div className="panel-heading"><div><span className="eyebrow">CUENTA EXTERNA · ALPACA PAPER</span><h2>Resumen del broker</h2></div><div className="panel-heading-actions"><StatusPill label={account.status || 'estado no informado'} tone={account.status === 'ACTIVE' ? 'good' : 'warn'} /><button type="button" className="button-secondary" onClick={controls.refreshAlpaca}>Actualizar</button></div></div>
      <div className="metric-grid five">
        <MetricCard label="Patrimonio · equity" value={`${money(account.equity)} ${account.currency || 'USD'}`} note="dato directo de Alpaca Paper" />
        <MetricCard label="Efectivo · cash" value={`${money(account.cash)} ${account.currency || 'USD'}`} note="dato directo de Alpaca Paper" />
        <MetricCard label="Buying Power" value={`${money(account.buying_power)} ${account.currency || 'USD'}`} note="informativo · no es capital de riesgo" />
        <MetricCard label="P&L no realizado" value={`${money(riskContext.unrealized_pnl)} ${account.currency || 'USD'}`} tone={toneFor(riskContext.unrealized_pnl)} note="contexto reportado por Alpaca" />
        <MetricCard label="P&L realizado" value={realizedPnl == null ? 'N/D' : `${money(realizedPnl)} ${account.currency || 'USD'}`} tone={toneFor(realizedPnl)} note={realizedPnl == null ? 'fills pendientes de conciliación completa' : 'fills y comisiones disponibles'} />
      </div>
      {!riskContext.realized_pnl_complete && <p className="quiet-note">El P&L realizado no está completo según el contexto de fills de Alpaca; se muestra como no disponible.</p>}
      <div className="overview-source-note"><DataTag tone="paper">ALPACA PAPER API</DataTag><span>Actualizado {dateTime(data.alpaca.updatedAt?.toISOString() || account.as_of_utc)} · ledger separado de SQLite local</span></div>
    </section>
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">POSICIONES ABIERTAS</span><h2>{portfolio.positions.count} posiciones</h2></div></div>
      <div className="table-scroll"><table><thead><tr><th>Símbolo</th><th>Cantidad</th><th>Precio promedio</th><th>Valor de mercado</th><th>P&L no realizado</th></tr></thead><tbody>{positions.map((position) => <tr key={position.alpaca_symbol}><td><strong>{position.alpaca_symbol || position.symbol || '—'}</strong></td><td>{number(position.quantity)}</td><td>{money(position.average_entry_price)}</td><td>{money(position.market_value)}</td><td className={toneFor(position.unrealized_pnl) ? `value-${toneFor(position.unrealized_pnl)}` : ''}>{money(position.unrealized_pnl)}</td></tr>)}</tbody></table>{!positions.length && <EmptyState title="Sin posiciones abiertas en Alpaca" detail="La consulta actual del broker no reporta posiciones." />}</div>
    </section>
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">ÓRDENES</span><h2>{portfolio.orders.count} órdenes recientes</h2></div></div>
      <div className="table-scroll"><table><thead><tr><th>ID</th><th>Símbolo</th><th>Lado</th><th>Estado</th><th>Cantidad</th><th>Ejecutada</th><th>Actualizada</th></tr></thead><tbody>{orders.map((order) => <tr key={order.order_id || order.id}><td>{order.order_id || order.id || '—'}</td><td>{order.symbol || '—'}</td><td>{order.side || '—'}</td><td><StatusPill label={order.status || 'desconocido'} tone={order.status === 'filled' ? 'good' : 'neutral'} /></td><td>{number(order.quantity)}</td><td>{number(order.filled_quantity)}</td><td>{dateTime(order.updated_at || order.created_at)}</td></tr>)}</tbody></table>{!orders.length && <EmptyState title="Sin órdenes reportadas" detail="Alpaca Paper no devolvió órdenes para el periodo consultado." />}</div>
    </section>
  </div>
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

const timeframeLabel = (value: string) => ({ Min1: '1m', Min5: '5m', Min15: '15m', Min30: '30m', Hour1: '1H', Min60: '1H' }[value] || value)
const numericValue = (record: Record<string, unknown> | undefined, key: string): number | null => {
  const value = record?.[key]
  return typeof value === 'number' && Number.isFinite(value) ? value : null
}

function SignalCandleChart({ candles, symbol, referencePrice }: {
  candles: IndicatorHistoryCandle[]; symbol: string; referencePrice?: number | null
}) {
  const width = 1000; const height = 390; const left = 62; const right = 18; const top = 22; const priceBottom = 278
  const volumeTop = 314; const volumeBottom = 366; const plotWidth = width - left - right
  const series = [
    { key: 'close', label: 'Precio', color: '#d9e5ee', values: candles.map((candle) => candle.close), width: 0 },
    { key: 'sma_20', label: 'SMA 20', color: '#5dc7d8', values: candles.map((candle) => candle.indicators?.sma_20 ?? null), width: 1.7 },
    { key: 'ema_9', label: 'EMA 9', color: '#e8b85f', values: candles.map((candle) => candle.indicators?.ema_9 ?? null), width: 1.6 },
    { key: 'ema_21', label: 'EMA 21', color: '#a88af2', values: candles.map((candle) => candle.indicators?.ema_21 ?? null), width: 1.6 },
  ]
  const plotValues = candles.flatMap((candle) => [candle.high, candle.low,
    candle.indicators?.sma_20, candle.indicators?.ema_9, candle.indicators?.ema_21,
    referencePrice ?? null].filter((value): value is number => typeof value === 'number' && Number.isFinite(value)))
  if (!candles.length || !plotValues.length) return <EmptyState title="Sin velas cerradas" detail={`No existe historial real disponible para ${symbol} en esta temporalidad.`} />
  const rawMin = Math.min(...plotValues); const rawMax = Math.max(...plotValues)
  const padding = rawMin === rawMax ? Math.max(Math.abs(rawMin) * 0.002, 1e-8) : (rawMax - rawMin) * 0.08
  const min = rawMin - padding; const max = rawMax + padding
  const y = (value: number) => priceBottom - (value - min) / (max - min) * (priceBottom - top)
  const x = (index: number) => left + ((index + 0.5) / candles.length) * plotWidth
  const step = plotWidth / candles.length; const bodyWidth = Math.max(1, Math.min(10, step * 0.62))
  const maxVolume = Math.max(0, ...candles.map((candle) => candle.volume))
  const candleSources = [...new Set(candles.map((candle) => candle.source).filter(Boolean))]
  const sourceLabel = candleSources.length && candleSources.every((source) => source.startsWith('MEXC_SPOT_'))
    ? `MEXC Spot · ${candleSources.map((source) => source.replace('MEXC_SPOT_', '')).join(' + ')}`
    : candleSources.join(' + ') || 'Origen no informado'
  const linePath = (values: Array<number | null>) => {
    let path = ''; let segmentOpen = false
    values.forEach((value, index) => {
      if (typeof value !== 'number' || !Number.isFinite(value)) { segmentOpen = false; return }
      path += `${segmentOpen ? ' L' : 'M'}${x(index).toFixed(2)},${y(value).toFixed(2)}`
      segmentOpen = true
    })
    return path
  }
  const last = candles[candles.length - 1]
  const timeLabel = (value: string) => new Date(value).toLocaleTimeString([], { hour: '2-digit', minute: '2-digit' })
  return <div className="signals-chart-wrap">
    <div className="signals-chart-meta"><div><span>ÚLTIMO CIERRE</span><strong>{money(last.close)} <small>USDT</small></strong></div><div><span>VELA CERRADA</span><strong>{dateTime(last.candle_close_timestamp || last.timestamp)}</strong></div><div><span>BARRAS</span><strong>{candles.length}</strong></div></div>
    <div className="signals-chart-scroll"><svg className="signals-chart" viewBox={`0 0 ${width} ${height}`} role="img" aria-label={`Gráfica de velas reales ${symbol}`}>
      {[0, 1, 2, 3, 4].map((index) => { const value = max - (max - min) * index / 4; const lineY = y(value); return <g key={index}><line x1={left} x2={width - right} y1={lineY} y2={lineY} className="chart-grid-line" /><text x={left - 8} y={lineY + 3} textAnchor="end" className="chart-axis-label">{number(value, 5)}</text></g> })}
      {candles.map((candle, index) => {
        const up = candle.close >= candle.open; const color = up ? '#43c78e' : '#ef6f78'; const cx = x(index)
        const openY = y(candle.open); const closeY = y(candle.close); const bodyY = Math.min(openY, closeY); const bodyHeight = Math.max(1, Math.abs(closeY - openY))
        const volHeight = maxVolume > 0 ? candle.volume / maxVolume * (volumeBottom - volumeTop) : 0
        return <g key={`${candle.timestamp}-${index}`}>
          <line x1={cx} x2={cx} y1={y(candle.high)} y2={y(candle.low)} stroke={color} strokeWidth="1" />
          <rect x={cx - bodyWidth / 2} y={bodyY} width={bodyWidth} height={bodyHeight} fill={color} opacity=".86" />
          {maxVolume > 0 && candle.volume > 0 && <rect x={cx - bodyWidth / 2} y={volumeBottom - volHeight} width={bodyWidth} height={volHeight} fill={color} opacity=".35" />}
        </g>
      })}
      {series.slice(1).map((item) => {
        const path = linePath(item.values)
        return path ? <path key={item.key} d={path} fill="none" stroke={item.color} strokeWidth={item.width} strokeLinejoin="round" strokeLinecap="round" vectorEffect="non-scaling-stroke" /> : null
      })}
      {referencePrice != null && referencePrice >= min && referencePrice <= max && <g><line x1={left} x2={width - right} y1={y(referencePrice)} y2={y(referencePrice)} className="chart-authorized-line" /><text x={width - right - 2} y={y(referencePrice) - 5} textAnchor="end" className="chart-authorized-label">Ref. MEXC de autorización {number(referencePrice, 5)}</text></g>}
      <text x={left} y={height - 6} className="chart-axis-label">{timeLabel(candles[0].timestamp)}</text><text x={width - right} y={height - 6} textAnchor="end" className="chart-axis-label">{timeLabel(last.timestamp)}</text>
      <text x={left} y={volumeTop - 6} className="chart-volume-label">VOLUMEN · DATOS PERSISTIDOS</text>
    </svg></div>
    <div className="signals-chart-legend"><span><i className="legend-candle" /> OHLC</span>{series.slice(1).map((item) => {
      const count = item.values.filter((value) => typeof value === 'number' && Number.isFinite(value)).length
      return <span key={item.key} className={count ? '' : 'legend-unavailable'}><i style={{ background: item.color }} />{item.label}{count ? '' : ' · sin datos'}</span>
    })}<span className="signals-source-label">{sourceLabel}</span><span className={maxVolume > 0 ? '' : 'legend-unavailable'}><i className="legend-volume" />Volumen</span></div>
    {series.slice(1).every((item) => item.values.every((value) => value == null)) && <p className="chart-disclaimer">Hay velas reales, pero no hay suficientes salidas persistidas de indicadores para trazar SMA/EMA en este tramo.</p>}
  </div>
}

export function SignalsView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const snapshots = data.indicators.data?.indicators || []
  const [selectedSymbol, setSelectedSymbol] = useState('')
  const [searchSymbol, setSearchSymbol] = useState('')
  const [interval, setInterval] = useState('')
  const [history, setHistory] = useState<{ data?: IndicatorHistory; error?: string; loading: boolean }>({ loading: false })
  const [refreshHistory, setRefreshHistory] = useState(0)
  const activeMarketSymbols = new Set((data.market.data?.assets || []).map((asset) => asset.symbol))
  const symbols = snapshots.map((item) => item.symbol).filter((item) => Boolean(item) && activeMarketSymbols.has(item)).sort()
  useEffect(() => {
    if (!selectedSymbol && symbols.length) setSelectedSymbol(symbols[0])
    else if (selectedSymbol && !symbols.includes(selectedSymbol)) setSelectedSymbol(symbols[0] || '')
  }, [selectedSymbol, symbols.join('|')])
  const snapshot = snapshots.find((item) => item.symbol === selectedSymbol)
  const marketAsset = data.market.data?.assets.find((asset) => asset.symbol === selectedSymbol)
  const params = new URLSearchParams({ symbol: selectedSymbol, limit: '500' })
  if (interval) params.set('interval', interval)
  useEffect(() => {
    if (!selectedSymbol) { setHistory({ loading: false }); return }
    const controller = new AbortController()
    setHistory((previous) => ({ ...previous, loading: true, error: undefined }))
    apiRequest<IndicatorHistory>(`/signals/indicators/history?${params}`, { signal: controller.signal })
      .then((result) => {
        setHistory({ data: result, loading: false })
        if (!interval && result.interval) setInterval(result.interval)
        else if (interval && !result.available_intervals.includes(interval)) setInterval(result.interval || '')
      })
      .catch((error) => {
        if (!(error instanceof DOMException && error.name === 'AbortError')) setHistory((previous) => ({ ...previous, loading: false, error: error instanceof Error ? error.message : 'Error de conexión' }))
      })
    return () => controller.abort()
  // `params` is derived from the two query keys.
  // eslint-disable-next-line react-hooks/exhaustive-deps
  }, [selectedSymbol, interval, refreshHistory])
  useEffect(() => {
    const timer = window.setInterval(() => setRefreshHistory((value) => value + 1), 15000)
    return () => window.clearInterval(timer)
  }, [])

  const [limit, setLimit] = useState<10 | 25 | 50 | 100>(25)
  const [offset, setOffset] = useState(0)
  const [sortBy, setSortBy] = useState('timestamp')
  const [sortDir, setSortDir] = useState<'asc' | 'desc'>('desc')
  const [queryRefresh, setQueryRefresh] = useState(0)
  const [filters, setFilters] = useState({ search: '', symbol: '', signal: '', strategy: '', price: '', status: '', reason: '', date_from: '', date_to: '' })
  const [result, setResult] = useState<{ data?: SignalPage; error?: string; loading: boolean }>({ loading: true })
  const query = useMemo(() => {
    const params = new URLSearchParams({ limit: String(limit), offset: String(offset), sort_by: sortBy, sort_dir: sortDir })
    Object.entries(filters).forEach(([key, value]) => { if (value) params.set(key, value) })
    return params.toString()
  }, [limit, offset, sortBy, sortDir, filters])
  useEffect(() => {
    const controller = new AbortController()
    setResult((previous) => ({ ...previous, loading: true, error: undefined }))
    const timer = setTimeout(() => {
      apiRequest<SignalPage>(`/signals?${query}`, { signal: controller.signal })
        .then((response) => setResult({ data: response, loading: false }))
        .catch((error) => {
          if (!(error instanceof DOMException && error.name === 'AbortError')) {
            setResult((previous) => ({ ...previous, loading: false, error: error instanceof Error ? error.message : 'Error de conexión' }))
          }
        })
    }, 220)
    return () => { clearTimeout(timer); controller.abort() }
  }, [query, queryRefresh])

  const updateFilter = (key: keyof typeof filters, value: string) => {
    setFilters((current) => ({ ...current, [key]: value }))
    setOffset(0)
  }
  const sort = (field: string) => {
    if (sortBy === field) setSortDir((direction) => direction === 'asc' ? 'desc' : 'asc')
    else { setSortBy(field); setSortDir(field === 'timestamp' || field === 'id' ? 'desc' : 'asc') }
  }
  const sortHeader = (field: string, label: string) => <button className="sort-button" onClick={() => sort(field)} aria-label={`Ordenar por ${label}`} aria-sort={sortBy === field ? (sortDir === 'asc' ? 'ascending' : 'descending') : 'none'}>{label} {sortBy === field ? (sortDir === 'asc' ? '↑' : '↓') : '↕'}</button>
  const rows = result.data?.signals || []
  const total = result.data?.total || 0
  const pageNumber = total ? Math.floor(offset / limit) + 1 : 0
  const pageCount = total ? Math.ceil(total / limit) : 0
  const filteredSymbols = symbols.filter((item) => item.toLowerCase().includes(searchSymbol.trim().toLowerCase()))
  const riskDecision = snapshot?.signal_id ? data.decisions.data?.decisions.find((item) => item.signal_id === snapshot.signal_id) : undefined
  const alpacaDecision = snapshot?.signal_id ? data.alpacaExecutionOrders.data?.orders.find((item) => item.signal_id === snapshot.signal_id) : undefined
  const riskValues = (alpacaDecision?.values || riskDecision?.values) as Record<string, unknown> | undefined
  const riskApproved = alpacaDecision ? alpacaDecision.decision === 'AUTHORIZED' : riskDecision?.decision === 'AUTHORIZED'
  const riskReason = alpacaDecision?.reason || riskDecision?.reason
  const riskQuantity = alpacaDecision?.quantity || numericValue(riskValues, 'authorized_quantity') || riskDecision?.reserved_quantity || null
  const riskEntry = numericValue(riskValues, alpacaDecision ? 'alpaca_execution_reference_usd' : 'market_price')
  const chartReference = alpacaDecision && riskApproved
    ? numericValue(riskValues, 'mexc_reference_price_usdt') : riskDecision && riskApproved ? riskEntry : null
  const candleRows = history.data?.symbol === selectedSymbol ? history.data.candles : []
  const indicatorValues = snapshot?.indicators || {}
  const lowerIndicators = [
    { label: 'RSI 14', value: indicatorValues.rsi_14, format: 'plain' },
    { label: 'Volatilidad 20', value: indicatorValues.historical_volatility_20, format: 'percent' },
    { label: 'Momentum 10', value: indicatorValues.momentum_10, format: 'percent' },
    { label: 'Volumen último', value: candleRows.at(-1)?.volume, format: 'volume' },
  ] as const
  const reasonShort = (reason?: string | null) => {
    if (!reason) return 'Sin motivo persistido.'
    const known: Record<string, string> = {
      historial_minuto_con_huecos: 'Hay huecos en las velas Min1; no se valida una entrada.',
      condiciones_de_entrada_no_cumplidas: 'Los filtros de entrada técnica no se cumplieron.',
      datos_atrasados: 'La cotización no cumple la frescura requerida.',
    }
    return known[reason] || reason.replaceAll('_', ' ')
  }
  return <><SectionHeader eyebrow="ESTACIÓN DE ANÁLISIS · TECHNICAL_V1" title="Signals" detail="Señales y datos de mercado persistidos. La pantalla es informativa y no envía órdenes." action={<DataTag tone="live">MEXC SPOT · SOLO LECTURA</DataTag>} />
    <section className="panel signals-terminal-panel">
      <div className="signal-assets-toolbar"><div className="signal-search"><span>⌕</span><input aria-label="Buscar activo de señales" placeholder="Buscar activo…" value={searchSymbol} onChange={(event) => setSearchSymbol(event.target.value)} /></div><div className="signal-assets-strip" role="tablist" aria-label="Activos con señal persistida">
        {filteredSymbols.map((item) => { const itemSnapshot = snapshots.find((row) => row.symbol === item); const quality = data.market.data?.assets.find((asset) => asset.symbol === item)?.data_quality_status
          return <button key={item} type="button" role="tab" aria-selected={selectedSymbol === item} className={`signal-asset-tab ${selectedSymbol === item ? 'selected' : ''}`} onClick={() => { setSelectedSymbol(item); setInterval('') }}><span className={`activity-indicator ${quality === 'FRESH' ? 'active' : quality === 'LOW_ACTIVITY' ? 'limited' : ''}`} /><strong>{item}</strong><StatusPill label={itemSnapshot?.signal || 'N/D'} tone={itemSnapshot?.signal === 'BUY' ? 'good' : itemSnapshot?.signal === 'SELL' ? 'bad' : 'neutral'} /></button>
        })}
        {!filteredSymbols.length && <span className="muted">No hay activos reales con señales persistidas que coincidan.</span>}
      </div></div>
      <div className="signals-analysis-layout">
        <section className="signals-chart-panel"><div className="signals-chart-heading"><div><span className="eyebrow">PRECIO · VELAS CERRADAS</span><h2>{selectedSymbol || 'Selecciona un activo'} <small>/ USDT</small></h2></div><div className="timeframe-picker" aria-label="Temporalidad">
          {(history.data?.available_intervals || []).filter((item) => ['Min1', 'Min5', 'Min15', 'Min30', 'Hour1', 'Min60'].includes(item)).map((item) => <button key={item} type="button" aria-pressed={(history.data?.interval || interval) === item} className={(history.data?.interval || interval) === item ? 'active' : ''} onClick={() => setInterval(item)}>{timeframeLabel(item)}</button>)}
          {!history.data?.available_intervals.length && <span className="muted">1m sin historial</span>}
        </div></div>
          {history.error && <ErrorNotice>No se pudo cargar el historial real: {history.error}</ErrorNotice>}
          {history.loading && !candleRows.length ? <div className="signal-chart-loading"><span className="spinner" /> Consultando velas persistidas…</div> : <SignalCandleChart candles={candleRows} symbol={selectedSymbol} referencePrice={chartReference} />}
          <div className="indicator-strip">{lowerIndicators.map((item) => { const available = typeof item.value === 'number' && Number.isFinite(item.value); const shown = !available ? 'Sin datos' : item.format === 'percent' ? `${number(item.value! * 100, 4)}%` : item.format === 'volume' ? number(item.value!, 4) : number(item.value!, 4)
            return <div className="indicator-compact" key={item.label}><span>{item.label}</span><strong>{shown}</strong></div> })}</div>
          <p className="table-foot">Fuente: {history.data?.source || 'esperando respuesta'} · solo velas cerradas; SMA/EMA proceden de salidas guardadas por Signal Engine. No hay MACD, Bollinger Bands ni VWAP persistidos por la estrategia actual.</p>
        </section>
        <aside className="signal-side-panels">
          <section className="signal-side-card"><div className="signal-side-title"><span className="eyebrow">SEÑAL ACTUAL</span><StatusPill label={marketAsset?.data_quality_status || 'Estado no disponible'} tone={marketAsset?.data_quality_status === 'FRESH' ? 'good' : marketAsset?.data_quality_status === 'LOW_ACTIVITY' ? 'warn' : marketAsset?.data_quality_status === 'STALE' || marketAsset?.data_quality_status === 'DISCONNECTED' ? 'bad' : 'neutral'} /></div>
            <div className={`signal-hero signal-${(snapshot?.signal || 'HOLD').toLowerCase()}`}><strong>{snapshot?.signal || 'Sin datos'}</strong><span>{snapshot?.strategy || 'technical_v1'}</span></div>
            <p className="signal-reason">{reasonShort(snapshot?.reason)}</p>
            <div className="signal-side-meta"><div><span>Última vela cerrada</span><b>{snapshot?.candle_timestamp ? dateTime(snapshot.candle_timestamp) : 'Sin datos'}</b></div><div><span>Datos de mercado</span><b>{marketAsset?.data_quality_reason || marketAsset?.data_quality_status || 'Estado no disponible'}</b></div></div>
          </section>
          <section className="signal-side-card risk-decision-card"><div className="signal-side-title"><span className="eyebrow">RISK MANAGER</span><DataTag tone={alpacaDecision ? 'paper' : 'history'}>{alpacaDecision ? 'ALPACA PAPER' : riskDecision ? 'QUANTLAB LOCAL' : 'SIN AUTORIZACIÓN'}</DataTag></div>
            {(alpacaDecision || riskDecision) ? <><div className="risk-verdict"><StatusPill label={riskApproved ? 'APROBADO' : 'RECHAZADO'} tone={riskApproved ? 'good' : 'bad'} /><strong>{riskReason || 'Sin motivo reportado'}</strong></div>
              <div className="risk-facts"><div><span>Tamaño</span><b>{riskQuantity == null ? 'Sin datos' : number(riskQuantity)} {alpacaDecision ? (alpacaDecision.symbol || '') : (snapshot?.symbol || '')}</b></div><div><span>Precio de referencia</span><b>{riskEntry == null ? 'Sin datos' : `${money(riskEntry)} ${alpacaDecision ? 'USD' : 'USDT'}`}</b></div><div><span>Stop loss</span><b>{numericValue(riskValues, 'stop_loss') == null ? 'No definido' : money(numericValue(riskValues, 'stop_loss'))}</b></div><div><span>Take profit</span><b>{numericValue(riskValues, 'take_profit') == null ? 'No definido' : money(numericValue(riskValues, 'take_profit'))}</b></div><div><span>Riesgo monetario</span><b>{numericValue(riskValues, 'risk_amount_usd') == null ? 'Sin dato del motor' : money(numericValue(riskValues, 'risk_amount_usd'))}</b></div><div><span>Riesgo / beneficio</span><b>{numericValue(riskValues, 'risk_reward_ratio') == null ? 'No definido' : number(numericValue(riskValues, 'risk_reward_ratio'), 2)}</b></div></div>
              {alpacaDecision && <p className="risk-ledger-note">Autorización consultiva del ledger Alpaca. Esta vista no ejecuta órdenes.</p>}
            </> : <div className="no-risk-authorization"><strong>Sin operación</strong><span>No hay autorización persistida para esta señal.</span></div>}
          </section>
        </aside>
      </div>
    </section>
    <section className="panel signals-panel">
      <div className="toolbar signals-toolbar"><input aria-label="Búsqueda general de señales" placeholder="Buscar en símbolo, señal, estrategia y motivo…" value={filters.search} onChange={(event) => updateFilter('search', event.target.value)} /><label>Filas<select aria-label="Registros por página" value={limit} onChange={(event) => { setLimit(Number(event.target.value) as typeof limit); setOffset(0) }}><option value={10}>10</option><option value={25}>25</option><option value={50}>50</option><option value={100}>100</option></select></label><span className="muted">{total.toLocaleString()} señales · página {pageNumber || '—'} de {pageCount || '—'}</span><button className="button-secondary" onClick={() => setQueryRefresh((value) => value + 1)}>Actualizar</button></div>
      {result.error && <ErrorNotice>No se pudo consultar el historial de señales: {result.error}</ErrorNotice>}
      <div className="table-scroll signals-table-scroll"><table className="signals-table"><thead>
        <tr><th>{sortHeader('symbol', 'Símbolo')}</th><th>{sortHeader('signal', 'Señal')}</th><th>{sortHeader('strategy', 'Estrategia')}</th><th>{sortHeader('price', 'Precio')}</th><th>{sortHeader('reason', 'Motivo')}</th><th>{sortHeader('status', 'Estado Risk')}</th><th>{sortHeader('timestamp', 'Fecha')}</th><th>Acción</th></tr>
        <tr className="column-filters"><th><input aria-label="Filtrar símbolo" placeholder="Símbolo" value={filters.symbol} onChange={(event) => updateFilter('symbol', event.target.value)} /></th><th><select aria-label="Filtrar tipo de señal" value={filters.signal} onChange={(event) => updateFilter('signal', event.target.value)}><option value="">BUY/SELL/HOLD</option><option>BUY</option><option>SELL</option><option>HOLD</option></select></th><th><input aria-label="Filtrar estrategia" placeholder="Estrategia" value={filters.strategy} onChange={(event) => updateFilter('strategy', event.target.value)} /></th><th><input aria-label="Filtrar precio" placeholder="Precio" value={filters.price} onChange={(event) => updateFilter('price', event.target.value)} /></th><th><input aria-label="Filtrar motivo" placeholder="Motivo" value={filters.reason} onChange={(event) => updateFilter('reason', event.target.value)} /></th><th><select aria-label="Filtrar estado de riesgo" value={filters.status} onChange={(event) => updateFilter('status', event.target.value)}><option value="">Todos</option><option value="AUTHORIZED">Autorizada</option><option value="REJECTED">Rechazada</option><option value="PENDING">Sin decisión</option></select></th><th><div className="date-filter"><input aria-label="Fecha desde" type="date" value={filters.date_from} onChange={(event) => updateFilter('date_from', event.target.value)} /><input aria-label="Fecha hasta" type="date" value={filters.date_to} onChange={(event) => updateFilter('date_to', event.target.value)} /></div></th><th><button className="tiny-button" onClick={() => { setFilters({ search: '', symbol: '', signal: '', strategy: '', price: '', status: '', reason: '', date_from: '', date_to: '' }); setOffset(0) }}>Limpiar</button></th></tr>
      </thead><tbody>{rows.map((signal) => {
        const details = signal.details || {}
        const decision = signal.risk_decision
        const rawPrice = (details.price ?? null) as number | null
        return <tr key={signal.id}><td><strong>{signal.symbol}</strong></td><td><StatusPill label={signal.signal} tone={signal.signal === 'BUY' ? 'good' : signal.signal === 'SELL' ? 'bad' : 'neutral'} /></td><td>{signal.model || 'Sin datos'}</td><td>{money(rawPrice)}</td><td className="signal-reason-cell">{String(details.reason || 'Sin datos')}</td><td>{decision ? <StatusPill label={decision.decision === 'AUTHORIZED' ? 'autorizada' : `rechazada · ${decision.reason}`} tone={decision.decision === 'AUTHORIZED' ? 'good' : 'warn'} /> : <span className="muted">sin decisión</span>}</td><td>{dateTime(signal.timestamp)}</td><td><button className="tiny-button" disabled={!controls.authenticated || controls.busy} onClick={() => void controls.analyze('signal', signal.id)}>Explicar</button></td></tr>
      })}</tbody></table>{!rows.length && <EmptyState title={result.loading ? 'Consultando señales…' : 'Sin señales para estos filtros'} detail={result.error || 'Ajusta los filtros o espera nuevas señales de Signal Engine.'} />}</div>
      <div className="signals-pagination"><span>{total ? `${(offset + 1).toLocaleString()}–${Math.min(offset + rows.length, total).toLocaleString()} de ${total.toLocaleString()}` : '0 registros'}</span><div><button className="button-secondary" disabled={result.loading || offset <= 0} onClick={() => setOffset((value) => Math.max(0, value - limit))}>Anterior</button><button className="button-secondary" disabled={result.loading || !result.data?.has_more} onClick={() => setOffset((value) => value + limit)}>Siguiente</button></div></div>
    </section>
  </>
}

export function IndicatorsView({ data }: { data: DashboardData }) {
  const snapshots = data.indicators.data?.indicators || []
  const assets = data.market.data?.assets.map((asset) => asset.symbol) || []
  const symbols = [...new Set([...assets, ...snapshots.map((item) => item.symbol)])].sort()
  const [symbol, setSymbol] = useState('')
  useEffect(() => { if (!symbol && symbols.length) setSymbol(symbols[0]) }, [symbol, symbols.join('|')])
  const snapshot = snapshots.find((item) => item.symbol === symbol)
  const values = snapshot?.indicators || {}
  const indicatorCards = [
    ['Precio', snapshot?.price, 'price'], ['SMA 20', values.sma_20, 'price'],
    ['EMA 9', values.ema_9, 'price'], ['EMA 21', values.ema_21, 'price'],
    ['RSI 14', values.rsi_14, 'plain'], ['Volatilidad histórica 20', values.historical_volatility_20, 'percent'],
    ['Momentum 10', values.momentum_10, 'percent'],
  ] as const
  return <><SectionHeader eyebrow="SALIDA PERSISTIDA DE SIGNAL ENGINE" title="Technical Indicators" detail="Indicadores de la última señal guardada por símbolo. La interfaz no calcula ni aproxima valores." action={<DataTag tone="history">MIN1 · VELA CERRADA</DataTag>} />
    <section className="panel"><div className="indicator-toolbar"><label>Activo<select aria-label="Seleccionar activo" value={symbol} onChange={(event) => setSymbol(event.target.value)}><option value="">Seleccionar activo</option>{symbols.map((item) => <option key={item} value={item}>{item}</option>)}</select></label><div><span className="eyebrow">TEMPORALIDAD</span><strong>{snapshot?.interval || 'Min1'}</strong></div><div><span className="eyebrow">ÚLTIMA VELA</span><strong>{snapshot?.candle_timestamp ? dateTime(snapshot.candle_timestamp) : 'Sin datos'}</strong></div><div><span className="eyebrow">ESTRATEGIA</span><strong>{snapshot?.strategy || 'Sin datos'}</strong></div><div><span className="eyebrow">SEÑAL</span><strong>{snapshot?.signal || 'Sin datos'}</strong></div></div>
      {data.indicators.error && <ErrorNotice>No se pudieron consultar los indicadores persistidos: {data.indicators.error}</ErrorNotice>}
      <div className="metric-grid four indicator-grid">{indicatorCards.map(([label, value, format]) => {
        const valid = typeof value === 'number' && Number.isFinite(value)
        const display = valid ? format === 'price' ? `${money(value)} USDT` : format === 'percent' ? `${number(value * 100, 4)}%` : number(value, 4) : 'Sin datos'
        return <MetricCard key={label} label={label} value={display} note={snapshot?.symbol || symbol || 'Selecciona un activo'} />
      })}</div>
      {!symbols.length && <EmptyState title="Sin activos disponibles" detail={data.market.error || 'Market Data no informa símbolos configurados.'} />}
      {symbol && !snapshot && <p className="quiet-note">Signal Engine aún no ha persistido indicadores para {symbol}; los valores se muestran como “Sin datos”.</p>}
      <p className="table-foot">Fuente: {data.indicators.data?.source || 'esperando respuesta'} · salida almacenada por Signal Engine · cierre Min1 reportado: {snapshot?.candle_timestamp || 'Sin datos'}.</p>
    </section>
  </>
}

export function PortfolioView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const positions = data.positions.data?.positions || []
  const account = data.account.data
  const netPnl = account && Number.isFinite(account.total_value) && Number.isFinite(account.initial_capital)
    ? account.total_value - account.initial_capital : null
  const allocation = positions.map((position) => ({ symbol: position.symbol, value: position.mark_price != null ? position.mark_price * position.quantity : position.cost_basis }))
  const alpaca = data.alpaca.data
  return <><SectionHeader eyebrow="ALPACA PAPER · EJECUCIÓN EXTERNA" title="Portfolio" detail="La cuenta Alpaca es la fuente de verdad de sus saldos, posiciones, fills y P&L. La cuenta SQLite local permanece separada." action={<DataTag tone="paper">PAPER ONLY</DataTag>} />
    <section className="panel">
      <div className="panel-heading"><div><span className="eyebrow">CUENTA EXTERNA · ALPACA PAPER</span><h2>Fuente de verdad del broker</h2></div><StatusPill label={alpaca?.account.crypto_status || (data.alpaca.error ? 'no disponible' : 'requiere acceso')} tone={alpaca?.account.crypto_status === 'ACTIVE' ? 'good' : 'warn'} /></div>
      <p className="quiet-note">Lectura de cuenta desde Alpaca Paper. Decisiones, IDs de orden, fills y fees externos se conservan en una SQLite aparte; no se mezclan con paper_50000.</p>
      {data.alpaca.error && <><ErrorNotice>Alpaca Paper no disponible: {data.alpaca.error}</ErrorNotice>{data.alpaca.attemptedAt && <p className="quiet-note">Última respuesta: {data.alpaca.attemptedAt.toLocaleString()}.</p>}{data.alpaca.updatedAt && <p className="quiet-note">Última consulta exitosa: {data.alpaca.updatedAt.toLocaleString()}.</p>}</>}
      {alpaca && <>
        <div className="metric-grid six">
          <MetricCard label="Estado de cuenta" value={alpaca.account.status || '—'} note="host Paper" />
          <MetricCard label="Efectivo Alpaca" value={`${money(alpaca.account.cash)} ${alpaca.account.currency || 'USD'}`} />
          <MetricCard label="Patrimonio Alpaca" value={`${money(alpaca.account.equity)} ${alpaca.account.currency || 'USD'}`} />
          <MetricCard label="Buying Power" value={`${money(alpaca.account.buying_power)} ${alpaca.account.currency || 'USD'}`} note="no se usa como capital de riesgo" />
          <MetricCard label="Capital máximo de riesgo" value={`${money(alpaca.risk_context.risk_capital_limit)} USD`} note="límite explícito de QuantLab" />
          <MetricCard label="Activos elegibles" value={`${alpaca.assets.eligible_count} / ${alpaca.assets.count}`} note="par exacto, activo y tradable" />
        </div>
        <p className="quiet-note">Contexto de riesgo: {alpaca.risk_context.usable_for_risk ? 'datos disponibles' : `no utilizable · ${alpaca.risk_context.reason}`} · equity de riesgo {money(alpaca.risk_context.risk_equity)} USD · exposición {money(alpaca.risk_context.portfolio_exposure)} USD · PnL no realizado {money(alpaca.risk_context.unrealized_pnl)} USD · PnL realizado {alpaca.risk_context.realized_pnl_complete ? money(alpaca.risk_context.realized_pnl) : 'pendiente de reconciliar fills'}.</p>
        {alpaca.risk_context.market_quotes_error && <ErrorNotice>El feed de cotizaciones Alpaca no está disponible: {alpaca.risk_context.market_quotes_error}. Sin bid/ask reciente no se puede autorizar una orden.</ErrorNotice>}
        <p className="quiet-note">Cotizaciones Alpaca USD recibidas: {alpaca.risk_context.market_quote_count ?? 0}/{alpaca.assets.count}. Cada señal requiere validar frescura y bid/ask del símbolo en ese momento. MEXC conserva la fuente de análisis y su precio USDT no se trata como USD.</p>
        {!alpaca.risk_context.realized_pnl_complete && <ErrorNotice>El Risk Manager debe bloquear decisiones que dependan del PnL realizado hasta reconciliar todos los fills y fees. Buying Power se ignora; la referencia de capital está limitada a 50,000 USD.</ErrorNotice>}
        <div className="table-scroll"><table><thead><tr><th>MEXC</th><th>Alpaca</th><th>Elegibilidad actual</th><th>Motivo</th></tr></thead><tbody>{alpaca.assets.assets.map((asset) => <tr key={asset.mexc_symbol}><td>{asset.mexc_symbol}</td><td>{asset.alpaca_symbol}</td><td><StatusPill label={asset.eligible ? 'tradable' : 'excluido'} tone={asset.eligible ? 'good' : 'warn'} /></td><td>{asset.reason}</td></tr>)}</tbody></table></div>
        <div className="table-scroll"><table><thead><tr><th>Posición Alpaca</th><th>MEXC equivalente</th><th>Cantidad</th><th>Precio promedio</th><th>Valor de mercado</th><th>PnL no realizado</th></tr></thead><tbody>{alpaca.positions.items.map((position) => <tr key={position.alpaca_symbol}><td>{position.alpaca_symbol}</td><td>{position.mexc_symbol || 'sin equivalencia'}</td><td>{number(position.quantity)}</td><td>{money(position.average_entry_price)}</td><td>{money(position.market_value)}</td><td>{money(position.unrealized_pnl)}</td></tr>)}</tbody></table>{!alpaca.positions.count && <EmptyState title="Sin posiciones Alpaca" detail="La consulta externa no reporta posiciones abiertas." />}</div>
        <div className="table-scroll"><table><thead><tr><th>Orden Alpaca</th><th>Par</th><th>Lado</th><th>Estado</th><th>Cantidad</th><th>Ejecutada</th><th>Creada</th></tr></thead><tbody>{alpaca.orders.items.map((order) => <tr key={order.order_id}><td>{order.order_id}</td><td>{order.symbol}</td><td>{order.side}</td><td><StatusPill label={order.status} tone={order.status === 'filled' ? 'good' : 'warn'} /></td><td>{number(order.quantity)}</td><td>{number(order.filled_quantity)}</td><td>{dateTime(order.created_at)}</td></tr>)}</tbody></table>{!alpaca.orders.count && <EmptyState title="Sin órdenes Alpaca" detail="La consulta Paper no reporta órdenes en el límite consultado." />}</div>
        <div className="table-scroll"><table><thead><tr><th>Fill ID</th><th>Orden</th><th>Par</th><th>Lado</th><th>Cantidad</th><th>Precio</th><th>Hora</th></tr></thead><tbody>{alpaca.fills.items.map((fill) => <tr key={fill.activity_id}><td>{fill.activity_id}</td><td>{fill.order_id}</td><td>{fill.symbol}</td><td>{fill.side}</td><td>{number(fill.quantity)}</td><td>{money(fill.price)}</td><td>{dateTime(fill.transaction_time)}</td></tr>)}</tbody></table>{!alpaca.fills.count && <EmptyState title="Sin fills Alpaca" detail="No hay ejecuciones externas que conciliar." />}</div>
        <p className="table-foot">Actualizado {dateTime(alpaca.account.as_of_utc)} · ledger: Alpaca Paper API · la cuenta SQLite local se muestra abajo por separado.</p>
      </>}
      {!alpaca && !data.alpaca.error && <EmptyState title="Alpaca Paper requiere acceso" detail="Inicia sesión como operador para consultar la cuenta externa." />}
    </section>
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">EJECUCIÓN ALPACA</span><h2>Motor opt-in</h2></div><StatusPill label={data.alpacaExecution.data?.state || 'no disponible'} tone={data.alpacaExecution.data?.running ? 'good' : 'neutral'} /></div>
      <p className="quiet-note">Inicio al reiniciar FastAPI: desactivado. Configuración habilitada: {data.alpacaExecution.data?.enabled_by_configuration ? 'sí' : 'no'} · ledger separado: {data.alpacaExecution.data?.ledger || 'sin inicializar'} · autorizaciones pendientes {data.alpacaExecution.data?.pending ?? '—'} · fills registrados {data.alpacaExecution.data?.fills ?? '—'} · fees {data.alpacaExecution.data?.fees ?? '—'}.</p>
      {data.alpacaExecution.error && <ErrorNotice>Estado del ejecutor Alpaca no disponible: {data.alpacaExecution.error}</ErrorNotice>}
      {data.alpacaExecution.data?.last_error && <ErrorNotice>Último error del ejecutor: {data.alpacaExecution.data.last_error}</ErrorNotice>}
      {data.alpacaExecution.data?.running && <div className="button-row"><button className="button-secondary" disabled={!controls.authenticated || controls.busy} onClick={() => controls.controlAlpaca('pause')}>Pausar ejecución</button><button className="button-danger" disabled={!controls.authenticated || controls.busy} onClick={() => { if (window.confirm('¿Detener Alpaca Paper y solicitar cancelación de sus órdenes pendientes?')) controls.controlAlpaca('halt') }}>Parada inmediata</button></div>}
      <p className="quiet-note">Habilitar el inicio automático de órdenes requiere autorización operativa independiente. El motor no se inicia al cargar la aplicación ni al reiniciar FastAPI.</p>
      <div className="table-scroll"><table><thead><tr><th>Señal</th><th>Activo</th><th>Lado</th><th>Decisión</th><th>Estado</th><th>Motivo</th><th>Ejecutada</th><th>Fill promedio</th><th>Actualizada</th></tr></thead><tbody>{(data.alpacaExecutionOrders.data?.orders || []).map((order) => <tr key={order.id}><td>{order.signal_id}</td><td><strong>{order.symbol}</strong></td><td>{order.side}</td><td>{order.decision}</td><td><StatusPill label={order.status} tone={order.status === 'FILLED' ? 'good' : order.status === 'REJECTED' ? 'bad' : 'neutral'} /></td><td>{order.reason}</td><td>{number(order.filled_quantity)}</td><td>{money(order.filled_average_price)}</td><td>{dateTime(order.updated_at)}</td></tr>)}</tbody></table>{!(data.alpacaExecutionOrders.data?.orders.length) && <EmptyState title="Sin decisiones Alpaca" detail="El ledger independiente no contiene autorizaciones ni órdenes." />}</div>
    </section>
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

type HealthTone = 'good' | 'warn' | 'bad' | 'unknown'
type HealthStage = { name: string; state: string; detail: string; tone: HealthTone }
function stateTone(state?: string | null): HealthTone {
  if (!state) return 'unknown'
  const value = state.toLowerCase()
  if (['error', 'failed', 'disconnected', 'unavailable', 'degraded'].some((part) => value.includes(part))) return 'bad'
  if (['stale', 'low_activity', 'reconnecting', 'paused', 'warning'].some((part) => value.includes(part))) return 'warn'
  if (['running', 'connected', 'subscribed', 'ok', 'active', 'available', 'acknowledged', 'operativo'].some((part) => value.includes(part))) return 'good'
  if (['stopped', 'disabled', 'not_installed', 'not_available'].some((part) => value.includes(part))) return 'unknown'
  return 'unknown'
}
function alpacaErrorState(error?: string): string {
  if (!error) return 'Estado no disponible'
  if (error.startsWith('Alpaca Paper no respondió')) return 'Tiempo de espera agotado'
  if (error.startsWith('No se pudo establecer conexión')) return 'Sin conexión'
  if (error.startsWith('Alpaca Paper rechazó')) return 'Autenticación o permisos'
  if (error.startsWith('Alpaca Paper limitó')) return 'Límite temporal del proveedor'
  if (error.startsWith('Alpaca Paper respondió')) return 'Error del proveedor'
  if (error.startsWith('Alpaca Paper devolvió')) return 'Respuesta inválida'
  return 'Error de consulta'
}
function combineTone(...tones: HealthTone[]): HealthTone {
  if (tones.includes('bad')) return 'bad'
  if (tones.includes('unknown')) return 'unknown'
  if (tones.includes('warn')) return 'warn'
  return 'good'
}
function HealthNode({ stage }: { stage: HealthStage }) {
  return <div className={`health-node health-${stage.tone}`}><div className="health-node-head"><span className="health-node-indicator" /><strong>{stage.name}</strong></div><StatusPill label={stage.state} tone={stage.tone === 'unknown' ? 'neutral' : stage.tone} /><small>{stage.detail}</small></div>
}
function HealthEdge({ label, tone }: { label: string; tone: HealthTone }) {
  return <div className={`health-edge health-edge-${tone}`} aria-label={`${label}: ${tone === 'unknown' ? 'Estado no disponible' : tone}`}><span className="health-edge-line"><i /></span><small>{label}</small></div>
}

export function SystemHealthView({ data, controls }: { data: DashboardData; controls: Controls }) {
  const health = data.health.data; const marketStatus = data.marketStatus.data
  const assets = data.market.data?.assets || []
  const qualityCounts = assets.reduce<Record<string, number>>((counts, asset) => {
    const quality = asset.data_quality_status || 'DISCONNECTED'
    counts[quality] = (counts[quality] || 0) + 1
    return counts
  }, {})
  const acked = assets.filter((asset) => asset.subscription_status?.toLowerCase() === 'acknowledged').length
  const confirmedByData = assets.filter((asset) => asset.subscription_status?.toLowerCase() === 'confirmed_by_data').length
  const ackFailed = assets.filter((asset) => asset.subscription_status?.toLowerCase() === 'rejected' || !!asset.subscription_error).length
  const marketConnection = marketStatus?.connection_status || health?.engine?.market_connection
  const marketTone = data.marketStatus.error ? 'bad' : !marketConnection || marketConnection === 'stopped' ? 'unknown'
    : assets.length === 0 ? 'warn'
    : stateTone(marketConnection) === 'good' && (qualityCounts.FRESH || 0) === assets.length && acked === assets.length ? 'good' : stateTone(marketConnection) === 'bad' ? 'bad' : 'warn'
  const marketStage: HealthStage = { name: 'MEXC Spot', state: marketConnection || 'Estado no disponible', tone: marketTone,
    detail: `${assets.length} símbolos · ACK ${acked}/${assets.length} · confirmados por datos ${confirmedByData} · FRESH ${qualityCounts.FRESH || 0} · baja actividad ${qualityCounts.LOW_ACTIVITY || 0} · stale ${qualityCounts.STALE || 0} · desconectados ${qualityCounts.DISCONNECTED || 0}${ackFailed ? ` · ACK fallidos ${ackFailed}` : ''}` }
  const engineState = health?.engine?.state || 'Estado no disponible'
  const marketDataStage: HealthStage = { name: 'Market Data', state: engineState, tone: data.health.error ? 'bad' : stateTone(engineState), detail: `WebSocket: ${marketConnection || 'sin telemetría'} · ${qualityCounts.FRESH || 0} cotizaciones FRESH` }
  const signalState = health?.engine?.signal_engine?.state
  const signalStage: HealthStage = { name: 'Signal Engine', state: signalState || 'Estado no disponible', tone: data.health.error ? 'bad' : stateTone(signalState), detail: health?.engine?.signal_engine?.last_error || 'Análisis de cierres Min1 según requisitos de estrategia' }
  const riskState = data.risk.error ? 'Error de consulta' : data.risk.data ? (data.risk.data.emergency_stop?.mode || 'Disponible') : 'Estado no disponible'
  const riskStage: HealthStage = { name: 'Risk Manager', state: riskState, tone: data.risk.error ? 'bad' : data.risk.data ? 'good' : 'unknown', detail: data.risk.data ? 'Endpoint respondió · decisiones deterministas' : data.risk.error || 'Sin telemetría disponible' }
  const alpaca = data.alpaca.data
  const lastAlpacaSuccess = data.alpaca.updatedAt ? `Última consulta exitosa: ${data.alpaca.updatedAt.toLocaleTimeString()}` : 'Sin consulta exitosa previa en esta sesión'
  const lastAlpacaAttempt = data.alpaca.attemptedAt ? `Última respuesta: ${data.alpaca.attemptedAt.toLocaleTimeString()}` : 'Sin respuesta registrada'
  const alpacaStage: HealthStage = { name: 'Alpaca Paper API', state: data.alpaca.error ? alpacaErrorState(data.alpaca.error) : alpaca?.account.status || 'Estado no disponible', tone: data.alpaca.error ? 'bad' : alpaca ? stateTone(alpaca.account.status || 'connected') : 'unknown', detail: data.alpaca.error ? `${data.alpaca.error} · ${lastAlpacaAttempt} · ${lastAlpacaSuccess}` : alpaca ? `Portafolio consultado · ${alpaca.account.currency || 'USD'} · solo endpoint Paper` : 'Requiere autenticación de operador' }
  const riskAuthorization = data.alpacaExecution.data?.risk_authorization_enabled
  const riskToAlpacaTone: HealthTone = data.alpacaExecution.error ? 'bad' : riskAuthorization === true && alpaca ? 'good' : riskAuthorization === false ? 'unknown' : 'unknown'
  const systemStages: HealthStage[] = [
    { name: 'FastAPI', state: data.health.error ? 'No responde' : health?.status || 'Estado no disponible', tone: data.health.error ? 'bad' : stateTone(health?.status), detail: data.health.error || (health?.control_auth ? `Autenticación ${health.control_auth}` : 'Sin respuesta del backend') },
    { name: 'SQLite', state: health?.database || 'Estado no disponible', tone: data.health.error ? 'bad' : stateTone(health?.database), detail: 'Comprobación de conexión reportada por /health' },
    { name: 'Frontend', state: 'Interfaz cargada', tone: 'good', detail: 'Dashboard React activo en esta sesión del navegador' },
  ]
  const quantLabStages: HealthStage[] = [
    signalStage,
    riskStage,
    { name: 'Paper Trading local', state: data.paper.error ? 'Error de consulta' : data.paper.data?.state || 'Estado no disponible', tone: data.paper.error ? 'bad' : stateTone(data.paper.data?.state), detail: data.paper.data?.last_error || (data.paper.data ? `Cuenta local ${data.paper.data.account_id || health?.paper_account_id || '—'} · solo simulación SQLite` : 'Requiere autenticación de operador') },
  ]
  const mexcStages = [marketStage, marketDataStage]
  const alpacaStages = [
    alpacaStage,
    { name: 'Consulta de portafolio', state: data.alpaca.error ? alpacaErrorState(data.alpaca.error) : alpaca ? 'Actualizada' : 'Estado no disponible', tone: data.alpaca.error ? 'bad' as const : alpaca ? 'good' as const : 'unknown' as const, detail: data.alpaca.error ? `${data.alpaca.error} · ${lastAlpacaAttempt} · ${lastAlpacaSuccess}` : data.alpaca.updatedAt ? `Última respuesta correcta ${data.alpaca.updatedAt.toLocaleTimeString()}` : 'No hay respuesta de consulta' },
    { name: 'Ejecutor Alpaca', state: data.alpacaExecution.data?.state || (data.alpacaExecution.error ? 'Error' : 'Estado no disponible'), tone: data.alpacaExecution.error ? 'bad' as const : stateTone(data.alpacaExecution.data?.state), detail: data.alpacaExecution.data ? `Ejecución habilitada: ${data.alpacaExecution.data.enabled_by_configuration ? 'sí' : 'no'} · Risk Authorization: ${riskAuthorization == null ? 'no disponible' : riskAuthorization ? 'activo' : 'inactivo'}` : data.alpacaExecution.error || 'Requiere autenticación de operador' },
  ]
  const otherStages: HealthStage[] = [
    { name: 'Ollama · AI Analyst', state: data.aiStatus.error ? 'Error' : data.aiStatus.data?.status || 'Estado no disponible', tone: data.aiStatus.error ? 'bad' : stateTone(data.aiStatus.data?.status), detail: data.aiStatus.data?.model || data.aiStatus.data?.error || 'Requiere autenticación de operador' },
    { name: 'Historical Backfill', state: 'Estado no disponible', tone: 'unknown', detail: 'El endpoint /health no expone telemetría de este servicio' },
  ]
  const mapNodes = [marketStage, marketDataStage, signalStage, riskStage, alpacaStage]
  const mapEdges: HealthTone[] = [combineTone(marketStage.tone, marketDataStage.tone), combineTone(marketDataStage.tone, signalStage.tone), combineTone(signalStage.tone, riskStage.tone), riskToAlpacaTone]
  const mapLabels = ['feed público', 'cotizaciones y velas', 'señales', riskAuthorization === true ? 'autorización · ejecutor según configuración' : 'autorización: Estado no disponible']
  return <><SectionHeader eyebrow="OBSERVABILIDAD" title="System health" detail="Estados separados por sistema y proveedor. Los indicadores reflejan telemetría de los endpoints existentes; los estados ausentes se dejan explícitamente no disponibles." />
    <div className="health-groups">
      <HealthGroup title="Sistema" stages={systemStages} />
      <HealthGroup title="QuantLab" stages={quantLabStages} />
      <HealthGroup title="MEXC Spot" stages={mexcStages} />
      <HealthGroup title="Alpaca Paper" stages={alpacaStages} />
      <HealthGroup title="Otros servicios existentes" stages={otherStages} />
    </div>
    <section className="panel communication-panel"><div className="panel-heading"><div><span className="eyebrow">MAPA DE COMUNICACIÓN</span><h2>Flujo operativo observado</h2></div><DataTag tone="history">ESTADOS DE TELEMETRÍA</DataTag></div>
      <div className="communication-flow">{mapNodes.map((stage, index) => <Fragment key={stage.name}><HealthNode stage={stage} />{index < mapNodes.length - 1 && <HealthEdge label={mapLabels[index]} tone={mapEdges[index]} />}</Fragment>)}</div>
      <p className="quiet-note">El último enlace refleja si el Risk Manager específico de Alpaca está habilitado y si la API de Alpaca respondió. El ejecutor conserva su propio estado; un enlace verde no significa que se haya enviado una orden. No existe telemetría por mensaje de cada etapa en esta vista.</p>
    </section>
    <section className="panel"><div className="panel-heading"><div><span className="eyebrow">CONTROL DE EMERGENCIA</span><h2>Detener motores de mercado</h2></div><DataTag>FASTAPI</DataTag></div><p className="muted">Detiene Market Data y Signal Engine. Paper Trading tiene un ciclo independiente y no se inicia desde aquí.</p><button className="button-danger" disabled={!controls.authenticated || controls.busy || health?.engine?.state === 'stopped'} onClick={() => { if (window.confirm('¿Detener Market Data y Signal Engine?')) controls.controlEngine('stop') }}>Detener motores</button>{controls.message && <p className="quiet-note" role="status">{controls.message}</p>}</section>
    {data.health.data?.engine?.last_error && <ErrorNotice>Market Data: {data.health.data.engine.last_error}</ErrorNotice>}
    {errorList(data).map((error) => <ErrorNotice key={error}>{error}</ErrorNotice>)}
    <p className="quiet-note">Última revisión: API {data.health.updatedAt?.toLocaleTimeString() || '—'} · Market Data {data.market.updatedAt?.toLocaleTimeString() || '—'} · MEXC: ACK explícitos {acked}/{assets.length}, confirmados por datos {confirmedByData}; calidad FRESH {qualityCounts.FRESH || 0}, LOW_ACTIVITY {qualityCounts.LOW_ACTIVITY || 0}, STALE {qualityCounts.STALE || 0}, DISCONNECTED {qualityCounts.DISCONNECTED || 0}. El backend no expone latencias históricas por enlace.</p>
  </>
}

function HealthGroup({ title, stages }: { title: string; stages: HealthStage[] }) {
  return <section className="panel health-group"><div className="panel-heading"><div><span className="eyebrow">ESTADO POR DOMINIO</span><h2>{title}</h2></div></div><div className="health-group-grid">{stages.map((stage) => <HealthNode key={stage.name} stage={stage} />)}</div></section>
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

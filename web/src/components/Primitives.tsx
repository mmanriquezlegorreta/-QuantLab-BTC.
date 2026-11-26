import type { ReactNode } from 'react'

export function StatusPill({ label, tone = 'neutral', pulse = false }: { label: string; tone?: 'good' | 'warn' | 'bad' | 'neutral' | 'blue'; pulse?: boolean }) {
  return <span className={`status-pill tone-${tone}`}>{pulse && <i className="pulse-dot" />}{label}</span>
}

export function MetricCard({ label, value, note, tone, icon }: { label: string; value: string; note?: string; tone?: 'positive' | 'negative'; icon?: string }) {
  return <article className="metric-card">
    <div className="metric-top"><span>{label}</span>{icon && <span className="metric-icon">{icon}</span>}</div>
    <strong className={tone ? `value-${tone}` : ''}>{value}</strong>
    {note && <small>{note}</small>}
  </article>
}

export function SectionHeader({ eyebrow, title, detail, action }: { eyebrow?: string; title: string; detail?: string; action?: ReactNode }) {
  return <div className="section-header">
    <div>{eyebrow && <span className="eyebrow">{eyebrow}</span>}<h1>{title}</h1>{detail && <p>{detail}</p>}</div>
    {action && <div className="section-action">{action}</div>}
  </div>
}

export function EmptyState({ title, detail }: { title: string; detail: string }) {
  return <div className="empty-state"><span className="empty-mark">—</span><strong>{title}</strong><p>{detail}</p></div>
}

export function LoadingBlock({ label = 'Cargando datos…' }: { label?: string }) {
  return <div className="loading-block"><span className="spinner" />{label}</div>
}

export function ErrorNotice({ children }: { children: ReactNode }) {
  return <div className="error-notice"><span>!</span><div>{children}</div></div>
}

export function DataTag({ children, tone = 'neutral' }: { children: ReactNode; tone?: 'live' | 'history' | 'paper' | 'neutral' }) {
  return <span className={`data-tag data-${tone}`}>{children}</span>
}

export function ChartUnavailable({ reason }: { reason: string }) {
  return <div className="chart-unavailable"><div className="chart-grid" /><div><strong>Sin serie histórica disponible</strong><span>{reason}</span></div></div>
}

export function AllocationChart({ values }: { values: { symbol: string; value: number }[] }) {
  const total = values.reduce((sum, item) => sum + Math.max(0, item.value), 0)
  if (!values.length || total <= 0) return <EmptyState title="Sin posiciones abiertas" detail="La distribución aparecerá cuando existan posiciones." />
  let cursor = 0
  const colors = ['#66d9b0', '#76a9fa', '#c792ea', '#f5b85b', '#ff7c84', '#4dd0e1']
  const stops = values.map((item, index) => {
    const start = cursor; cursor += item.value / total * 100
    return `${colors[index % colors.length]} ${start}% ${cursor}%`
  }).join(', ')
  return <div className="allocation-wrap"><div className="donut" style={{ background: `conic-gradient(${stops})` }} role="img" aria-label="Distribución del portafolio" />
    <div className="allocation-legend">{values.map((item, index) => <div key={item.symbol}><i style={{ background: colors[index % colors.length] }} /><span>{item.symbol}</span><b>{(item.value / total * 100).toFixed(1)}%</b></div>)}</div>
  </div>
}

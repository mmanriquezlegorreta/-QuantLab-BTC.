import { useEffect, useState } from 'react'
import type { ApiEnvelope } from '../api/types'

export function usePolling<T>(load: (signal: AbortSignal) => Promise<T>, intervalMs: number, enabled = true): ApiEnvelope<T> {
  const [state, setState] = useState<ApiEnvelope<T>>({ loading: true })
  useEffect(() => {
    if (!enabled) { setState({ loading: false }); return }
    let active = true
    let timer: ReturnType<typeof setTimeout>
    let controller: AbortController | undefined
    const tick = async () => {
      controller = new AbortController()
      try {
        const data = await load(controller.signal)
        if (active) {
          const respondedAt = new Date()
          setState({ data, loading: false, updatedAt: respondedAt, attemptedAt: respondedAt })
        }
      } catch (error) {
        if (active && !(error instanceof DOMException && error.name === 'AbortError')) {
          setState((previous) => ({ ...previous, loading: false, attemptedAt: new Date(), error: error instanceof Error ? error.message : 'Error de conexión' }))
        }
      } finally {
        if (active) timer = setTimeout(tick, intervalMs)
      }
    }
    void tick()
    return () => { active = false; controller?.abort(); clearTimeout(timer) }
  }, [enabled, intervalMs, load])
  return state
}

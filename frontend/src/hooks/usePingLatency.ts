import { useEffect, useState } from 'react'

/**
 * Round-trip latency from this browser to the dashboard backend (i.e. over
 * Tailscale when remote), measured with a tiny no-store GET of /api/health.
 * Returns the median of the last few samples in ms, or null before the first.
 * Paused while the tab is hidden.
 */
export function usePingLatency(intervalMs = 10_000, keep = 3): number | null {
  const [latency, setLatency] = useState<number | null>(null)

  useEffect(() => {
    const samples: number[] = []
    let timer: number | undefined
    let cancelled = false

    const ping = async () => {
      if (document.visibilityState === 'visible') {
        const start = performance.now()
        try {
          const res = await fetch('/api/health', { cache: 'no-store' })
          await res.arrayBuffer()
          if (res.ok && !cancelled) {
            samples.push(performance.now() - start)
            if (samples.length > keep) samples.shift()
            const sorted = [...samples].sort((a, b) => a - b)
            setLatency(Math.round(sorted[Math.floor(sorted.length / 2)]))
          }
        } catch {
          if (!cancelled) setLatency(null)
        }
      }
      if (!cancelled) timer = window.setTimeout(ping, intervalMs)
    }

    void ping()
    const onVisible = () => {
      if (document.visibilityState === 'visible') {
        window.clearTimeout(timer)
        void ping()
      }
    }
    document.addEventListener('visibilitychange', onVisible)
    return () => {
      cancelled = true
      window.clearTimeout(timer)
      document.removeEventListener('visibilitychange', onVisible)
    }
  }, [intervalMs, keep])

  return latency
}

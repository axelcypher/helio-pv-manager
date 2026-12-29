import { useEffect, useState, useRef, useCallback } from 'preact/hooks'

export async function api(path, options = {}) {
  const opts = { ...options, headers: { 'X-Helio': '1', ...(options.headers || {}) } }
  if (opts.body && !(opts.body instanceof FormData) && typeof opts.body !== 'string') {
    opts.body = JSON.stringify(opts.body)
    opts.headers['Content-Type'] = 'application/json'
  }
  const res = await fetch(path, opts)
  if (res.status === 401) {
    window.location.href = '/auth/login'
    throw new Error('Anmeldung erforderlich')
  }
  const data = res.headers.get('content-type')?.includes('json') ? await res.json() : await res.text()
  if (!res.ok) throw new Error((data && data.detail) || `Fehler ${res.status}`)
  return data
}

/** Loads a resource, reloads when deps change; returns [data, error, reload]. */
export function useApi(path, deps = [], interval = 0) {
  // an answer belongs to its path: figures of another period are never shown, and an answer
  // that arrives after a newer one is dropped
  const [result, setResult] = useState({ path, data: null, error: null })
  const sent = useRef(0)
  const shown = useRef(0)
  const load = useCallback(() => {
    if (!path) return
    const id = ++sent.current
    const show = (next) => {
      if (id < shown.current) return
      shown.current = id
      setResult(next)
    }
    api(path).then((data) => show({ path, data, error: null }))
      .catch((e) => show((r) => ({ path, data: r.path === path ? r.data : null, error: e.message })))
  }, [path])
  const setData = useCallback((data) => { shown.current = ++sent.current; setResult({ path, data, error: null }) }, [path])
  useEffect(() => {
    load()
    if (interval) {
      const t = setInterval(load, interval)
      return () => clearInterval(t)
    }
  }, [path, ...deps])
  const own = result.path === path
  return [own ? result.data : null, own ? result.error : null, load, setData]
}

/** Live snapshot over Server-Sent Events, falls back to polling. */
export function useLive() {
  const [live, setLive] = useState(null)
  const [connected, setConnected] = useState(false)
  const esRef = useRef(null)
  useEffect(() => {
    let poll = null
    let closed = false
    const start = () => {
      const es = new EventSource('/api/live/stream')
      esRef.current = es
      es.onmessage = (ev) => { setLive(JSON.parse(ev.data)); setConnected(true) }
      es.onerror = () => {
        setConnected(false)
        es.close()
        if (!closed && !poll) {
          poll = setInterval(() => api('/api/live').then(setLive).catch(() => {}), 5000)
          setTimeout(() => { if (!closed) { clearInterval(poll); poll = null; start() } }, 30000)
        }
      }
    }
    start()
    return () => { closed = true; esRef.current?.close(); if (poll) clearInterval(poll) }
  }, [])
  return [live, connected]
}

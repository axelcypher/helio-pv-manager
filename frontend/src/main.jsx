import { render } from 'preact'
import { useEffect, useState } from 'preact/hooks'
import '@fontsource-variable/jost'
import './style.css'
import { api, useLive } from './api'
import { Overview } from './pages/Overview'
import { History } from './pages/History'
import { Charging } from './pages/Charging'
import { Finance } from './pages/Finance'
import { Events } from './pages/Events'
import { SettingsPage } from './pages/Settings'
import { applyTheme, useThemeVersion, ThemeToggle } from './theme'
import { dateTime, time } from './format'

applyTheme()

const ROUTES = [
  { path: 'uebersicht', label: 'Übersicht', icon: 'M3 12l9-8 9 8M5 10v10h14V10' },
  { path: 'verlauf', label: 'Verlauf', icon: 'M4 19V5M4 19h16M8 15l3-4 3 2 5-6' },
  { path: 'laden', label: 'Laden', icon: 'M7 17h6a2 2 0 002-2V7l-3-3H7a2 2 0 00-2 2v9a2 2 0 002 2zM10 8l-2 4h4l-2 4M15 9h2a2 2 0 012 2v5a1.5 1.5 0 003 0V9l-3-3' },
  { path: 'finanzen', label: 'Finanzen', icon: 'M17 6.5A7 7 0 1017 17.5M4 10h9M4 14h9' },
  { path: 'ereignisse', label: 'Ereignisse', icon: 'M9 6h11M9 12h11M9 18h11M4.5 6h.01M4.5 12h.01M4.5 18h.01' },
  { path: 'einstellungen', label: 'Einstellungen', icon: 'M12 15a3 3 0 100-6 3 3 0 000 6zM19.4 15a1.7 1.7 0 00.3 1.8l.1.1a2 2 0 11-2.8 2.8l-.1-.1a1.7 1.7 0 00-1.8-.3 1.7 1.7 0 00-1 1.5V21a2 2 0 11-4 0v-.1a1.7 1.7 0 00-1.1-1.5 1.7 1.7 0 00-1.8.3l-.1.1a2 2 0 11-2.8-2.8l.1-.1a1.7 1.7 0 00.3-1.8 1.7 1.7 0 00-1.5-1H3a2 2 0 110-4h.1a1.7 1.7 0 001.5-1.1 1.7 1.7 0 00-.3-1.8l-.1-.1a2 2 0 112.8-2.8l.1.1a1.7 1.7 0 001.8.3H9a1.7 1.7 0 001-1.5V3a2 2 0 114 0v.1a1.7 1.7 0 001 1.5 1.7 1.7 0 001.8-.3l.1-.1a2 2 0 112.8 2.8l-.1.1a1.7 1.7 0 00-.3 1.8V9a1.7 1.7 0 001.5 1H21a2 2 0 110 4h-.1a1.7 1.7 0 00-1.5 1z' },
]

export function NavIcon({ d, size = 22 }) {
  return (
    <svg width={size} height={size} viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
      <path d={d} />
    </svg>
  )
}

function useRoute() {
  const get = () => {
    const [path, query] = (window.location.hash.replace(/^#\/?/, '') || 'uebersicht').split('?')
    return { path, params: new URLSearchParams(query || '') }
  }
  const [route, setRoute] = useState(get)
  useEffect(() => {
    const on = () => setRoute(get())
    window.addEventListener('hashchange', on)
    return () => window.removeEventListener('hashchange', on)
  }, [])
  return route
}

export const navigate = (path) => { window.location.hash = '#/' + path }

function App() {
  const route = useRoute()
  const themeVersion = useThemeVersion()
  const [live, connected] = useLive()
  // the stream can be open while the server has no new values: no new round for 30 s (like /health)
  const [stale, setStale] = useState(false)
  useEffect(() => {
    setStale(false)
    const t = setTimeout(() => setStale(true), 30000)
    return () => clearTimeout(t)
  }, [live?.ts])
  const fresh = connected && !stale
  const stand = live?.ts && (new Date(live.ts * 1000).toDateString() === new Date().toDateString() ? `${time(live.ts)} Uhr` : dateTime(live.ts))
  const [me, setMe] = useState(null)
  const [site, setSite] = useState(null)
  useEffect(() => { api('/api/me').then(setMe).catch(() => {}) }, [])
  useEffect(() => { api('/api/settings').then((s) => setSite(s.settings?.site || null)).catch(() => {}) }, [])
  const page = ROUTES.find((r) => r.path === route.path) || ROUTES[0]
  const siteName = site?.name || 'Helio'
  const props = { live, params: route.params, site }
  const title = page.path === 'uebersicht' ? 'Übersicht' : page.label
  useEffect(() => { document.title = `${page.label} · Helio` }, [page.path])
  return (
    <>
      <header class="app-header">
        <a class="app-brand" href="#/uebersicht" aria-label="Helio, Übersicht">
          {/* the ring sun without its app-icon tile, so it looks the same on both themes */}
          <svg viewBox="12 12 40 40" width="28" height="28" aria-hidden="true" class="brand-mark">
            <circle cx="32" cy="32" r="17" fill="none" stroke="var(--surface-3)" stroke-width="5" />
            <path d="M15 32a17 17 0 0 1 29.02-12.02" fill="none" stroke="var(--c-pv)" stroke-width="5" stroke-linecap="round" />
            <circle cx="32" cy="32" r="5" fill="var(--header-text)" />
          </svg>
          <span>Helio</span>
        </a>
        <div class="app-site">
          <svg width="16" height="16" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" aria-hidden="true"><path d="M12 21s-7-6.2-7-11.5A7 7 0 0119 9.5C19 14.8 12 21 12 21z" /><circle cx="12" cy="9.5" r="2.5" /></svg>
          <b>{siteName}</b>
        </div>
        {live?.simulation && <span class="sim-badge">Simulation</span>}
        <div class="header-spacer" />
        <span class="header-live" title={fresh ? 'Live verbunden' : connected ? 'Keine neuen Messwerte' : 'Keine Verbindung'}>
          <span class={`dot ${fresh ? 'ok' : 'off'}`} />
          <span>{fresh ? 'Live' : stale && stand ? `Stand ${stand}` : 'Verbinde …'}</span>
        </span>
        {me?.user && <form class="header-user" method="post" action="/auth/logout">{me.user.name} · <button type="submit" class="linklike">Abmelden</button></form>}
        <ThemeToggle />
      </header>
      <div class="shell">
        <nav class="rail" aria-label="Hauptnavigation">
          {ROUTES.map((r) => (
            <a href={`#/${r.path}`} class={r.path === page.path ? 'active' : ''} aria-current={r.path === page.path ? 'page' : undefined}>
              <NavIcon d={r.icon} /> <span>{r.label}</span>
            </a>
          ))}
        </nav>
        <main>
          {live?.simulation && (
            <div class="banner"><span>Die Werte stammen aus dem Simulator. Echte Geräte werden in den Einstellungen eingetragen.</span></div>
          )}
          <div class="content" key={themeVersion}>
            <div class="page-head">
              <h1>{title}</h1>
              <div class="page-meta">
                {live?.ts && <span class="live-pill"><span class={`dot ${fresh ? 'ok' : 'off'}`} />{fresh ? 'Live' : connected ? 'Stand' : 'Getrennt'} · {stand}</span>}
              </div>
            </div>
            {page.path === 'uebersicht' && <Overview {...props} />}
            {page.path === 'verlauf' && <History {...props} />}
            {page.path === 'laden' && <Charging {...props} />}
            {page.path === 'finanzen' && <Finance {...props} />}
            {page.path === 'ereignisse' && <Events {...props} />}
            {page.path === 'einstellungen' && <SettingsPage {...props} />}
          </div>
        </main>
      </div>
      <nav class="bottombar" aria-label="Hauptnavigation">
        {ROUTES.map((r) => (
          <a href={`#/${r.path}`} class={r.path === page.path ? 'active' : ''} aria-label={r.label} aria-current={r.path === page.path ? 'page' : undefined}>
            <NavIcon d={r.icon} size={22} />
            <span>{r.short || r.label}</span>
          </a>
        ))}
      </nav>
    </>
  )
}

render(<App />, document.getElementById('app'))

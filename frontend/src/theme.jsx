import { useEffect, useState } from 'preact/hooks'
import { Segmented } from './components/ui'

const KEY = 'helio-theme'

/** Dark unless the viewer chose light (stored per browser). */
function read() {
  try { return (localStorage.getItem(KEY) || localStorage.getItem('sonnenwerk-theme')) === 'light' ? 'light' : 'dark' } catch { return 'dark' }
}

function store(value) {
  try { localStorage.setItem(KEY, value) } catch { /* private mode */ }
}

export function applyTheme(value = read()) {
  document.documentElement.dataset.theme = value
  const meta = document.querySelector('meta[name="theme-color"]')
  if (meta) meta.setAttribute('content', value === 'light' ? '#f0f0f0' : '#111111')
  window.dispatchEvent(new Event('helio-theme'))
}

/** Increments whenever the colours change, so charts redraw with the new tokens. */
export function useThemeVersion() {
  const [v, setV] = useState(0)
  useEffect(() => {
    const bump = () => setV((x) => x + 1)
    window.addEventListener('helio-theme', bump)
    return () => window.removeEventListener('helio-theme', bump)
  }, [])
  return v
}

function useTheme() {
  const [value, setValue] = useState(read)
  useEffect(() => {
    const on = () => setValue(read())
    window.addEventListener('helio-theme', on)
    return () => window.removeEventListener('helio-theme', on)
  }, [])
  const change = (v) => { store(v); applyTheme(v); setValue(v) }
  return [value, change]
}

const SUN = 'M12 4V2M12 22v-2M4 12H2M22 12h-2M5.6 5.6 4.2 4.2M19.8 19.8l-1.4-1.4M5.6 18.4l-1.4 1.4M19.8 4.2l-1.4 1.4M12 17a5 5 0 100-10 5 5 0 000 10z'
const MOON = 'M20.5 14.1A8.5 8.5 0 019.9 3.5 8.5 8.5 0 1020.5 14.1z'

/** Header button: shows the mode you switch to. */
export function ThemeToggle() {
  const [value, change] = useTheme()
  const next = value === 'dark' ? 'light' : 'dark'
  const label = next === 'light' ? 'Helle Ansicht' : 'Dunkle Ansicht'
  return (
    <button type="button" class="header-btn" onClick={() => change(next)} aria-label={label} title={label}>
      <svg width="20" height="20" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="1.8" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true">
        <path d={next === 'light' ? SUN : MOON} />
      </svg>
    </button>
  )
}

/** Same choice in the settings. */
export function ThemeSwitch() {
  const [value, change] = useTheme()
  return <Segmented value={value} onChange={change} options={[['dark', 'Dunkel'], ['light', 'Hell']]} />
}

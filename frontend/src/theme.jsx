import { useEffect, useState } from 'preact/hooks'
import { Segmented } from './components/ui'

const KEY = 'sonnenwerk-theme'

function read() {
  try { return localStorage.getItem(KEY) || 'auto' } catch { return 'auto' }
}

export function applyTheme(value = read()) {
  if (value === 'auto') delete document.documentElement.dataset.theme
  else document.documentElement.dataset.theme = value
  window.dispatchEvent(new Event('sonnenwerk-theme'))
}

/** Increments whenever the colours change (switch or system setting), so charts redraw. */
export function useThemeVersion() {
  const [v, setV] = useState(0)
  useEffect(() => {
    const bump = () => setV((x) => x + 1)
    const mq = window.matchMedia('(prefers-color-scheme: light)')
    mq.addEventListener('change', bump)
    window.addEventListener('sonnenwerk-theme', bump)
    return () => { mq.removeEventListener('change', bump); window.removeEventListener('sonnenwerk-theme', bump) }
  }, [])
  return v
}

export function ThemeSwitch() {
  const [value, setValue] = useState(read)
  const change = (v) => {
    setValue(v)
    try { localStorage.setItem(KEY, v) } catch { /* private mode */ }
    applyTheme(v)
  }
  return <Segmented value={value} onChange={change} options={[['auto', 'Wie das Gerät'], ['light', 'Hell'], ['dark', 'Dunkel']]} />
}

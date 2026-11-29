import { useEffect, useState } from 'preact/hooks'
import { pct } from '../format'

const CHEVRON = <svg width="14" height="14" viewBox="0 0 24 24" fill="none" stroke="currentColor" stroke-width="2.2" stroke-linecap="round" stroke-linejoin="round" aria-hidden="true"><path d="M9 6l6 6-6 6" /></svg>

/** A card; with href the title links to the detail page (title followed by a chevron). */
export function Card({ title, actions, children, class: cls = '', subtitle, href }) {
  return (
    <section class={`card ${cls}`}>
      {(title || actions) && (
        <div class="card-head">
          <div>
            {title && <h2>{href ? <a href={href}>{title}{CHEVRON}</a> : title}</h2>}
            {subtitle && <div class="card-sub">{subtitle}</div>}
          </div>
          {actions && <div class="card-actions">{actions}</div>}
        </div>
      )}
      {children}
    </section>
  )
}

/** "1,25 kW" -> ["1,25", "kW"]; a value without unit stays whole. */
export function splitUnit(text) {
  if (text == null) return ['–', '']
  const s = String(text).replace(/\u00a0/g, ' ')
  const i = s.lastIndexOf(' ')
  if (i <= 0) return [s, '']
  const unit = s.slice(i + 1)
  return /^[\d.,–-]+$/.test(s.slice(0, i)) && unit.length <= 8 ? [s.slice(0, i), unit] : [s, '']
}

/** Number with a small unit after it. */
export function Num({ text }) {
  const [v, u] = splitUnit(text)
  return <>{v}{u && <span class="unit">{u}</span>}</>
}

/** Key figure: big number, small unit, label below. */
export function Kpi({ value, label, size = '', align = '', color }) {
  return (
    <div class={`kpi ${size} ${align}`}>
      <div class="kpi-value"><Num text={value} /></div>
      {label && <div class="kpi-label">{color && <i class="swatch" style={{ background: color }} />}{label}</div>}
    </div>
  )
}

/** Label above a value on a quiet surface. */
export function Tile({ label, value, sub, color }) {
  return (
    <div class="tile">
      <div class="tile-label">{color && <i class="swatch" style={{ background: color }} />}{label}</div>
      <div class="tile-value"><Num text={value} /></div>
      {sub && <div class="tile-sub">{sub}</div>}
    </div>
  )
}

export function Stat({ label, value, sub, color, big }) {
  return (
    <div class={`stat ${big ? 'big' : ''}`}>
      <div class="stat-label">{color && <i class="swatch" style={{ background: color }} />}{label}</div>
      <div class="stat-value">{typeof value === "string" ? <Num text={value} /> : value}</div>
      {sub && <div class="stat-sub">{sub}</div>}
    </div>
  )
}

export function Ring({ value, label, color = 'var(--accent)' }) {
  const v = value == null ? 0 : Math.max(0, Math.min(1, value))
  const c = 2 * Math.PI * 30
  return (
    <div class="ring">
      <svg viewBox="0 0 72 72" width="88" height="88">
        <circle cx="36" cy="36" r="30" class="ring-track" />
        {value != null && v > 0 && <circle cx="36" cy="36" r="30" class="ring-value" style={{ stroke: color, strokeDasharray: `${v * c} ${c}` }} transform="rotate(-90 36 36)" />}
        <text x="36" y="40" text-anchor="middle" class="ring-text">{pct(value)}</text>
      </svg>
      <div class="ring-label">{label}</div>
    </div>
  )
}

/** A horizontal stacked bar with labelled parts. */
export function SplitBar({ parts, total, format, min = 50 }) {
  // below a few watt-hours the shares are measuring noise: an empty bar, not a full colour
  const raw = total || parts.reduce((a, p) => a + Math.max(0, p.value || 0), 0)
  const sum = raw >= min ? raw : 0
  return (
    <div class="splitbar">
      <div class="splitbar-track">
        {parts.map((p) => (
          <div class="splitbar-part" style={{ width: `${sum ? (Math.max(0, p.value || 0) / sum) * 100 : 0}%`, background: p.color }} title={`${p.label}: ${format(p.value)}`} />
        ))}
      </div>
      <div class="splitbar-legend">
        {parts.map((p) => (
          <span><i class="swatch" style={{ background: p.color }} />{p.label} <b>{format(p.value)}</b></span>
        ))}
      </div>
    </div>
  )
}

export function Segmented({ value, options, onChange }) {
  return (
    <div class="segmented" role="tablist">
      {options.map(([v, label]) => (
        <button type="button" role="tab" aria-selected={v === value} class={v === value ? 'active' : ''} onClick={() => onChange(v)}>{label}</button>
      ))}
    </div>
  )
}

export function Toggle({ checked, onChange, label, disabled }) {
  return (
    <label class={`toggle ${disabled ? 'disabled' : ''}`}>
      <input type="checkbox" checked={checked} disabled={disabled} onChange={(e) => onChange(e.currentTarget.checked)} />
      <span class="toggle-track"><span class="toggle-thumb" /></span>
      {label && <span>{label}</span>}
    </label>
  )
}

export function Field({ label, hint, children }) {
  return (
    <label class="field">
      <span class="field-label">{label}</span>
      {children}
      {hint && <span class="field-hint">{hint}</span>}
    </label>
  )
}

export function Empty({ children }) {
  return <div class="empty">{children}</div>
}

export function Notice({ kind = 'info', children }) {
  return <div class={`notice ${kind}`}>{children}</div>
}

// number field that takes "32,5" and "32.5" alike (type=number drops the comma in some
// browsers); onValue gets a number, empty or invalid input is not passed on
export function DecimalInput({ value, onValue, onCommit, min, max, optional, ...rest }) {
  const show = (v) => (v === null || v === undefined || v === '' ? '' : String(v).replace('.', ','))
  const [text, setText] = useState(show(value))
  useEffect(() => { setText(show(value)) }, [value])
  const parse = (t) => {
    const v = Number(String(t).trim().replace(/\s/g, '').replace(',', '.'))
    return t.trim() === '' || Number.isNaN(v) ? null : v
  }
  const bad = (v) => (v === null ? !optional : (min !== undefined && v < min) || (max !== undefined && v > max))
  return (
    <input type="text" inputmode="decimal" autocomplete="off" {...rest} value={text}
      aria-invalid={bad(parse(text)) ? 'true' : undefined}
      onInput={(e) => { const t = e.currentTarget.value; setText(t); const v = parse(t); if (!bad(v) && onValue) onValue(v) }}
      onChange={(e) => { const v = parse(e.currentTarget.value); if (bad(v)) setText(show(value)); else if (onCommit) onCommit(v) }} />
  )
}

const hm = (ts) => new Date(ts * 1000).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })

/** Says plainly which part of a day Helio did not record, and what that means for the day's figures. */
const GAP_KEY = 'helio-gaps-dismissed'
function dismissedGaps() {
  try { const v = JSON.parse(localStorage.getItem(GAP_KEY) || '[]'); return Array.isArray(v) ? v : [] } catch { return [] }
}

/** Notice about missing readings. Closing it hides exactly these gaps for good (per browser);
 * a new, different gap shows the notice again. */
export function DataGapNotice({ day, today = true, noStart = false }) {
  const [hidden, setHidden] = useState(dismissedGaps)
  if (!day) return null
  const gaps = (day.gaps || []).filter(([a, b]) => b - a >= 900)
  const parts = []
  if (day.counting_since && !noStart) parts.push(`von 0:00 bis ${hm(day.counting_since)} Uhr`)
  for (const [a, b] of gaps) parts.push(`von ${hm(a)} bis ${hm(b)} Uhr`)
  if (!parts.length) return null
  // an open gap up to now grows every minute, so it is keyed by its start only
  // the start of recording moves while today has no rows yet, so only its presence is part of the key
  const since = day.counting_since && !noStart ? 'start' : ''
  const sig = `${day.key || ''}|${since}|${gaps.map(([a]) => a).join(',')}`
  if (hidden.includes(sig)) return null
  const close = () => {
    const next = [...hidden.filter((x) => x !== sig), sig].slice(-30)
    try { localStorage.setItem(GAP_KEY, JSON.stringify(next)) } catch { /* private mode */ }
    setHidden(next)
  }
  const list = parts.length > 1 ? `${parts.slice(0, -1).join(', ')} und ${parts[parts.length - 1]}` : parts[0]
  return (
    <div class="notice small gap-notice">
      <p>
        Helio hat {today ? 'heute' : 'an diesem Tag'} {list} keine Messwerte. Erzeugung und Verbrauch {today ? 'sind' : 'waren'} deshalb zu niedrig,
        Autarkie und Eigenverbrauch gelten nur für die aufgezeichnete Zeit.
      </p>
      <button class="notice-close" onClick={close} aria-label="Hinweis schließen" title="Schließen">×</button>
    </div>
  )
}

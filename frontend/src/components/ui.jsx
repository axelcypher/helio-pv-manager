import { useEffect, useState } from 'preact/hooks'
import { pct } from '../format'

export function Card({ title, actions, children, class: cls = '', subtitle }) {
  return (
    <section class={`card ${cls}`}>
      {(title || actions) && (
        <div class="card-head">
          <div>
            {title && <h2>{title}</h2>}
            {subtitle && <div class="card-sub">{subtitle}</div>}
          </div>
          {actions && <div class="card-actions">{actions}</div>}
        </div>
      )}
      {children}
    </section>
  )
}

export function Stat({ label, value, sub, color, big }) {
  return (
    <div class={`stat ${big ? 'big' : ''}`}>
      <div class="stat-label">{color && <i class="swatch" style={{ background: color }} />}{label}</div>
      <div class="stat-value">{value}</div>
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
        <circle cx="36" cy="36" r="30" class="ring-value" style={{ stroke: color, strokeDasharray: `${v * c} ${c}` }} transform="rotate(-90 36 36)" />
        <text x="36" y="40" text-anchor="middle" class="ring-text">{pct(value)}</text>
      </svg>
      <div class="ring-label">{label}</div>
    </div>
  )
}

/** A horizontal stacked bar with labelled parts. */
export function SplitBar({ parts, total, format }) {
  const sum = total || parts.reduce((a, p) => a + Math.max(0, p.value || 0), 0)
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
export function DecimalInput({ value, onValue, onCommit, min, max, ...rest }) {
  const show = (v) => (v === null || v === undefined || v === '' ? '' : String(v).replace('.', ','))
  const [text, setText] = useState(show(value))
  useEffect(() => { setText(show(value)) }, [value])
  const parse = (t) => {
    const v = Number(String(t).trim().replace(/\s/g, '').replace(',', '.'))
    return t.trim() === '' || Number.isNaN(v) ? null : v
  }
  const bad = (v) => v === null || (min !== undefined && v < min) || (max !== undefined && v > max)
  return (
    <input type="text" inputmode="decimal" autocomplete="off" {...rest} value={text}
      aria-invalid={bad(parse(text)) ? 'true' : undefined}
      onInput={(e) => { const t = e.currentTarget.value; setText(t); const v = parse(t); if (!bad(v) && onValue) onValue(v) }}
      onChange={(e) => { const v = parse(e.currentTarget.value); if (bad(v)) setText(show(value)); else if (onCommit) onCommit(v) }} />
  )
}

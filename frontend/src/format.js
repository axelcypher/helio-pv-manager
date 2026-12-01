const nf = (d) => new Intl.NumberFormat('de-DE', { minimumFractionDigits: d, maximumFractionDigits: d })
const n0 = nf(0), n1 = nf(1), n2 = nf(2)

export const num = (v, d = 0) => (v == null || Number.isNaN(v) ? '–' : (d === 0 ? n0 : d === 1 ? n1 : n2).format(v))

export function power(w) {
  if (w == null) return '–'
  const a = Math.abs(w)
  if (a >= 1000) return `${n2.format(w / 1000)} kW`
  return `${n0.format(w)} W`
}

export function energy(wh) {
  if (wh == null) return '–'
  const a = Math.abs(wh)
  if (a >= 1e6) return `${n2.format(wh / 1e6)} MWh`
  if (a >= 1000) return `${(a >= 100000 ? n0 : n1).format(wh / 1000)} kWh`
  return `${n0.format(wh)} Wh`
}

// one rule for every energy figure in the app, so the same value never shows two ways:
// below 1 kWh in Wh, one decimal below 100 kWh, whole kWh above, MWh from 1,000 kWh
export const kwh = (wh) => energy(wh)

// avoided CO₂ the same way everywhere: one decimal below 100 kg, whole kg above, t from 1,000 kg
export function co2(grams) {
  if (grams == null || Number.isNaN(grams)) return '–'
  if (grams >= 1e6) return `${n2.format(grams / 1e6)} t`
  return `${(grams >= 100000 ? n0 : n1).format(grams / 1000)} kg`
}
export const eur = (v) => (v == null ? '–' : new Intl.NumberFormat('de-DE', { style: 'currency', currency: 'EUR' }).format(v))
export const pct = (v) => (v == null ? '–' : `${n0.format(v * 100)} %`)

export const time = (ts) => new Date(ts * 1000).toLocaleTimeString('de-DE', { hour: '2-digit', minute: '2-digit' })
export const dateTime = (ts) =>
  new Date(ts * 1000).toLocaleString('de-DE', { day: '2-digit', month: '2-digit', year: 'numeric', hour: '2-digit', minute: '2-digit' })
export const dateLong = (iso) =>
  new Date(iso + 'T12:00:00').toLocaleDateString('de-DE', { weekday: 'long', day: 'numeric', month: 'long', year: 'numeric' })
export const monthLong = (ym) => new Date(ym + '-15T12:00:00').toLocaleDateString('de-DE', { month: 'long', year: 'numeric' })

export function duration(seconds) {
  if (seconds == null) return '–'
  const h = Math.floor(seconds / 3600), m = Math.round((seconds % 3600) / 60)
  return h ? `${h} h ${m} min` : `${m} min`
}

export function ago(ts) {
  if (!ts) return 'nie'
  const s = Date.now() / 1000 - ts
  if (s < 60) return 'gerade eben'
  if (s < 3600) return `vor ${Math.round(s / 60)} min`
  if (s < 86400) return `vor ${Math.round(s / 3600)} h`
  return dateTime(ts)
}

export const todayIso = () => {
  const d = new Date()
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10)
}
export function shiftDay(iso, days) {
  const d = new Date(iso + 'T12:00:00')
  d.setDate(d.getDate() + days)
  return new Date(d.getTime() - d.getTimezoneOffset() * 60000).toISOString().slice(0, 10)
}
export function shiftMonth(ym, months) {
  const [y, m] = ym.split('-').map(Number)
  const d = new Date(y, m - 1 + months, 1)
  return `${d.getFullYear()}-${String(d.getMonth() + 1).padStart(2, '0')}`
}

export function bytes(b) {
  if (b == null) return '–'
  if (b >= 1073741824) return `${num(b / 1073741824, 2)} GB`
  if (b >= 1048576) return `${num(b / 1048576, 1)} MB`
  return `${num(b / 1024)} KB`
}

/** Specific yield in kWh/kWp, one rule for every page. */
export function specific(wh, kwp) {
  const v = (wh || 0) / 1000 / kwp
  return `${num(v, v < 10 ? 2 : v < 100 ? 1 : 0)} kWh/kWp`
}

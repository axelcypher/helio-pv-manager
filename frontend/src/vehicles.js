import { num, ago, power, time, dateTime } from './format'

// Car batteries from the helio-obd adapters (display only). The snapshot lists every adapter
// in `vehicles`; `at_wallbox` marks the car that is charging (the wallbox charges and exactly
// one adapter answers with its car awake). An adapter sleeps while its car rests, so the value
// of any other car can be old: the line under the graphic names it with its age.

export function cars(live) {
  if (Array.isArray(live?.vehicles)) return live.vehicles
  return live?.vehicle ? [live.vehicle] : []
}

/**
 * The state of charge as text: "64 %", or "ca. 64 %" when Helio estimated it from the adapter's
 * raw answers (no formula on the adapter yet, see HelioObd in helio/devices.py).
 */
export function socText(c) {
  return `${c.soc_estimated ? 'ca. ' : ''}${num(c.soc)} %`
}

/** When the value was measured, for tooltips and screen readers. */
function socTitle(car) {
  if (car.soc == null) return `${car.name}: Akkustand ${car.discovery ? 'wird eingerichtet' : 'noch unbekannt'}`
  return `${car.name}: Akkustand ${socText(car)}, gemessen ${car.soc_time ? ago(car.soc_time) : 'zu unbekannter Zeit'}`
}

/**
 * `current` is the car that is charging: its state of charge is the big value at the car, like
 * the house battery's. `others` are the remaining cars with a known value; they appear only in
 * the line under the graphic (carNotes), never at the car, so they cannot be mistaken for it.
 */
export function carBattery(live) {
  const all = cars(live)
  // with a single car its last value stands at the car even while it is not charging (with
  // its age); with several cars only the charging one, so no value is taken for another car
  const current = all.find((c) => c.at_wallbox) || (all.length === 1 && all[0].soc != null ? all[0] : null)
  const others = all.filter((c) => c !== current && c.soc != null)
  return { current, others, titles: [...(current ? [current] : []), ...others].map(socTitle) }
}

/** The wallbox as the views show it. Live values are missing in three cases: none is set up
 * ("none"), it does not answer ("offline"), or a test keeps the line quiet ("test"). */
export function wallboxState(live) {
  if (!live) return null
  if (live.wallbox) return 'ok'
  if (live.control?.phase === 'test') return 'test'
  return wallboxDevice(live) ? 'offline' : 'none'
}
export const wallboxDevice = (live) => (live?.devices || []).find((d) => d.kind === 'abb_terra_ac')
const NO_CAR = { ok: 'kein Auto', test: 'Test läuft', offline: 'nicht erreichbar', none: 'nicht eingerichtet' }
/** Short status at the car while it does not charge. */
export const plugText = (live) => (live?.wallbox?.plugged ? 'verbunden' : NO_CAR[wallboxState(live)] || '–')

/**
 * Big value and status line for the car node, shared by both views; null without any adapter
 * (the views then keep their own display). The big value is the charging car's state of
 * charge, like the house battery's, or "–" while it is unknown. `verbFirst` follows the
 * battery's wording in the view: "lädt 4,1 kW" in the house view, "4,1 kW laden" in the icons
 * (only "4,1 kW" in the narrow icon drawing on phones).
 */
export function carNode(live, car, verbFirst, narrow = false) {
  if (!cars(live).length) return null
  const ev = live?.ev_w || 0
  const status = ev > 15 ? (narrow ? power(ev) : verbFirst ? `lädt ${power(ev)}` : `${power(ev)} laden`) : plugText(live)
  const c = car.current
  const name = c ? String(c.name || 'Auto') : 'Auto'
  // the age of the value right at the car, like the battery's status line
  const age = c?.soc != null ? (c.at_wallbox ? measured(c) : `Stand ${stand(c.soc_time)}`) : null
  return { value: c?.soc != null ? socText(c) : '–', status, name, age, shortName: name.split(/\s+/)[0] || name }
}

const FRESH_S = 300
const dayDiff = (ts) => {
  const d = new Date(ts * 1000), t = new Date()
  return Math.round((new Date(t.getFullYear(), t.getMonth(), t.getDate()) - new Date(d.getFullYear(), d.getMonth(), d.getDate())) / 86400000)
}
/** Age of an older value in plain words: "vor 12 min", "heute 9:40", "gestern 18:02", else the date. */
function stand(ts) {
  if (!ts) return 'unbekannt'
  const s = Date.now() / 1000 - ts
  if (s < 3600) return `vor ${Math.max(1, Math.round(s / 60))} min`
  const days = dayDiff(ts)
  return days === 0 ? `heute ${time(ts)}` : days === 1 ? `gestern ${time(ts)}` : dateTime(ts)
}
// the same window as the server's VEHICLE_FRESH_S: an older answer does not count as awake
const AWAKE_S = 90

/** When the charging car's value was measured: "gerade gemessen", "gemessen vor 12 min". */
export function measured(c) {
  if (!c.soc_time) return 'Messzeit unbekannt'
  return Date.now() / 1000 - c.soc_time < FRESH_S ? 'gerade gemessen' : `gemessen ${ago(c.soc_time)}`
}

/**
 * The lines under the energy flow, one per car, each as name, value, age: the charging car
 * ("Auto an der Wallbox · 64 % · gerade gemessen"), the other cars with the time
 * of their last value ("Zweitwagen · 81 % · Stand vor 12 min", muted), and a hint when Helio cannot
 * tell which car charges.
 */
export function carNotes(live, car) {
  const out = []
  const c = car.current
  if (c) {
    const name = String(c.name || 'Auto')
    out.push({ text: !c.at_wallbox ? `${name} · ${socText(c)} · Stand ${stand(c.soc_time)}` : c.soc != null ? `${name} an der Wallbox · ${socText(c)} · ${measured(c)}` : `${name} an der Wallbox · Akkustand ${c.discovery ? 'wird noch eingerichtet' : 'noch unbekannt'}` })
  } else if ((live?.ev_w || 0) > 15 && cars(live).length) {
    const awake = cars(live).filter((v) => v.online && v.car_awake && Date.now() / 1000 - (v.last_ok || 0) < AWAKE_S)
    out.push({ text: awake.length > 1 ? 'Welches Auto lädt, ist nicht eindeutig.' : 'Akkustand des Autos an der Wallbox unbekannt.' })
  }
  for (const o of car.others) {
    out.push({ text: `${String(o.name || 'Auto')} · ${socText(o)} · Stand ${stand(o.soc_time)}`, older: true })
  }
  return out
}

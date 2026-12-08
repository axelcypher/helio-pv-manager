import { power, num } from '../format'
import { splitUnit } from './ui'
import { carBattery, carNode } from '../vehicles'
import { useNarrow } from './HouseFlow'

// Animated energy flow, read from left to right: sun, battery and grid feed the house, the house feeds the car.
// Labels sit beside the sources, so no line crosses a text.
const NODES = {
  pv: { x: 150, y: 48, label: 'Sonne', color: 'var(--c-pv)', side: 'left' },
  bat: { x: 150, y: 150, label: 'Batterie', color: 'var(--c-bat)', side: 'left' },
  grid: { x: 150, y: 252, label: 'Netz', color: 'var(--c-grid)', side: 'left' },
  home: { x: 300, y: 150, label: 'Haus', color: 'var(--c-home)', side: 'below' },
  ev: { x: 416, y: 150, label: 'Auto', color: 'var(--c-ev)', side: 'below' },
}
const HALF = { home: 32, pv: 26, bat: 26, grid: 26, ev: 26 }
// each source enters the house on its own lane, so no two lines share a stretch
const LANE = { pv: -14, bat: 0, grid: 14, ev: 0 }

function Icon({ kind }) {
  const p = { fill: 'none', stroke: 'currentColor', 'stroke-width': 2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' }
  switch (kind) {
    case 'pv':
      return (<g {...p}><circle cx="0" cy="0" r="7" /><path d="M0-14v3M0 11v3M-14 0h3M11 0h3M-10-10l2 2M8 8l2 2M-10 10l2-2M8-8l2-2" /></g>)
    case 'grid':
      return (<g {...p}><path d="M-6 13l4-26h4l4 26M-9-6h18M-11 3h22M-4-13l-5 7M4-13l5 7" /></g>)
    case 'bat':
      return (<g {...p}><rect x="-8" y="-11" width="16" height="23" rx="2.5" /><path d="M-3-14h6M-2 1l3-5v4h3l-3 5v-4h-3" /></g>)
    case 'ev':
      return (<g {...p}><path d="M-12 5v-5l3-7h18l3 7v5zM-12 5v4h4v-4M8 5v4h4v-4" /><circle cx="-6" cy="1" r="1.2" /><circle cx="6" cy="1" r="1.2" /></g>)
    default:
      return (<g {...p}><path d="M-12 1l12-11 12 11M-9-2v13h18V-2M-3 11v-7h6v7" /></g>)
  }
}

/** Round, half-transparent particles: size and speed grow with the power (power 0.75, capped at
 * 8 kW, so small flows stay visible and large ones do not run away); `cap` limits the dot size,
 * so dots on neighbouring lines never touch. */
export function particles(watts, scale = 1, cap = Infinity) {
  const k = Math.pow(Math.min(Math.max(watts, 0), 8000) / 8000, 0.75)
  const size = Math.min((2.5 + 10 * k) * scale, cap)
  const gap = size * 3.2 + 8 * scale
  const speed = (14 + 110 * k) * scale // viewBox units per second
  return {
    size, gap, speed,
    style: (color) => ({ stroke: color, strokeWidth: size, strokeDasharray: `0 ${gap}`, '--dash-gap': gap, animationDuration: `${(gap / speed).toFixed(2)}s` }),
  }
}

function Flow({ from, to, watts, color, max }) {
  const a = NODES[from], b = NODES[to]
  const active = watts > 15
  const p = particles(watts)
  // right angles only: out horizontally, one vertical run at the middle, in horizontally,
  // with small rounded elbows (no diagonal or curved runs)
  const [l, r] = a.x <= b.x ? [[from, a], [to, b]] : [[to, b], [from, a]]
  const x1 = l[1].x + HALF[l[0]], x2 = r[1].x - HALF[r[0]], mid = Math.round((x1 + x2) / 2)
  const other = from === 'home' ? to : from
  const y1 = l[0] === 'home' ? l[1].y + LANE[other] : l[1].y
  const y2 = r[0] === 'home' ? r[1].y + LANE[other] : r[1].y
  const ortho = (xa, ya, xb, yb) => {
    if (ya === yb) return `M${xa},${ya} H${xb}`
    const rad = 10, dir = yb > ya ? 1 : -1, sx = xb > xa ? 1 : -1
    return `M${xa},${ya} H${mid - sx * rad} Q${mid},${ya} ${mid},${ya + dir * rad} V${yb - dir * rad} Q${mid},${yb} ${mid + sx * rad},${yb} H${xb}`
  }
  const ends = ortho(x1, y1, x2, y2)
  // the dash runs along the path; for flows towards the left the path is drawn backwards
  const d = a.x <= b.x ? ends : ortho(x2, y2, x1, y1)
  // arrow head where the energy arrives (every path ends in a horizontal run)
  const toRight = a.x <= b.x
  const tx = toRight ? x2 : x1, ty = toRight ? y2 : y1, dir = toRight ? 1 : -1
  const head = `M${tx},${ty} l${-dir * 9},-6 v12 z`
  return (
    <g>
      <path d={ends} class={active ? "flow-track on" : "flow-track"} style={active ? { stroke: color } : undefined} />
      {active && (
        <>
          <path d={d} class="flow-dash" style={p.style(color)} />
          <path d={head} class="flow-arrow" style={{ fill: color }} />
        </>
      )}
    </g>
  )
}

export function EnergyFlow({ live }) {
  const pv = live?.pv_w || 0
  const house = live?.house_w || 0
  const ev = live?.ev_w || 0
  const charge = live?.bat_charge_w || 0
  const discharge = live?.bat_discharge_w || 0
  const imp = live?.import_w || 0
  const exp = live?.export_w || 0
  const max = Math.max(1000, pv, house + ev, imp, exp)
  const soc = live?.soc
  const batKnown = live ? live.battery_known !== false : true
  // car battery from the helio-obd adapter: the charging car's value is the big number with a
  // ring around the icon, like the house battery; other cars are named under the graphic
  const car = carBattery(live)
  // the phone drawing has room only for the first word of the car's name
  const narrow = useNarrow()
  const node = carNode(live, car, false, narrow)
  const ring = car.current?.soc != null ? Math.min(100, Math.max(0, car.current.soc)) : null
  const values = {
    pv: power(pv),
    grid: imp > exp ? `${power(imp)} Bezug` : exp > 15 ? `${power(exp)} Einspeisung` : power(0),
    bat: !batKnown ? 'nicht verfügbar' : charge > 15 ? `${power(charge)} laden` : discharge > 15 ? `${power(discharge)} entladen` : 'Ruhe',
    ev: ev > 15 ? power(ev) : live?.wallbox?.plugged ? 'verbunden' : live?.wallbox ? 'kein Auto' : 'nicht eingerichtet',
    home: power(house),
  }
  const nodeValue = (key) => {
    if (key === 'bat') return soc != null ? `${num(soc)} %` : '–'
    if (key === 'grid') return power(Math.max(imp, exp))
    if (key === 'ev' && node) return node.value
    if (key === 'ev') return ev > 15 ? power(ev) : live?.wallbox?.plugged ? 'bereit' : '–'
    if (key === 'pv') return power(pv)
    return power(house)
  }
  const subText = (key) => {
    if (key === 'bat') return values.bat
    if (key === 'grid') return imp > exp && imp > 15 ? 'Bezug' : exp > 15 ? 'Einspeisung' : 'kein Austausch'
    if (key === 'ev' && node) return node.status
    if (key === 'ev') return ev > 15 ? 'lädt' : values.ev
    if (key === 'home') return live?.load_estimated ? 'geschätzt' : 'ohne Auto'
    return pv > 15 ? 'erzeugt' : 'keine Sonne'
  }
  return (
    <svg viewBox="-52 0 534 310" class="energy-flow" role="img" aria-label={`Energiefluss: Sonne ${values.pv}, Haus ${values.home}, Netz ${values.grid}, Batterie ${values.bat}, Auto ${values.ev}${car.titles.length ? `, ${car.titles.join(', ')}` : ''}`}>
      <Flow from="pv" to="home" watts={pv} color="var(--c-pv)" max={max} />
      <Flow from="home" to="grid" watts={exp} color="var(--c-export)" max={max} />
      <Flow from="grid" to="home" watts={imp} color="var(--c-grid)" max={max} />
      <Flow from="home" to="bat" watts={charge} color="var(--c-bat)" max={max} />
      <Flow from="bat" to="home" watts={discharge} color="var(--c-bat)" max={max} />
      <Flow from="home" to="ev" watts={ev} color="var(--c-ev)" max={max} />
      {Object.entries(NODES).map(([key, n]) => {
        const size = HALF[key] * 2
        const [v, u] = splitUnit(nodeValue(key))
        const left = n.side === 'left'
        const tx = left ? -size / 2 - 12 : 0
        // the car's value sits a little lower, clear of its state-of-charge ring
        const ty = left ? -10 : size / 2 + (key === 'ev' && ring != null ? 28 : 22)
        return (
          <g key={key} transform={`translate(${n.x},${n.y})`} class={`node node-${key}`}>
            <circle r={size / 2} class="node-tile" />
            {key === 'bat' && soc != null && (
              <circle r={size / 2} class="node-soc" transform="rotate(-90)"
                pathLength="100" style={{ stroke: n.color, strokeDasharray: `${soc} 100` }} />
            )}
            {key === 'ev' && ring != null && (
              <circle r={size / 2} class="node-soc" transform="rotate(-90)"
                pathLength="100" style={{ stroke: n.color, strokeDasharray: `${ring} 100` }} />
            )}
            <g style={{ color: n.color }} transform={`scale(${key === 'home' ? 1.25 : 1.1})`}><Icon kind={key} /></g>
            <g class={left ? 'node-text end' : 'node-text'}>
              <text x={tx} y={ty} class="node-value">{v}{u && <tspan class="unit" dx="3">{u}</tspan>}</text>
              <text x={tx} y={ty} dy="1.15em" class="node-label">{key === 'ev' && node && car.current ? (narrow ? (node.shortName.length > 10 ? `${node.shortName.slice(0, 9)}…` : node.shortName) : node.name.length > 18 ? `${node.name.slice(0, 17)}…` : node.name) : n.label}</text>
              <text x={tx} y={ty} dy="2.25em" class="node-sub">{subText(key)}</text>
              {key === 'ev' && node?.age && !narrow && <text x={tx} y={ty} dy="3.4em" class="node-sub">{node.age}</text>}
            </g>
          </g>
        )
      })}
    </svg>
  )
}
